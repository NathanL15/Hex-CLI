#!/usr/bin/env python3
"""training/train_lora.py: LoRA on collected examples, then merge.

Runs on a Linux GPU box, not on the laptop. Input is collect.py's JSONL
(one model call per line: messages and the completion). Each prompt goes
through the same steps npurun applies before the model sees it, so training
and serving agree token for token. The loss covers the completion only.

    python training/train_lora.py --data train.jsonl --base Qwen/Qwen3-4B-Instruct-2507 \
        --out runs/sft1 --seed 1

Writes <out>/merged (bf16 weights with the original tokenizer files) and
<out>/log.jsonl. Needs torch, transformers and peft.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import time
import zlib
from pathlib import Path

HINT = ("You must respond with valid JSON only. Do not include explanations, prose, code fences, "
        "or markdown \u2014 output only the raw JSON object.")
END = "<|im_end|>"


NO_THINK = "<think>\n\n</think>\n\n"   # how Qwen3.5's template opens a reply with thinking off


def render(messages: list[dict[str, str]], opening: str = "") -> str:
    """npurun's transcript: the bundle's chat template with the JSON hint
    appended to the system message."""
    parts = []
    # Its template also keeps that opening on every reply after the last real question. A tool result is not
    # one when it is wrapped in <tool_response>, so with Hex's tool_result_tag the replies before it keep theirs.
    asked = max((i for i, m in enumerate(messages) if m["role"] == "user" and not (
        m["content"].strip().startswith("<tool_response>") and m["content"].strip().endswith("</tool_response>"))), default=-1)
    for i, m in enumerate(messages):
        text = m["content"] + (f"\n\n{HINT}" if i == 0 and m["role"] == "system" else "")
        if opening:   # Qwen3.5's template trims every message, Qwen3's does not
            text = text.strip()
            if m["role"] == "assistant" and i > asked:
                text = opening + text
        parts.append(f"<|im_start|>{m['role']}\n{text}{END}\n")
    return "".join(parts) + "<|im_start|>assistant\n" + opening


def encode(rows, tok, max_len, opening=""):
    out, long = [], 0
    for r in rows:
        prompt = tok(render(r["messages"], opening), add_special_tokens=False)["input_ids"]
        target = tok(r["completion"] + END, add_special_tokens=False)["input_ids"]
        if len(prompt) + len(target) > max_len:
            long += 1
            continue
        out.append((prompt + target, len(prompt), float(r.get("weight", 1.0))))
    return out, long


def batches(data, size, rng):
    """Batches of similar length, in random order: little padding, no packing."""
    order = sorted(range(len(data)), key=lambda i: len(data[i][0]) + rng.random() * 64)
    groups = [order[i:i + size] for i in range(0, len(order), size)]
    rng.shuffle(groups)
    return groups


def save_merged(model, base, out):
    """The published checkpoint with the tuned tensors written over it, everything else untouched.

    A re-save by transformers 5 is not safe to ship: it moves rope_theta where the NPU export's
    transformers 4.51 does not look (it would build the model with 10,000, not 5,000,000), and it drops
    Qwen3.5's vision and draft layers, which converters expect."""
    from huggingface_hub import snapshot_download
    from safetensors.torch import load_file, save_file
    src = Path(base) if Path(base).exists() else Path(snapshot_download(base))
    new = model.state_dict()
    out.mkdir(parents=True, exist_ok=True)
    changed, seen = 0, set()
    for f in src.iterdir():
        if not f.is_file():
            continue
        if f.suffix != ".safetensors":
            shutil.copy(f.resolve(), out / f.name)
            continue
        shard = load_file(f)
        for k in shard:
            name = k.replace("model.language_model.", "model.", 1)
            if name in new:
                if new[name].shape != shard[k].shape:
                    raise ValueError(f"{k}: {tuple(shard[k].shape)} in the base, {tuple(new[name].shape)} tuned")
                seen.add(name)
                t = new[name].to(shard[k].dtype).cpu().contiguous()
                changed += not t.equal(shard[k])
                shard[k] = t
        save_file(shard, out / f.name, metadata={"format": "pt"})
    if missing := [k for k in new if k not in seen and not (k == "lm_head.weight" and model.config.tie_word_embeddings)]:
        raise ValueError(f"tuned tensors with no place in the base: {missing[:5]}")
    print(f"{changed} of {len(seen)} tensors changed")


