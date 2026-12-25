#!/usr/bin/env python3
"""training/collect.py: run tasks through Hex with a teacher, keep what passes.

Each task is an evals.runner.Case. The teacher replaces sa.call_llm, so the
prompt, history condensing, tool dispatch, nudges and paging are the shipped
ones, sized to the NPU model's input budget. A run that passes its verify
yields one example per model call: the messages the probe saw go out
(on_request) and the reply that came back. When a step needed a retry, only
the attempt that was accepted is kept, so a reply the parser refused never
becomes a target.

    python training/collect.py --teacher bedrock:qwen.qwen3-coder-next --runs 2 \
        --out docs/local/taskbank/pilot.jsonl
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexcli.agent as sa  # noqa: E402
from evals import runner  # noqa: E402
from evals.runner import Case, Trace  # noqa: E402

# The input budget npurun advertises for the 4K bundle (CLAUDE.md §1). The
# teacher has no /v1/models to sync from, so it is pinned: histories,
# paging and tool-output budgets then come out the size the 4B will see.
NPU_INPUT_BUDGET = 3_696

TeacherFn = Callable[[list[dict[str, str]], int], str]


# Where an example says the work happened. The sandbox and the home folder
# carry a temp name and the owner's user name; neither belongs in training.
NEUTRAL_PROJECT = r"C:\Users\user\project"
NEUTRAL_HOME = r"C:\Users\user"


def acted_completion(raw: str) -> str:
    """The reply as Hex acted on it, in the protocol's compact form.

    Hex executes a reply's first JSON object and nothing after it, so a
    batched second action (or a finish that reports output not yet seen)
    never happened and must not become a target. A reply with no object was
    taken as a prose finish; it is written as the finish it was.
    """
    start = raw.find("{")
    if start >= 0:
        try:
            obj, _end = json.JSONDecoder().raw_decode(raw[start:])
        except ValueError:
            obj = None
        if isinstance(obj, dict) and "action" in obj:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return json.dumps({"action": "finish", "message": raw.strip()},
                      ensure_ascii=False, separators=(",", ":"))


def neutralize(text: str, real: list[tuple[str, str]]) -> str:
    """Replace each real path with its neutral one, in every spelling it
    reaches the model in: plain, JSON-escaped and forward-slashed."""
    for path, neutral in real:
        for a, b in ((path, neutral),
                     (path.replace("\\", "\\\\"), neutral.replace("\\", "\\\\")),
                     (path.replace("\\", "/"), neutral.replace("\\", "/"))):
            text = text.replace(a, b)
    return text


class CollectTrace(Trace):
    """A Trace that also keeps the exact request of every model call."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: dict[tuple[int, int], list[dict[str, str]]] = {}
        self.sandbox = ""

    def on_start(self, system_prompt: str, messages: list[dict[str, str]]) -> None:
        super().on_start(system_prompt, messages)
        self.sandbox = str(Path.cwd())  # _EvalEnv has already moved into it

    def on_request(self, step: int, attempt: int, messages: list[dict[str, str]]) -> None:
        self.requests[(step, attempt)] = [dict(m) for m in messages]

    def examples(self) -> list[dict[str, Any]]:
        """One (messages, completion) pair per step: its last attempt."""
        real = [(p, n) for p, n in ((self.sandbox, NEUTRAL_PROJECT),
                                    (str(Path.home()), NEUTRAL_HOME)) if p]
        last: dict[int, Any] = {}
        for call in self.llm_calls:
            last[call.step] = call
        out = []
        for step in sorted(last):
            call = last[step]
            messages = self.requests.get((step, call.attempt))
            if messages is None:
                continue
            out.append({
                "step": step, "attempt": call.attempt,
                "messages": [{**m, "content": neutralize(m.get("content", ""), real)} for m in messages],
                "completion": neutralize(acted_completion(call.raw), real),
            })
        return out


def teacher_call_llm(teacher: TeacherFn) -> Callable[..., tuple[str, int]]:
    """A drop-in for sa.call_llm that asks the teacher instead."""
    def call_llm(config: dict[str, Any], messages: list[dict[str, str]], token_key: str,
                 *, label: str = "thinking", json_format: bool = False) -> tuple[str, int]:
        max_tokens = int(config.get(token_key) or config.get("max_output_tokens") or 1024)
        return teacher([dict(m) for m in messages], max_tokens), 0
    return call_llm


def collection_config(base: dict[str, Any]) -> dict[str, Any]:
    """The live NPU config with the backend's side channels turned off."""
    config = dict(base)
    config["context_window_tokens"] = NPU_INPUT_BUDGET
    config["_context_window_synced"] = True
    config["prewarm_after_turn"] = False
    return config


@contextlib.contextmanager
def teacher_backend(teacher: TeacherFn) -> Iterator[None]:
    saved = (sa.call_llm, runner.Trace)
    sa.call_llm = teacher_call_llm(teacher)
    runner.Trace = CollectTrace  # run_case_once builds its trace by this name
    try:
        yield
    finally:
        sa.call_llm, runner.Trace = saved


@dataclass
class Collected:
    case_id: str
    kind: str
    ok: bool
    invalid: bool
    detail: str
    examples: list[dict[str, Any]] = field(default_factory=list)


def collect_case(config: dict[str, Any], case: Case, teacher: TeacherFn) -> Collected:
    with teacher_backend(teacher):
        outcome = runner.run_case_once(config, case)
    trace = outcome.trace
    examples = trace.examples() if isinstance(trace, CollectTrace) and outcome.ok else []
    return Collected(case.id, case.tag or case.category, outcome.ok, outcome.invalid,
                     outcome.detail, examples)


def write_examples(path: Path, collected: Collected, run: int) -> int:
    with path.open("a", encoding="utf-8") as f:
        for ex in collected.examples:
            f.write(json.dumps({"task": collected.case_id, "kind": collected.kind,
                                "run": run, **ex}, ensure_ascii=False) + "\n")
    return len(collected.examples)


def main(argv: list[str] | None = None) -> int:
    from training import tasks
    from training.teacher import make_teacher

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--teacher", required=True, help="bedrock:<modelId>")
    ap.add_argument("--set", default="pilot", help="task set name in training.tasks")
    ap.add_argument("--case", action="append", help="only these task ids")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    cases = tasks.task_set(args.set)
    if args.case:
        cases = [c for c in cases if c.id in set(args.case)]
    teacher = make_teacher(args.teacher)
    # Unattended: a consent prompt (sensitive or destructive command) is
    # denied at once instead of waiting out its idle timeout.
    sa.ui.CONFIRM_TIMEOUT_S = 0.05
    config = collection_config(runner.load_live_config())
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    passed = total = kept = 0
    for case in cases:
        for run in range(args.runs):
            got = collect_case(config, case, teacher)
            total += 1
            passed += got.ok
            kept += write_examples(out, got, run)
            verdict = "INVALID" if got.invalid else ("PASS" if got.ok else "FAIL")
            print(f"{case.id:28s} run {run}  {verdict:7s} {len(got.examples)} ex  {got.detail[:90]}")
    print(f"\n{passed}/{total} runs passed, {kept} examples -> {out}")
    from training.teacher import USAGE
    for model, used in USAGE.items():
        print(f"{model}: {used['calls']} calls, {used['input']:,} input / {used['output']:,} output tokens")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
