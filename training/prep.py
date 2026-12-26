#!/usr/bin/env python3
"""training/prep.py: collected runs -> training examples.

    python training/prep.py --out train.jsonl t1.jsonl d1.jsonl

A run that passed can still hold steps nobody should copy. Dropped here: an
answer the harness sent back, a call that failed, a call repeated unchanged,
a reply that describes an action instead of taking it, and anything naming
the machine it was collected on.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path

EDITS = ("edit_file", "write_file", "append_file")
RERUNS = ('{"action":"run_code"', '{"action":"run_command"')
MACHINE = ("hexeval", "administrator", ".shellai")


def canonical(completion: str) -> tuple[dict, str]:
    obj = json.loads(completion)
    note = {"note": " ".join(str(obj["note"]).split())} if str(obj.get("note") or "").strip() else {}
    if obj.get("action") == "finish":
        args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
        obj = {"action": "finish", "message": str(obj.get("message") or args.get("message") or "").strip()}
    else:
        obj = {"action": obj["action"], "args": obj.get("args") or {}}
    obj = {**note, **obj}
    return obj, json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def without_notes(example: dict) -> dict:
    """The same example in the shape that has no note: the matched half of a comparison."""
    from hexcli import prompts
    head = lambda t: t.split("\n", 1)[0]  # noqa: E731
    assert head(prompts._NOTE_TEMPLATE) == head(prompts._LEAN_TEMPLATE)

    def bare(text: str) -> str:
        try:
            obj, end = json.JSONDecoder(strict=False).raw_decode(text)
        except ValueError:
            return text
        if not isinstance(obj, dict) or "note" not in obj:
            return text
        obj.pop("note")
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + text[end:]

    lean, note = prompts._LEAN_TEMPLATE.split("\n"), prompts._NOTE_TEMPLATE.split("\n")
    extra = next(x for x in note if x.startswith('"note" comes first'))
    messages = []
    for m in example["messages"]:
        text = m["content"]
        if m["role"] == "system":
            assert text.count(extra + "\n") == 1, "not recorded with notes"
            text = text.replace(extra + "\n", "").replace('{"note":"...","action"', '{"action"')
        elif m["role"] == "assistant":
            text = bare(text)
        messages.append({**m, "content": text})
    assert len(lean) + 1 == len(note)
    return {**example, "messages": messages, "completion": bare(example["completion"])}


def failed(result: str) -> bool:
    return result.removeprefix("<tool_response>\n").removeprefix("Tool output:").lstrip().startswith("Error:")


def clean_run(steps: list[dict]) -> tuple[list[dict], collections.Counter]:
    """The steps of one run worth copying, and why the others are not."""
    why: collections.Counter = collections.Counter()
    out = []
    steps = sorted(steps, key=lambda e: e["step"])
    seen = set()
    for i, e in enumerate(steps):
        obj, text = canonical(e["completion"])
        call = json.dumps({k: v for k, v in obj.items() if k != "note"}, ensure_ascii=False, separators=(",", ":"))
        after = steps[i + 1]["messages"][-1]["content"] if i + 1 < len(steps) else ""
        everything = (text + json.dumps(e["messages"][1:], ensure_ascii=False)).lower()
        if obj["action"] == "finish" and after:
            reason = "answer sent back"
        elif obj["action"] == "finish" and (not obj["message"] or '{"action"' in obj["message"].replace(" ", "")):
            reason = "no answer in it"
        elif failed(after):
            reason = "call failed"
        elif call in seen:
            reason = "repeated"
        elif any(w in everything for w in MACHINE):
            reason = "names the machine"
        else:
            reason = ""
            out.append({**e, "completion": text})
        if obj["action"] in EDITS and not failed(after):
            seen = {t for t in seen if not t.startswith(RERUNS)}      # running it again is now the right step
        seen.add(call)
        why[reason or "kept"] += 1
    return out, why


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    why: collections.Counter = collections.Counter()
    kept, seen = [], set()
    for path in args.files:
        runs = collections.defaultdict(list)
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            runs[e["task"], e["run"]].append(e)
        for steps in runs.values():
            good, reasons = clean_run(steps)
            why += reasons
            for e in good:
                key = (json.dumps(e["messages"], sort_keys=True), e["completion"])
                if key in seen:
                    why["same as another"] += 1
                    continue
                seen.add(key)
                kept.append(e)
    Path(args.out).write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept), encoding="utf-8")
    print(f"{len(kept)} examples from {len({e['task'] for e in kept})} tasks -> {args.out}")
    print(dict(why))
    print(collections.Counter(json.loads(e["completion"])["action"] for e in kept).most_common())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
