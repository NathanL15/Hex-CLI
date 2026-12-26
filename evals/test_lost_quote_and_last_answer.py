#!/usr/bin/env python3
"""evals/test_lost_quote_and_last_answer.py — a command whose last quote the
model left out, a command PowerShell cannot read, and a turn that runs out of
steps.

Usage:
    python evals/test_lost_quote_and_last_answer.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest.mock
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hexcli.agent as sa
from hexcli import parsing, sessions

sa.ui.CONFIRM_TIMEOUT_S = 0.05
_SHELL = shutil.which("pwsh") or "powershell.exe"
_CFG: dict[str, Any] = {**sa.DEFAULT_CONFIG, "backend": "mock", "memory_enabled": False, "max_agent_steps": 3,
                        "tool_output_limit": 4000, "workspace_write_scope": False}
_FINISH = '{"action":"finish","message":"Renamed."}'


def _command(raw: str) -> str:
    return str(sa._close_lost_quote(raw, parsing.parse_agent_action(raw))["args"]["command"])


def _reply(command: str) -> str:
    """The model's reply with the quotes inside the command left bare."""
    return '{"action":"run_command","args":{"command":"' + command + '"}}'


def test_the_last_quote_comes_back() -> None:
    """Shapes from recorded runs. The reply has one quote where the command
    and the JSON string both need one."""
    for cmd in ('Rename-Item "a.csv" -NewName "b.csv', 'git add menu.txt && git commit -m "Add winter menu',
                'python -c "print((88.0 - 32) * 5/9)', 'Move-Item -Path "music/loop.wav" -Destination "duplicates/',
                'systeminfo | findstr /B /C:"System Boot'):
        assert _command(_reply(cmd)) == cmd + '"', _command(_reply(cmd))


def test_a_command_that_reads_as_it_is_stays_as_it_is() -> None:
    whole = json.dumps({"action": "run_command", "args": {"command": 'Rename-Item "a.csv" -NewName "b.csv"'}})
    assert _command(whole) == 'Rename-Item "a.csv" -NewName "b.csv"'
    # Escaped properly by the model: its own text, broken or not.
    own = json.dumps({"action": "run_command", "args": {"command": 'Write-Output "x'}})
    assert _command(own) == 'Write-Output "x'


def test_a_stray_quote_inside_a_command_is_not_closed_at_the_end() -> None:
    """The stray quote is before the pipe. A quote at the end would turn the
    pipe into text and run something else."""
    cmd = 'Get-ChildItem "downloads" | Select-Object Name, @{N=\'KB\';E={$_.Length}}" | Format-Table -AutoSize'
    assert not _command(_reply(cmd)).endswith('AutoSize"')


def test_a_quote_lost_before_an_option_or_a_command_is_left_alone() -> None:
    """A quote at the end would commit without the push, or make a folder
    named `out -Force`."""
    for cmd in ('git add . && git commit -m "fix && git push', 'New-Item -ItemType Directory -Path "out -Force'):
        assert not _command(_reply(cmd)).endswith('"'), cmd


def test_a_repaired_command_works_in_a_turn() -> None:
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        Path("a.csv").write_text("x", encoding="utf-8")
        sa.set_mock_responses([_reply('Rename-Item "a.csv" -NewName "b.csv'), _FINISH])
        sa.run_autopilot(_CFG, [], "rename a.csv to b.csv", _SHELL)
        assert Path("b.csv").exists() and not Path("a.csv").exists()


def test_the_repaired_command_is_the_one_that_is_classified() -> None:
    seen: list[str] = []
    with unittest.mock.patch("hexcli.agent.safety.classify_command", side_effect=lambda c: seen.append(c) or "caution"), \
         unittest.mock.patch("hexcli.agent.run_command_tool", return_value="Exit code: 0"):
        sa.set_mock_responses([_reply('Rename-Item "a.csv" -NewName "b.csv'), _FINISH])
        sa.run_autopilot(_CFG, [], "rename a.csv to b.csv", _SHELL)
    assert seen == ['Rename-Item "a.csv" -NewName "b.csv"'], seen


