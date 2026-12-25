#!/usr/bin/env python3
"""training/test_prep.py: which collected steps become training targets."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from training.prep import clean_run  # noqa: E402


def run(*steps: tuple[dict, str]) -> list[dict]:
    """(action, the message it was answering) per step."""
    return [{"step": i, "task": "t", "run": 0, "completion": json.dumps(a),
             "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": seen}]}
            for i, (a, seen) in enumerate(steps)]


READ = {"action": "read_file", "args": {"path": "a.txt"}}
EDIT = {"action": "edit_file", "args": {"path": "a.txt", "old_string": "x", "new_string": "y"}}
DONE = {"action": "finish", "message": "Changed x to y."}


def actions(steps: list[dict]) -> list[str]:
    return [json.loads(e["completion"])["action"] for e in clean_run(steps)[0]]


def test_a_clean_run_is_kept_whole() -> None:
    assert actions(run((READ, "change x"), (EDIT, "Tool output:\nx"), (DONE, "Tool output:\nEdited"))) == [
        "read_file", "edit_file", "finish"]


def test_an_answer_the_harness_sent_back_is_not_a_target() -> None:
    assert actions(run((DONE, "change x"), (READ, "You changed nothing."), (EDIT, "Tool output:\nx"),
                       ({**DONE, "message": "Now changed."}, "Tool output:\nEdited"))) == [
        "read_file", "edit_file", "finish"]


def test_a_failed_call_is_dropped_and_the_recovery_kept() -> None:
    bad = {"action": "read_file", "args": {"path": "b.txt"}}
    assert actions(run((bad, "change x"), (READ, "Tool output:\nError: no b.txt"),
                       (DONE, "Tool output:\nx"))) == ["read_file", "finish"]


def test_a_repeat_is_dropped() -> None:
    assert actions(run((READ, "q"), (READ, "Tool output:\nx"), (DONE, "Tool output:\nx"))) == ["read_file", "finish"]


def test_a_nested_message_is_written_in_the_documented_form() -> None:
    good, _why = clean_run(run(({"action": "finish", "args": {"message": "42"}}, "how many")))
    assert good[0]["completion"] == '{"action":"finish","message":"42"}'


def test_an_answer_that_only_describes_an_action_is_dropped() -> None:
    assert actions(run(({"action": "finish", "message": 'I will fix it. {"action":"edit_file"}'}, "fix it"))) == []


def test_steps_naming_the_machine_are_dropped() -> None:
    assert actions(run((DONE, r"C:\Temp\hexeval_ab12\a.txt"))) == []


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL  {t.__name__}: {exc}")
    print(f"{len(tests) - failures}/{len(tests)} passed")
    raise SystemExit(1 if failures else 0)
