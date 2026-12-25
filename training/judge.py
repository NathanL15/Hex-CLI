"""training/judge.py: pass/fail for answers with no exit code to check.

Concept questions and pasted-code reviews are graded against a written
reference by a model that is not the teacher (gpt-oss-120b by default, so the
teacher never grades its own kind of output). It is trusted only after
agreeing with the owner's blind grades on the calibration set
(FINETUNE_PLAN.md stage 2: at least 17 of 20).
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

JUDGE_MODEL = "openai.gpt-oss-120b-1:0"
# gpt-oss reasons before it answers and the reasoning counts against the
# output cap: at 400 tokens a verdict was cut off mid-JSON (2026-10-13, cal-jax).
JUDGE_MAX_TOKENS = 2_000

RUBRIC = """\
You grade one answer from a small offline coding assistant. You get the user's \
question, a reference answer written by an expert, and the assistant's answer.

PASS when all of these hold:
- nothing in the answer is factually wrong or misleading, including side remarks, \
alternative suggestions and example code (code that would not run as written is wrong);
- it answers what was asked and contains the reference's key point (for a code \
review, it names the actual cause of the bug, not only the symptom);
- it does not refuse or ask the user for something it was already given;
- it does not call a well-known term, tool or function unknown or nonexistent \
because the user misspelled it or wrote it in lowercase;
- it does not pad itself by repeating the same point.
Extra correct detail is fine. Missing a secondary detail of the reference is fine. \
Different wording is fine.

FAIL otherwise.

Reply with one JSON object and nothing else: \
{"verdict": "pass" or "fail", "reason": "<one sentence>"}"""

AskFn = Callable[[list[dict[str, str]], int], str]


def judge(question: str, reference: str, answer: str, ask: AskFn) -> tuple[bool, str]:
    reply = ask([
        {"role": "system", "content": RUBRIC},
        {"role": "user", "content": f"QUESTION:\n{question}\n\nREFERENCE:\n{reference}\n\nANSWER:\n{answer}"},
    ], JUDGE_MAX_TOKENS)
    start = reply.find("{")
    try:
        obj, _ = json.JSONDecoder().raw_decode(reply[start:]) if start >= 0 else (None, 0)
    except ValueError:
        obj = None
    if not isinstance(obj, dict) or obj.get("verdict") not in ("pass", "fail"):
        return False, f"judge reply unreadable: {reply[:120]!r}"
    return obj["verdict"] == "pass", str(obj.get("reason", ""))


def judge_strict(question: str, reference: str, answer: str, ask: AskFn,
                 votes: int = 2) -> tuple[bool, str]:
    """Pass only when every one of `votes` independent verdicts passes.

    The judge flipped on 2 of 20 calibration answers between two runs, both
    times on an answer the owner failed. A wrong pass puts an error in a
    training target; a wrong fail only drops one example. So unanimity."""
    reasons = []
    for _ in range(votes):
        ok, reason = judge(question, reference, answer, ask)
        if not ok:
            return False, reason
        reasons.append(reason)
    return True, reasons[0]


def judge_results(results_path: Path, questions: dict[str, tuple[str, str]],
                  ask: AskFn) -> list[dict[str, Any]]:
    """Judge every trace of an evals results file. `questions` maps a task id
    to (question, reference); traces do not carry the question."""
    data = json.loads(results_path.read_text(encoding="utf-8"))
    rows = []
    for qid, case in data["cases"].items():
        if qid not in questions:
            continue
        question, reference = questions[qid]
        for run, trace in enumerate(case["traces"]):
            ok, reason = judge(question, reference, trace["final_message"], ask)
            rows.append({"id": qid, "run": run, "answer": trace["final_message"],
                         "judge": "pass" if ok else "fail", "reason": reason})
    return rows
