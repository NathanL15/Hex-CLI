#!/usr/bin/env python3
"""evals/test_lean_prompt.py: the short prompt (prompt_shape) and the check that follows an edit (auto_verify).

Offline: no model server is needed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hexcli import agent as sa  # noqa: E402
from hexcli import parsing  # noqa: E402

LEAN = {**sa.DEFAULT_CONFIG, "prompt_shape": "lean"}


def prompt(config: dict, query: str = "fix app.py") -> str:
    sa.set_active_config(config)
    try:
        return sa.build_autopilot_prompt("C:/x", 15, query)
    finally:
        sa.set_active_config(None)


def test_full_prompt_is_the_default() -> None:
    assert prompt(sa.DEFAULT_CONFIG) == prompt({**sa.DEFAULT_CONFIG, "prompt_shape": "full", "drop_rules": []})
    assert "RULES:" in prompt(sa.DEFAULT_CONFIG)


def test_lean_prompt_is_short_and_every_example_is_a_valid_call() -> None:
    text = prompt(LEAN)
    assert sa.estimate_tokens(text) < 450, sa.estimate_tokens(text)
    calls = [json.loads(x) for x in text.splitlines() if x.startswith("{")]
    assert calls[0]["action"] == "finish" and len(calls) == 8
    assert all(c["action"] in parsing.TOOL_NAMES for c in calls[1:])


def test_lean_stable_prompt_does_not_change_with_the_folder() -> None:
    config = {**LEAN, "prompt_stable_prefix": True}
    sa.set_active_config(config)
    try:
        assert sa.build_autopilot_prompt("C:/a", 15, "x") == sa.build_autopilot_prompt("C:/b", 15, "x")
    finally:
        sa.set_active_config(None)


def test_dropped_rules_leave_the_others() -> None:
    kept = re.findall(r"(?m)^   (\d+)\. ", prompt({**sa.DEFAULT_CONFIG, "drop_rules": [8, 13]}))
    assert kept == [str(n) for n in range(1, 15) if n not in (8, 13)], kept


def _run(auto: bool, body: str, name: str = "a.py") -> tuple[str, list[str]]:
    seen: list[str] = []
    replies = iter([json.dumps({"action": "write_file", "args": {"path": name, "content": body}}),
                    json.dumps({"action": "finish", "message": "Wrote it."}),
                    json.dumps({"action": "finish", "message": "Wrote it, unchecked."})])

    def llm(config, messages, key, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.append(messages[-1]["content"])
        return next(replies), 0
    here = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            with unittest.mock.patch.object(sa, "call_llm", llm):
                out = sa.run_autopilot({**sa.DEFAULT_CONFIG, "auto_verify": auto, "prompt_split": False,
                                        "live_streaming": False, "memory_enabled": False, "chat_log_enabled": False},
                                       [], "make a file", "powershell.exe")
        finally:
            os.chdir(here)
    return out, seen


def test_edit_reports_its_own_check_and_needs_no_second_one() -> None:
    out, seen = _run(True, "x = 1\n")
    assert seen[1].endswith("Syntax check: OK"), seen[1]
    assert out == "Wrote it." and len(seen) == 2


def test_failed_check_is_shown_and_still_blocks_the_finish() -> None:
    _out, seen = _run(True, "def f(:\n")
    assert "Syntax check: FAIL" in seen[1], seen[1]
    assert len(seen) == 3, "a finish over a broken file goes back once"


def test_notes_are_not_checked() -> None:
    _out, seen = _run(True, "plain words", "a.txt")
    assert "Syntax check" not in seen[1]


def test_off_by_default() -> None:
    _out, seen = _run(False, "x = 1\n")
    assert "Syntax check" not in seen[1] and len(seen) == 3


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


def main() -> int:
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
