#!/usr/bin/env python3
"""evals/test_lost_quote.py — a command whose last quote the
model left out, a command PowerShell cannot read, and a turn that runs out of
steps.

Usage:
    python evals/test_lost_quote.py
"""
from __future__ import annotations

import contextlib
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
from hexcli import parsing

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


def test_a_turn_out_of_steps_asks_the_model_nothing_more() -> None:
    """A last answer-only request was tried for 3.0.1: right in 1 of 39
    stopped runs against 5 of 42 without it, and it said work was done that
    was not. The stop sentence is the harness's own and stays the result."""
    sent: list[Any] = []
    real = sa.call_llm

    def spy(*a: Any, **k: Any) -> Any:
        sent.append(a)
        return real(*a, **k)

    with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(sa, "call_llm", side_effect=spy):
        sa.clear_turn_stop()
        sa.set_mock_responses([*_reads(tmp), '{"action":"finish","message":"All files were updated."}'])
        got = sa.run_autopilot(_CFG, [], "read everything", _SHELL)
    assert len(sent) == 3 and "f2.txt" in got and "updated" not in got, (len(sent), got)
    assert sa.last_turn_stopped() == "step_limit"


TESTS = [
    test_the_last_quote_comes_back,
    test_a_command_that_reads_as_it_is_stays_as_it_is,
    test_a_stray_quote_inside_a_command_is_not_closed_at_the_end,
    test_a_quote_lost_before_an_option_or_a_command_is_left_alone,
    test_a_repaired_command_works_in_a_turn,
    test_the_repaired_command_is_the_one_that_is_classified,
    test_a_command_powershell_cannot_read_says_why,
    test_a_silent_failure_that_reads_fine_gets_no_note,
    test_a_turn_out_of_steps_asks_the_model_nothing_more,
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
    print(f"\nevals/test_lost_quote.py — {len(TESTS)} tests\n")
    passed = sum([_run(t) for t in TESTS])
    print(f"\n{passed}/{len(TESTS)} passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
