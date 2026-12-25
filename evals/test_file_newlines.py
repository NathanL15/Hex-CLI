#!/usr/bin/env python3
"""evals/test_file_newlines.py: a file keeps its line endings.

Windows text mode turns every "\n" into "\r\n" on write, so until 2.24.1 a
one-line edit rewrote every line of an LF file and git showed the whole file
as changed.

Usage: python evals/test_file_newlines.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexcli.agent as sa  # noqa: E402
from hexcli import tools  # noqa: E402


def _in_workspace(fn) -> None:
    before = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            fn(Path(tmp).resolve())
        finally:
            os.chdir(before)


def test_edit_keeps_lf() -> None:
    def go(d: Path) -> None:
        f = d / "a.py"
        f.write_bytes(b"x = 1\ny = 2\n")
        tools.edit_file_tool("a.py", "x = 1", "x = 3")
        assert f.read_bytes() == b"x = 3\ny = 2\n", f.read_bytes()
    _in_workspace(go)


def test_edit_keeps_crlf() -> None:
    def go(d: Path) -> None:
        f = d / "a.py"
        f.write_bytes(b"x = 1\r\ny = 2\r\n")
        tools.edit_file_tool("a.py", "x = 1", "x = 3\nz = 4")
        assert f.read_bytes() == b"x = 3\r\nz = 4\r\ny = 2\r\n", f.read_bytes()
    _in_workspace(go)


def test_overwrite_and_append_keep_the_style() -> None:
    def go(d: Path) -> None:
        for name, nl in (("lf.txt", b"\n"), ("crlf.txt", b"\r\n")):
            f = d / name
            f.write_bytes(b"one" + nl + b"two" + nl)
            tools.append_file_tool(name, "three\n")
            assert f.read_bytes() == nl.join([b"one", b"two", b"three", b""]), f.read_bytes()
            tools.write_file_tool(name, "new\nbody\n")
            assert f.read_bytes() == nl.join([b"new", b"body", b""]), f.read_bytes()
    _in_workspace(go)


def test_new_files() -> None:
    def go(d: Path) -> None:
        tools.write_file_tool("n.py", "a\nb\n")
        assert (d / "n.py").read_bytes() == b"a\nb\n"
        tools.write_file_tool("explicit.txt", "a\r\nb\r\n")
        assert (d / "explicit.txt").read_bytes() == b"a\r\nb\r\n"
        # cmd.exe can miss a label in an LF batch file.
        tools.write_file_tool("n.cmd", "@echo off\n:top\n")
        assert (d / "n.cmd").read_bytes() == b"@echo off\r\n:top\r\n"
    _in_workspace(go)


def test_undo_restores_the_exact_bytes() -> None:
    def go(d: Path) -> None:
        for raw in (b"a\nb\n", b"a\r\nb\r\n", b"a\r\nb\nc\n"):
            f = d / "u.txt"
            f.write_bytes(raw)
            snap = tools.snapshot_text(f)
            tools.write_file_tool("u.txt", "changed\n")
            tools.restore_text(f, snap)
            assert f.read_bytes() == raw, f.read_bytes()
    _in_workspace(go)


def test_the_loop_takes_exact_snapshots() -> None:
    """The snapshot run_autopilot records is what /undo writes back."""
    import json
    replies = iter([
        json.dumps({"type": "tool", "tool": "write_file", "args": {"path": "u.txt", "content": "new\n"}}),
        json.dumps({"type": "final", "message": "Done."}),
        json.dumps({"type": "final", "message": "Done."}),
    ])

    def go(d: Path) -> None:
        f = d / "u.txt"
        f.write_bytes(b"a\r\nb\nc\n")
        session = sa.create_session()
        original = sa.call_llm
        sa.call_llm = lambda *a, **k: (next(replies), 0)
        try:
            sa.run_autopilot({**sa.DEFAULT_CONFIG, "memory_enabled": False, "require_verification": False},
                             [], "overwrite u.txt with new", sa.detect_shell(""), session=session)
        finally:
            sa.call_llm = original
        snaps = sa.pop_undo_snapshots(session)
        assert list(snaps.values()) == ["a\r\nb\nc\n"], snaps
    _in_workspace(go)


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
