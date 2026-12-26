#!/usr/bin/env python3
"""evals/test_handoff.py: the /handoff file. Offline: no model server is needed."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hexcli import handoff, repl  # noqa: E402

TALK = [{"role": "user", "content": "rename the port setting"}, {"role": "assistant", "content": "Renamed it."}]


def test_changes_are_measured_from_before_the_session() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        (root / "a.ini").write_text("host=x\nserver_port=2\n", encoding="utf-8")
        (root / "new.txt").write_text("hello\n", encoding="utf-8")
        (root / "same.txt").write_text("one\n", encoding="utf-8")
        a, new, same = (str(root / n) for n in ("a.ini", "new.txt", "same.txt"))
        stack = [{a: "host=x\r\nport=1\r\n"}, {}, {a: "host=x\nport=2\n", new: None, same: "one\n", str(root / "gone.txt"): "bye\n"}]
        text = handoff.build(TALK, stack, [], root)
        assert "### a.ini (changed)" in text and "-port=1\n+server_port=2" in text, text
        assert "### new.txt (created)" in text and "+hello" in text
        assert "### gone.txt (deleted)" in text and "-bye" in text
        assert "same.txt" not in text, "a file put back as it was is not a change"
        assert "**Asked:** rename the port setting" in text and "**Answered:** Renamed it." in text


def test_failures_and_unfinished_turns_are_listed_once() -> None:
    call = {"tool": "run_command", "args_summary": {"command": "pytest"}, "status": "error"}
    turns = [{"prompt": "run the tests", "completion_status": "stopped early", "tool_calls": [call, call]},
             {"prompt": "fine", "completion_status": "completed", "tool_calls": [{**call, "status": "ok"}]}]
    text = handoff.build(TALK, [], turns, Path.cwd())
    assert "- Stopped early: run the tests" in text and text.count("- Failed `run_command` pytest") == 1, text
    assert ": fine" not in text and "No file is different." in text


def test_a_clean_session_has_no_failure_section() -> None:
    assert "## Unfinished" not in handoff.build(TALK, [], [], Path.cwd())


def test_command_writes_the_file_and_declines_an_empty_session() -> None:
    import os
    here, said = os.getcwd(), []
    cprint = repl.sa.cprint
    from hexcli import agent
    agent.cprint = lambda text="", *a, **k: said.append(text)
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            repl._write_handoff({"id": "none", "messages": []}, [])
            assert said == ["  Nothing to hand off."] and not Path(".shellai").exists()
            repl._write_handoff({"id": "h", "messages": TALK}, [])
            assert "Renamed it." in Path(".shellai/handoff.md").read_text(encoding="utf-8")
            assert said[-1].endswith("handoff.md."), said
        finally:
            os.chdir(here)
            agent.cprint = cprint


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