def test_a_command_powershell_cannot_read_says_why() -> None:
    """pwsh 7 exits 1 with no text at all on an unfinished command."""
    out = sa.execute_tool_call(_CFG, {"tool": "run_command", "args": {"command": 'Write-Output "x'}}, _SHELL)
    assert out.startswith("Exit code: 1") and "terminator" in out, out


def test_a_silent_failure_that_reads_fine_gets_no_note() -> None:
    out = sa.execute_tool_call(_CFG, {"tool": "run_command", "args": {"command": "exit 1"}}, _SHELL)
    assert out.strip() == "Exit code: 1", out


def _reads(tmp: str, n: int = 3) -> list[str]:
    files = [Path(tmp) / f"f{i}.txt" for i in range(n)]
    for f in files:
        f.write_text(f"{f.name}\n", encoding="utf-8")
    return [json.dumps({"action": "read_file", "args": {"path": f.as_posix()}}) for f in files]


def test_a_turn_out_of_steps_still_answers() -> None:
    sent: list[list[dict[str, str]]] = []
    real = sa.call_llm

    def spy(config: Any, messages: Any, *a: Any, **k: Any) -> Any:
        sent.append([dict(m) for m in messages])
        return real(config, messages, *a, **k)

    with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(sa, "call_llm", side_effect=spy):
        sa.clear_turn_stop()
        sa.set_mock_responses([*_reads(tmp), '{"action":"finish","message":"There are three files."}'])
        got = sa.run_autopilot(_CFG, [], "read everything", _SHELL)
    assert got == "There are three files.", got
    assert sa.last_turn_stopped() == "step_limit" and sa.last_turn_answered()
    # The last tool output is in the message that asks for the answer: that
    # one stays in the request whatever else is cut.
    assert len(sent) == 4 and "f2.txt" in sent[-1][-1]["content"] and "finish" in sent[-1][-1]["content"]
    assert [m["role"] for m in sent[-1][-2:]] == ["assistant", "user"]


def test_a_loop_still_answers() -> None:
    stuck = '{"action":"run_command","args":{"command":"echo stuck"}}'
    sa.clear_turn_stop()
    sa.set_mock_responses([stuck] * 3 + ['{"action":"finish","message":"It keeps printing stuck."}'])
    with unittest.mock.patch("hexcli.agent.run_command_tool", return_value="stuck"):
        got = sa.run_autopilot({**_CFG, "max_agent_steps": 8}, [], "do something stuck", _SHELL)
    assert got == "It keeps printing stuck." and sa.last_turn_answered(), got


def test_without_an_answer_the_turn_ends_as_before() -> None:
    """Another tool call or an empty reply: nothing runs, and the raw output
    is kept for the history."""
    another = '{"action":"run_command","args":{"command":"echo more"}}'
    for last in (another, " ", '{"action":"nonsense","message":"x"}'):
        with tempfile.TemporaryDirectory() as tmp:
            sa.clear_turn_stop()
            sa.set_mock_responses([*_reads(tmp), last])
            with unittest.mock.patch("hexcli.agent.run_command_tool", side_effect=AssertionError("ran")):
                got = sa.run_autopilot(_CFG, [], "read everything", _SHELL)
        assert "f2.txt" in got and not sa.last_turn_answered(), (last, got)


def test_a_failed_last_request_does_not_lose_the_turn() -> None:
    real = sa.call_llm
    calls = [0]

    def fails(*a: Any, **k: Any) -> Any:
        calls[0] += 1
        if calls[0] > 3:
            raise TimeoutError("timed out")
        return real(*a, **k)

    with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(sa, "call_llm", side_effect=fails):
        sa.clear_turn_stop()
        sa.set_mock_responses(_reads(tmp))
        got = sa.run_autopilot(_CFG, [], "read everything", _SHELL)
    assert calls[0] == 4 and "f2.txt" in got and sa.last_turn_stopped() == "step_limit"


def _after_three_failed_runs(last: str) -> str:
    run = '{"action":"run_command","args":{"command":"pytest"}}'
    sa.clear_turn_stop()
    sa.set_mock_responses([run, run, run, last])
    with unittest.mock.patch("hexcli.agent.run_command_tool", return_value="Exit code: 1\n1 failed, 2 passed"):
        return sa.run_autopilot({**_CFG, "max_agent_steps": 8}, [], "fix the bug and run the tests", _SHELL)


