#!/usr/bin/env python3
"""evals/test_handoff.py: the /handoff file. Offline: no model server is needed."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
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
             {"prompt": "fine", "completion_status": "completed", "tool_calls": [{"tool": "run_command", "args_summary": {"command": "dir"}, "status": "ok"}]}]
    text = handoff.build(TALK, [], turns, Path.cwd())
    assert "- Stopped early: run the tests" in text and text.count("- Failed `run_command` pytest") == 1, text
    assert ": fine" not in text and "No file is different." in text


def test_a_clean_session_has_no_failure_section() -> None:
    assert "## Unfinished" not in handoff.build(TALK, [], [], Path.cwd())


def test_a_failure_that_later_worked_is_not_listed() -> None:
    call = {"tool": "run_command", "args_summary": {"command": "pytest"}}
    turns = [{"prompt": "x", "completion_status": "completed",
              "tool_calls": [{**call, "status": "failed"}, {**call, "status": "ok"}]}]
    assert "## Unfinished" not in handoff.build(TALK, [], turns, Path.cwd())
    turns[0]["tool_calls"].reverse()
    assert "- Failed `run_command` pytest" in handoff.build(TALK, [], turns, Path.cwd())


def test_a_command_that_exits_with_an_error_counts_as_failed() -> None:
    from hexcli import agent
    assert agent._FAILED_EXIT_RE.match("Exit code: 1\n") and agent._FAILED_EXIT_RE.match("Exit code: TIMEOUT (5s)")
    assert not agent._FAILED_EXIT_RE.match("Exit code: 0\nExit code: 1") and not agent._FAILED_EXIT_RE.match("fine")


def test_files_a_command_wrote_are_listed_without_the_old_ones() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for name in ("old.txt", "made.txt", "edited.txt"):
            (root / name).write_text("x\n", encoding="utf-8")
        os.utime(root / "old.txt", (1, 1))
        start = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        text = handoff.build(TALK, [{str(root / "edited.txt"): "y\n"}], [{"prompt": "x", "timestamp": start}], root)
        others = text.split("## Also changed")[1]
        assert "- made.txt" in others and "old.txt" not in text and "- edited.txt" not in others, text


def _in_folder(steps) -> None:  # noqa: ANN001
    from hexcli import agent
    here, said, saved = os.getcwd(), [], agent.cprint
    agent.cprint = lambda text="", *a, **k: said.append(text)
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            steps(said)
        finally:
            os.chdir(here)
            agent.cprint = saved


def test_command_leaves_a_note_and_declines_an_empty_session() -> None:
    def steps(said: list[str]) -> None:
        repl._handoff({"id": "none", "messages": []}, [])
        assert said == ["  Nothing to hand off."] and not Path(".shellai").exists()
        repl._handoff({"id": "h", "messages": TALK}, [])
        assert "Renamed it." in Path(".shellai/handoff-to-claude.md").read_text(encoding="utf-8")
    _in_folder(steps)


def test_picking_up_a_note_loads_it_once_and_leaves_nothing_behind() -> None:
    def steps(said: list[str]) -> None:
        from hexcli import agent
        Path(".shellai").mkdir()
        Path(".shellai/handoff-to-hex.md").write_text("The parser is done; tests are next. " + "x" * 5000, encoding="utf-8")
        session = {"id": "pick", "messages": []}
        with contextlib.redirect_stdout(io.StringIO()):
            repl._handoff(session, [])
        first, reply = session["messages"]
        assert "not as a request" in first["content"] and "The parser is done" in first["content"]
        assert len(first["content"]) < 2300 and reply["role"] == "assistant"
        assert "first part" in said[-1] and Path(".shellai/handoff-to-hex.md").exists(), "the unread part stays"
        rest = first["content"].split("\n\n", 1)[1]
        while Path(".shellai").exists():
            rest += handoff.take(Path.cwd())[0]
        assert rest.count("x") == 5000 + "The parser is done; tests are next. ".count("x")
        assert agent.pop_undo_snapshots(session) == {}
        Path(".shellai").mkdir()
        Path(".shellai/AGENTS.md").write_text("keep", encoding="utf-8")
        Path(".shellai/handoff-to-hex.md").write_text("again", encoding="utf-8")
        assert handoff.take(Path.cwd()) == ("again", False) and Path(".shellai/AGENTS.md").exists()
    _in_folder(steps)


def test_the_prompt_loop_announces_a_note_and_runs_both_directions() -> None:
    """Two real sessions in one folder: the first picks up Claude Code's note, the second leaves one."""
    import unittest.mock as um

    from hexcli import agent, sessions

    def session(*typed: str) -> str:
        lines, out = iter(typed), io.StringIO()

        def read(_prompt: str) -> str:
            try:
                return next(lines)
            except StopIteration:
                raise EOFError from None
        config = {**agent.DEFAULT_CONFIG, "backend": "mock", "memory_enabled": False, "chat_log_enabled": False,
                  "status_bar": False, "prompt_split": False, "live_streaming": False}
        with (um.patch.object(repl.lineedit, "make_reader", lambda *a, **k: read), contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(out)):
            assert repl.run_repl(config) == 0
        return out.getvalue()

    def steps(_said: list[str]) -> None:
        with um.patch.object(sessions, "HISTORY_PATH", Path("history.json").resolve()):
            Path(".shellai").mkdir()
            Path(".shellai/handoff-to-hex.md").write_text("Next: add a test for parse().", encoding="utf-8")
            Path("n.txt").write_text("one\n", encoding="utf-8")
            agent.set_mock_responses([
                '{"action":"edit_file","args":{"path":"n.txt","old_string":"one","new_string":"two"}}',
                '{"action":"read_file","args":{"path":"n.txt"}}', '{"action":"finish","message":"Changed one to two."}'])
            text = session("/handoff", "in n.txt change one to two", "/handoff")
            assert "Next: add a test for parse()." in text, text
            note = Path(".shellai/handoff-to-claude.md").read_text(encoding="utf-8")
            assert not Path(".shellai/handoff-to-hex.md").exists()
            assert "**Asked:** in n.txt change one to two" in note and "-one\n+two" in note, note
            assert any("Claude Code left a handoff" in x for x in _said) and any("Handoff written" in x for x in _said), _said
            _said.clear()
            agent.set_mock_responses(['{"action":"run_command","args":{"command":"exit 3"}}',
                                      '{"action":"finish","message":"It failed."}'])
            session("run exit 3 for me", "/new", "/handoff")
            assert any("Nothing to hand off" in x for x in _said), "the earlier session is not handed off"
            with um.patch.object(handoff, "take", side_effect=PermissionError("in use")):
                session("/handoff")
            assert any("The handoff failed: in use" in x for x in _said), _said
    _in_folder(steps)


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