def q4_0(w):
    """What `w` becomes in a GGUF Q4_0 file: 32 weights share one float16 scale, 16 levels."""
    import torch
    x = w.float().reshape(-1, 32)
    top = x.gather(1, x.abs().argmax(1, keepdim=True))
    d = top / -8
    inv = torch.where(d == 0, torch.zeros_like(d), 1 / d)
    q = torch.trunc(x * inv + 8.5).clamp(0, 15) - 8
    return (q * d.half().float()).reshape(w.shape)


def train_as_q4_0(model) -> dict[str, bool]:
    """Every LoRA layer computes with its merged weight rounded to Q4_0; gradients skip the rounding.
    Returns a switch: with "whole" on, the layers use the base weight alone, unrounded."""
    import types

    import torch
    from peft.tuners.lora import Linear

    def forward(self, x, *_a, **_k):
        base, name = self.get_base_layer(), self.active_adapters[0]
        if switch["whole"]:
            return torch.nn.functional.linear(x, base.weight, base.bias)
        with torch.autocast("cuda", enabled=False):
            full = base.weight.float() + self.scaling[name] * (self.lora_B[name].weight @ self.lora_A[name].weight)
            with torch.no_grad():
                shift = q4_0(full.to(torch.bfloat16)) - full      # the file is made from bfloat16 weights
            weight = (full + shift).to(x.dtype)
        return torch.nn.functional.linear(x, weight, base.bias)

    switch = {"whole": False}
    layers = [m for m in model.modules() if isinstance(m, Linear)]
    for m in layers:
        if m.get_base_layer().weight.shape[1] % 32:
            raise ValueError("row length is not a multiple of 32")
        m.forward = types.MethodType(forward, m)
    print("layers trained as Q4_0:", len(layers))
    return switch


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, nargs="+")
    ap.add_argument("--base", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--rank", type=int, default=64)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--micro", type=int, default=8)
    ap.add_argument("--max-len", type=int, default=4096)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--q4", action="store_true", help="train with the weights rounded as the Q4_0 file will be")
    ap.add_argument("--distill", type=int, default=0, metavar="N",
                    help="match --base's own token probabilities through the Q4_0 rounding, on every "
                         "target token and N prompt tokens per example, instead of learning the targets")
    ap.add_argument("--dev", type=float, default=0.04, help="share of task families held back for the dev loss")
    ap.add_argument("--dry-run", action="store_true", help="encode the data, print one example and stop")
    args = ap.parse_args()

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    tok = AutoTokenizer.from_pretrained(args.base)
    opening = NO_THINK if "enable_thinking" in (tok.chat_template or "") else ""
    rows = [json.loads(x) for p in args.data for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]
    # Chosen by name, so a family is held back in every data set or in none and dev losses can be compared.
    held = {f for f in (r.get("family") or r["task"] for r in rows) if zlib.crc32(f.encode()) % 1000 < args.dev * 1000}
    train, long = encode([r for r in rows if (r.get("family") or r["task"]) not in held], tok, args.max_len, opening)
    dev, _ = encode([r for r in rows if (r.get("family") or r["task"]) in held], tok, args.max_len, opening)
    print(f"{len(rows)} examples, {len(train)} train, {len(dev)} dev, {long} too long; "
          f"{sum(len(x[0]) - x[1] for x in train)} target tokens")
    if args.dry_run:
        ids, n, _w = train[0]
        print(tok.decode(ids[max(0, n - 200):n]), "\n>>>", tok.decode(ids[n:]))
        return 0

    from peft import LoraConfig, get_peft_model
    model = AutoModelForCausalLM.from_pretrained(args.base, dtype=torch.bfloat16, attn_implementation="sdpa").cuda()
    model.config.use_cache = False
    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()
    targets = ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj",
               "in_proj_qkv", "in_proj_z", "out_proj"]   # the last three: Qwen3.5's linear-attention layers
    model = get_peft_model(model, LoraConfig(r=args.rank, lora_alpha=args.rank, lora_dropout=0.0,
                                             target_modules=targets, task_type="CAUSAL_LM"))
    model.print_trainable_parameters()
    switch = train_as_q4_0(model) if args.q4 or args.distill else {}
    params = [p for p in model.parameters() if p.requires_grad]
    for p in params:
        p.data = p.data.float()
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.0, fused=True)
    per_epoch = math.ceil(len(train) / args.batch)
    total = max(1, int(per_epoch * args.epochs))
    warm = max(1, int(0.04 * total))
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min((s + 1) / warm, 0.5 * (1 + math.cos(math.pi * min(1.0, s / total)))))

    def loss_of(group, data):
        n = max(len(data[i][0]) for i in group)
        ids = torch.full((len(group), n), tok.pad_token_id)
        mask = torch.zeros_like(ids)
        lab = torch.full_like(ids, -100)
        wt = torch.zeros(len(group))
        for k, i in enumerate(group):
            x, p, w = data[i]
            ids[k, :len(x)] = torch.tensor(x)
            mask[k, :len(x)] = 1
            lab[k, p:len(x)] = torch.tensor(x[p:])
            wt[k] = w
        ids, mask, lab, wt = ids.cuda(), mask.cuda(), lab.cuda(), wt.cuda()
        with torch.autocast("cuda", dtype=torch.bfloat16):
            # score the target tokens and nothing else: all positions would need tens of GB
            net = model.get_base_model()
            hidden = net.model(input_ids=ids, attention_mask=mask).last_hidden_state[:, :-1]
            lab, keep = lab[:, 1:], lab[:, 1:] != -100
            logits = net.lm_head(hidden[keep])
        flat = torch.nn.functional.cross_entropy(logits.float(), lab[keep], reduction="none")
        w = wt[:, None].expand_as(keep)[keep]
        return (flat * w).sum(), w.sum()

    def distill_loss_of(group, data):
        """Summed KL(whole model || rounded model) and the number of tokens."""
        ids, mask, keep = pad(group, data)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            net = model.get_base_model()
            with torch.no_grad():
                switch["whole"] = True
                want = net.lm_head(net.model(input_ids=ids, attention_mask=mask).last_hidden_state[keep])
                want = torch.log_softmax(want.float(), -1)
                switch["whole"] = False
            got = net.lm_head(net.model(input_ids=ids, attention_mask=mask).last_hidden_state[keep])
        kl = torch.nn.functional.kl_div(torch.log_softmax(got.float(), -1), want, reduction="sum", log_target=True)
        return kl, keep.sum()

    def pad(group, data):
        n = max(len(data[i][0]) for i in group)
        ids = torch.full((len(group), n), tok.pad_token_id)
        mask = torch.zeros_like(ids)
        keep = torch.zeros_like(ids, dtype=torch.bool)
        for k, i in enumerate(group):
            x, p, _w = data[i]
            ids[k, :len(x)] = torch.tensor(x)
            mask[k, :len(x)] = 1
            keep[k, p - 1:len(x) - 1] = True            # the positions that predict a target token
            keep[k, pick.sample(range(p - 1), min(args.distill, p - 1))] = True
        return ids.cuda(), mask.cuda(), keep.cuda()

    pick = random.Random(args.seed)
    step_loss = distill_loss_of if args.distill else loss_of

    @torch.no_grad()
    def dev_loss():
        if not dev:
            return None
        model.eval()
        s = c = 0.0
        for g in batches(dev, args.micro, random.Random(0)):
            a, b = step_loss(g, dev)
            s, c = s + a.item(), c + b.item()
        model.train()
        return round(s / c, 4)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "args.json").write_text(json.dumps(vars(args), indent=2), encoding="utf-8")
    log = (out / "log.jsonl").open("w", encoding="utf-8")
    step, t0 = 0, time.time()
    print("dev loss before", dev_loss(), flush=True)
    while step < total:
        for group in batches(train, args.batch, rng):
            if step >= total:
                break
            tokens = sum(len(train[i][0]) - train[i][1] + min(args.distill, train[i][1] - 1) for i in group)
            acc = 0.0
            for j in range(0, len(group), args.micro):
                s, _c = step_loss(group[j:j + args.micro], train)
                (s / tokens).backward()
                acc += s.item() / tokens
            norm = torch.nn.utils.clip_grad_norm_(params, 1.0).item()
            opt.step()
            sched.step()
            opt.zero_grad(set_to_none=True)
            step += 1
            row = {"step": step, "loss": round(acc, 4), "norm": round(norm, 3), "s": round(time.time() - t0)}
            if step % max(1, total // 6) == 0 or step == total:
                row["dev"] = dev_loss()
            log.write(json.dumps(row) + "\n")
            log.flush()
            if step % 10 == 0 or "dev" in row:
                print(f"{step}/{total}", row, flush=True)
            if not math.isfinite(acc):
                print("loss is not finite", file=sys.stderr)
                return 1

    save_merged(model.merge_and_unload().to(torch.bfloat16), args.base, out / "merged")
    print("saved", out / "merged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
