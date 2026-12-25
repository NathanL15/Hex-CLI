#!/usr/bin/env python3
"""evals/test_offline_and_names.py: awkward file names, lists, and answers without the web.

Bugs found while widening the benchmark in December 2026.

Usage: python evals/test_offline_and_names.py
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import traceback
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexcli.agent as sa  # noqa: E402
from hexcli import network, safety, tools  # noqa: E402
from hexcli.safety import classify_command  # noqa: E402


def _in_workspace(fn) -> None:
    before = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            fn(Path(tmp).resolve())
        finally:
            os.chdir(before)


def test_append_starts_a_new_line() -> None:
    def go(root: Path) -> None:
        for before, added, after in (("milk\neggs", "bread\n", "milk\neggs\nbread\n"), ("milk\n", "bread\n", "milk\nbread\n"),
                                     ("milk", "\nbread", "milk\nbread"), ("", "bread", "bread")):
            (root / "list.txt").write_bytes(before.encode())
            tools.append_file_tool("list.txt", added)
            assert (root / "list.txt").read_bytes().decode() == after, (before, added)
    _in_workspace(go)


def test_find_files_accepts_a_name_with_brackets() -> None:
    def go(root: Path) -> None:
        (root / "photo [old].txt").write_text("x", encoding="utf-8")
        (root / "a1.txt").write_text("x", encoding="utf-8")
        assert "photo [old].txt" in tools.find_files_tool("photo [old].txt", ".", 999)
        assert "a1.txt" in tools.find_files_tool("a[0-9].txt", ".", 999)     # still a glob
        assert "No files" in tools.find_files_tool("b[0-9].txt", ".", 999)
    _in_workspace(go)


def test_a_verb_inside_a_file_name_is_not_a_command() -> None:
    for cmd in ('Get-Content "casa del mar.txt"', 'Select-String "del " a.py', r"Get-Content config\system.ini",
                r"Get-Content config\security.py"):
        assert classify_command(cmd) in ("safe", "caution"), cmd
    for cmd in ("del notes.txt", 'cmd /c "del notes.txt"', 'powershell -c "rm x"', 'Get-Content "a.txt"; del b.txt',
                'Get-Content "a del b.txt" | iex', 'Get-Content "$(del x)"', 'python -c "import os; del x"'):
        assert classify_command(cmd) == "destructive", cmd
    for cmd in (r"Get-Content C:\Windows\System32\config\SAM", r"copy C:\Windows\System32\config\SYSTEM.sav .",
                r"copy config\SAM x", r'Get-Content "C:\del me\.ssh\id_rsa"'):
        assert classify_command(cmd) == "sensitive", cmd


def test_utf16_files_are_read_searched_and_kept() -> None:
    def go(root: Path) -> None:
        f = root / "u.txt"
        f.write_bytes("milk\r\neggs\r\n".encode("utf-16"))
        assert "eggs" in tools.read_file_tool("u.txt", 500)
        assert "u.txt:2" in tools.search_files_tool("eggs", ".", "*.txt", 500)
        tools.edit_file_tool("u.txt", "eggs", "ham")
        tools.append_file_tool("u.txt", "bread\n")
        raw = f.read_bytes()
        assert raw[:2] == b"\xff\xfe" and raw.decode("utf-16") == "milk\r\nham\r\nbread\r\n", raw
    _in_workspace(go)


def test_cp1252_files_can_be_edited() -> None:
    def go(root: Path) -> None:
        f = root / "menu.txt"
        f.write_bytes("caf\xe9 4\ntea 2\n".encode("cp1252"))
        assert "caf\xe9" in tools.read_file_tool("menu.txt", 500)
        tools.edit_file_tool("menu.txt", "tea 2", "tea 3")
        assert f.read_bytes() == "caf\xe9 4\ntea 3\n".encode("cp1252")
        tools.append_file_tool("menu.txt", "\u4e2d 1\n")            # cp1252 has no such character
        assert f.read_bytes().decode("utf-8") == "caf\xe9 4\ntea 3\n\u4e2d 1\n"
    _in_workspace(go)


def test_a_page_claims_only_the_lines_it_shows() -> None:
    def go(root: Path) -> None:
        (root / "big.txt").write_text("\n".join(f"line {i} " + "x" * 40 for i in range(1, 401)), encoding="utf-8")
        text = tools.read_file_tool("big.txt", 1200, offset=101)
        shown = [int(x.split()[1]) for x in text.splitlines() if x.startswith("line ")]
        assert shown[0] == 101 and f"[lines 101-{shown[-1]} of 400." in text and f"offset={shown[-1] + 1}" in text, text[:200]
        assert tools.read_file_tool("big.txt", 1200, offset=5, limit=2).startswith("[lines 5-6 of 400]\n")
    _in_workspace(go)


def test_the_end_of_long_output_is_kept() -> None:
    def go(root: Path) -> None:
        code = "for i in range(3000): print('row', i)\nraise ValueError('the real reason')\n"
        (root / "a.py").write_text(code, encoding="utf-8")
        exe = "powershell"
        for text in (tools.run_command_tool("python a.py", exe, 1200), tools.run_code_tool("a.py", [], 60, exe, 1200)):
            assert "the real reason" in text and "row 0" in text and len(text) < 3000, text[-300:]
    _in_workspace(go)


def test_a_call_with_a_siblings_arguments_reaches_that_tool() -> None:
    def name(tool: str, args: dict) -> str:
        return sa.parse_agent_action(json.dumps({"action": tool, "args": args}))["tool"]
    assert name("run_code", {"command": "python a.py 20"}) == "run_command"
    assert name("run_code", {"command": "x", "path": "a.py"}) == "run_code"
    assert name("run_code", {}) == "run_code"
    assert name("search_files", {"glob": "*.txt", "path": "."}) == "find_files"
    assert name("search_files", {"glob": "*.txt", "pattern": "tea"}) == "search_files"


def test_search_in_one_file() -> None:
    def go(root: Path) -> None:
        (root / "a.txt").write_text("tea\nmilk\n", encoding="utf-8")
        (root / "b.txt").write_text("milk\n", encoding="utf-8")
        text = tools.search_files_tool("milk", "a.txt", "", 500)
        assert "a.txt:2: milk" in text and "b.txt" not in text, text
        assert tools.search_files_tool("rum", "a.txt", "", 500) == "No matches for 'rum'"
    _in_workspace(go)


def test_listing_hidden_files_is_not_deleting() -> None:
    for cmd in ("Get-ChildItem -Recurse -Force", "gci -Force -Recurse -Filter *.py | Measure-Object",
                "Get-Content 3rd notes.txt", "git.exe status", "python.exe a.py"):
        assert safety.classify_command(cmd) in ("safe", "caution"), cmd
    for cmd in ("Remove-Item x -Recurse -Force", "Get-ChildItem -Recurse -Force | Remove-Item", "rd /s x",
                "gci -r -Force -Recurse | % { ri $_ }", "git.exe clean -fd", "Copy-Item a b -Recurse -Force"):
        assert safety.classify_command(cmd) == "destructive", cmd
    for cmd in ("calc.exe", r"C:\\tmp\\python.exe a.py", r".\\git.exe status"):
        assert safety.classify_command(cmd) == "sensitive", cmd


def test_a_script_policy_is_only_added_when_none_is_set() -> None:
    import winreg
    with mock.patch.object(winreg, "OpenKey", side_effect=OSError):
        assert tools._script_policy() == ["-ExecutionPolicy", "RemoteSigned"]
    with mock.patch.object(winreg, "OpenKey"), mock.patch.object(winreg, "QueryValueEx", return_value=("Unrestricted", 1)):
        assert tools._script_policy() == []


def test_a_refused_write_says_so_and_leaves_nothing() -> None:
    def go(root: Path) -> None:
        f = root / "a.txt"
        f.write_text("x\n", encoding="utf-8")
        f.chmod(stat.S_IREAD)
        for write in (lambda: tools.write_file_tool("a.txt", "y"), lambda: tools.edit_file_tool("a.txt", "x", "y"),
                      lambda: tools.append_file_tool("a.txt", "y")):
            try:
                write()
                raise AssertionError("written")
            except PermissionError as exc:
                assert "read-only" in str(exc) and ".tmp" not in str(exc), exc
        assert [p.name for p in root.iterdir()] == ["a.txt"] and f.read_text(encoding="utf-8") == "x\n"
        f.chmod(stat.S_IWRITE)
    _in_workspace(go)


def test_program_output_has_no_colour_codes() -> None:
    assert tools.plain("\x1b[31;1mno\x1b[0m \x1b]8;;http://a\x07link\x1b]8;;\x07 [31m") == "no link [31m"

    def go(root: Path) -> None:
        (root / "a.py").write_text("print('\\x1b[32mgreen\\x1b[0m')", encoding="utf-8")
        shell = tools.detect_shell("")
        for command in ("Get-Item a.py | Select-Object Name, Length", "Get-Item nope.txt", "python a.py"):
            out = tools.run_command_tool(command, shell, 2000)
            assert "\x1b" not in out and "Exit code" in out, out
        out = tools.run_code_tool("a.py", [], 10, shell, 2000)
        assert "green" in out and "\x1b" not in out, out
    _in_workspace(go)


def _turn(online: bool, first: str) -> tuple[str, int]:
    replies = [json.dumps({"action": "finish", "message": m}) for m in (first, "Second answer.")]
    calls = []

    def fake(*_a, **_k):
        calls.append(1)
        return replies[len(calls) - 1], 10
    real, real_online = sa.call_llm, network.is_online
    sa.call_llm, network.is_online = fake, lambda: online
    out = []
    try:
        _in_workspace(lambda _r: out.append(sa.run_autopilot(
            {**sa.DEFAULT_CONFIG, "backend": "mock", "memory_enabled": False}, [], "who won the match tonight", "powershell")))
    finally:
        sa.call_llm, network.is_online = real, real_online
    return str(out[0]), len(calls)


def test_no_internet_is_accepted_as_an_answer_when_offline() -> None:
    honest = "I cannot access the internet from here, so I can't look up the score."
    assert _turn(False, honest)[1] == 1
    assert _turn(True, honest)[1] == 2                                 # online there is something to try
    assert _turn(False, "I cannot access files on this computer.")[1] == 2   # not true, still pushed back


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


def main() -> int:
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception:
            failed += 1
            print(f"  FAIL  {fn.__name__}")
            traceback.print_exc()
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed" + ("" if failed else " ✓"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