def test_a_success_the_last_run_disproves_is_not_the_answer() -> None:
    got = _after_three_failed_runs('{"action":"finish","message":"All tests pass and the bug is fixed."}')
    assert "1 failed" in got and "All tests pass" not in got and not sa.last_turn_answered(), got
    got = _after_three_failed_runs('{"action":"finish","message":"One test still fails, so the bug is not fixed."}')
    assert got.startswith("One test still fails") and sa.last_turn_answered(), got


def test_plain_words_that_name_a_tool_are_an_answer() -> None:
    got = _after_three_failed_runs("The run_command output shows 1 test failed.")
    assert got == "The run_command output shows 1 test failed." and sa.last_turn_answered(), got


def test_esc_during_the_last_answer_keeps_the_turn() -> None:
    real = sa.call_llm
    calls = [0]

    def cancelled(config: Any, *a: Any, **k: Any) -> Any:
        calls[0] += 1
        if calls[0] > 3:
            assert config["live_streaming"] is False, "a dropped answer must not be on screen already"
            raise sa.UserCancelled()
        return real(config, *a, **k)

    with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(sa, "call_llm", side_effect=cancelled):
        sa.clear_turn_stop()
        sa.set_mock_responses(_reads(tmp))
        got = sa.run_autopilot(_CFG, [], "read everything", _SHELL)
    assert calls[0] == 4 and "f2.txt" in got and sa.last_turn_stopped() == "step_limit"


def test_an_answer_that_claims_a_run_without_one_is_marked() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sa.clear_turn_stop()
        sa.set_mock_responses([*_reads(tmp), '{"action":"finish","message":"I ran the tests and all tests pass."}'])
        with unittest.mock.patch("hexcli.agent.ui.cprint") as shown:
            sa.run_autopilot(_CFG, [], "read everything", _SHELL)
    assert any("Nothing was run this turn." in str(c) for c in shown.call_args_list), shown.call_args_list


def test_a_pipe_gets_the_answer_and_the_stop_sentence() -> None:
    """The answer is the model's word; whether a file changed is the harness's."""
    sentence = "Stopped after edit_file failed three times on a.py; no file was changed."

    def fake(*_a: Any, **_k: Any) -> str:
        sa._mark_turn_stopped("loop", sentence)
        sa._LAST_TURN_ANSWERED = True
        return "I fixed a.py."

    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, \
         unittest.mock.patch.object(sessions, "HISTORY_PATH", Path(tmp) / "history.json"), \
         unittest.mock.patch.object(sa, "run_autopilot", fake), contextlib.redirect_stdout(out):
        sa.one_shot_autopilot({**_CFG, "telemetry_enabled": False, "chat_log_enabled": False}, "fix a.py", _SHELL)
    assert out.getvalue().split("\n")[:2] == ["I fixed a.py.", sentence], out.getvalue()


TESTS = [
    test_a_pipe_gets_the_answer_and_the_stop_sentence,
    test_the_last_quote_comes_back,
    test_a_command_that_reads_as_it_is_stays_as_it_is,
    test_a_stray_quote_inside_a_command_is_not_closed_at_the_end,
    test_a_quote_lost_before_an_option_or_a_command_is_left_alone,
    test_a_repaired_command_works_in_a_turn,
    test_the_repaired_command_is_the_one_that_is_classified,
    test_a_command_powershell_cannot_read_says_why,
    test_a_silent_failure_that_reads_fine_gets_no_note,
    test_a_turn_out_of_steps_still_answers,
    test_a_loop_still_answers,
    test_without_an_answer_the_turn_ends_as_before,
    test_a_failed_last_request_does_not_lose_the_turn,
    test_an_answer_that_claims_a_run_without_one_is_marked,
    test_a_success_the_last_run_disproves_is_not_the_answer,
    test_plain_words_that_name_a_tool_are_an_answer,
    test_esc_during_the_last_answer_keeps_the_turn,
]


def _run(fn: Any) -> bool:
    sa.set_mock_responses([])
    try:
        fn()
        print(f"  ✓ {fn.__name__}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    print(f"\nevals/test_lost_quote_and_last_answer.py — {len(TESTS)} tests\n")
    passed = sum([_run(t) for t in TESTS])
    print(f"\n{passed}/{len(TESTS)} passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
