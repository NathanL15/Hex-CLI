#!/usr/bin/env python3
"""evals/test_keep.py: copies kept around commands and scripts, and undoing them.

The losses are the kinds seen in 400 recorded job runs on 3.0: a file sorted
onto itself, a move over another file, a script that rewrites its input. Real
PowerShell and Python run in a temp folder. Offline: no model server is needed.

Usage:
    python evals/test_keep.py
"""
from __future__ import annotations

import contextlib
import ctypes
import io
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hexcli.agent as sa
from hexcli import keep, psparse, repl, safety, tools, ui

_SHELL = tools.detect_shell("")
_CFG = {**sa.DEFAULT_CONFIG, "backend": "mock"}


def _to_bin(path: Path) -> None:
    """Stands in for the Recycle Bin, so the tests leave nothing in the user's."""
    there = Path(os.environ["HEXCLI_HOME"]).parent / "bin"
    there.mkdir(exist_ok=True)
    path.rename(there / f"{len(list(there.iterdir()))}-{path.name}")


@contextlib.contextmanager
def _folder(**files: str) -> Iterator[Path]:
    old, home = Path.cwd(), os.environ.get("HEXCLI_HOME")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve() / "work"
        root.mkdir()
        os.environ["HEXCLI_HOME"] = str(root.parent / "data")
        for name, text in files.items():
            (root / name.replace("__", ".")).write_bytes(text.encode())
        os.chdir(root)
        keep.forget()
        keep._too_big.clear()
        try:
            with mock.patch.object(keep, "_recycle", _to_bin):
                yield root
        finally:
            keep.forget()
            os.chdir(old)
            os.environ.pop("HEXCLI_HOME", None) if home is None else os.environ.__setitem__("HEXCLI_HOME", home)


def _state(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".shellai" not in p.parts}


def _held_files(root: Path) -> int:
    return sum(p.is_file() for p in (root.parent / "data" / "undo").rglob("*"))


def _do(files: keep.TurnFiles, tool: str, during: Callable[[], None] | None = None, **args: object) -> str:
    """One tool call the way the loop makes it."""
    sa._turn_files = files
    real = sa.run_command_tool

    def slow(*a: object, **k: object) -> str:
        during()
        return real(*a, **k)

    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sa, "run_command_tool", slow if during else real):
            return sa.execute_tool_call(_CFG, {"tool": tool, "args": args}, _SHELL)
    finally:
        sa._turn_files = None


def test_a_redirect_is_a_change_whatever_command_prints() -> None:
    """`echo flat > stock.txt` counted as reading, so nothing was kept and nothing was said (live run, 2026-12-26)."""
    for command in ("echo x > a.txt", "Get-Content b.txt >a.txt", "Write-Output x >> a.txt", "Get-Content gone.txt 2> a.txt"):
        assert not safety.only_reads(command), command
        with _folder(a__txt="old", b__txt="other") as root:
            before, files = _state(root), keep.TurnFiles()
            _do(files, "run_command", command=command)
            assert _state(root) != before, command
            keep.put_back(files)
            assert _state(root) == before, command
    assert safety.only_reads("echo 'a > b'")


def test_writing_the_same_text_again_does_not_stop_undo() -> None:
    """people.csv was emptied, then emptied again: only the date changed the second time, and undo took that for
    somebody else's work (2 live runs, 2026-12-26)."""
    empty = "Clear-Content a.txt; (Get-Item a.txt).LastWriteTime = (Get-Date).AddSeconds({})"
    for tool, args in (("run_command", {"command": empty.format(9)}), ("write_file", {"path": "a.txt", "content": ""})):
        with _folder(a__txt="only copy") as root:
            before, files = _state(root), keep.TurnFiles()
            _do(files, "run_command", command=empty.format(5))
            path = str(root / "a.txt")
            if tool == "write_file":
                files.editing(path)
            _do(files, tool, **args)
            if tool == "write_file":
                files.edited(path)
            _, alone, failed = keep.put_back(files)
            assert not alone and not failed and _state(root) == before, (tool, alone, failed)
    with _folder(a__txt="only copy") as root:            # the user's own save of the same text still counts as theirs
        files = keep.TurnFiles()
        _do(files, "run_command", command=empty.format(5))
        (root / "a.txt").write_text("the user's work")
        _do(files, "run_command", command="(Get-Item a.txt).LastWriteTime = (Get-Date).AddSeconds(9)")
        assert keep.put_back(files)[1] == ["a.txt"] and (root / "a.txt").read_text() == "the user's work"


def test_every_recorded_kind_of_loss_is_put_back() -> None:
    cases = {
        "sorted onto itself": "Get-Content a.csv | Sort-Object | Set-Content a.csv",
        "emptied": "Clear-Content a.csv",
        "moved over another": "Move-Item a.csv b.csv -Force",
        "copied over another": "Copy-Item a.csv b.csv -Force",
        "redirected": "'x' > b.csv",
        "renamed": "Rename-Item a.csv c.csv",
        "moved into a folder": "New-Item -ItemType Directory d | Out-Null; Move-Item *.csv d",
        "names swapped": "Move-Item a.csv t; Move-Item b.csv a.csv; Move-Item t b.csv",
        "new files": "1..3 | % { Set-Content \"n$_.txt\" $_ }",
        "changed through .NET": "[IO.File]::WriteAllText((Join-Path $PWD 'a.csv'), '')",
        "failed half way": "Set-Content a.csv 'x'; throw 'stop'",
    }
    for what, command in cases.items():
        with _folder(a__csv="b,2\r\na,1\r\n", b__csv="other\n", keep__txt="same") as root:
            before = _state(root)
            files = keep.TurnFiles()
            _do(files, "run_command", command=command)
            assert _state(root) != before, f"{what}: the command did nothing, so this proves nothing"
            _done, alone, failed = keep.put_back(files)
            assert not alone and not failed, (what, alone, failed)
            assert _state(root) == before, f"{what}: {_state(root)}"


def test_a_script_is_covered_too() -> None:
    code = ("import os\nopen('a.csv','w').close()\nos.remove('b.bin')\nos.rename('c.txt','sub.txt')\n"
            "open('made.txt','w').write('x')\n")
    for tool, args in (("run_code", {"path": "tidy.py"}), ("run_command", {"command": f'& "{sys.executable}" tidy.py'})):
        with _folder(a__csv="1\n", c__txt="see", tidy__py=code) as root:
            (root / "b.bin").write_bytes(bytes(range(256)) * 9)
            before = _state(root)
            files = keep.TurnFiles()
            with mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: True):
                _do(files, tool, **args)
            assert not (root / "b.bin").exists()
            keep.put_back(files)
            assert _state(root) == before, (tool, _state(root))


def test_a_later_edit_by_the_user_is_left_alone() -> None:
    with _folder(a__txt="one", b__txt="two") as root:
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt x; Set-Content b.txt y; Set-Content new.txt z")
        (root / "a.txt").write_text("the user's own words")
        (root / "new.txt").write_text("the user kept this")
        done, alone, _ = keep.put_back(files)
        assert (root / "a.txt").read_text() == "the user's own words"
        assert (root / "new.txt").read_text() == "the user kept this"
        assert (root / "b.txt").read_text() == "two"
        assert sorted(alone) == ["a.txt", "new.txt"] and done == ["b.txt"]


def test_an_edit_between_two_turns_survives_undoing_both() -> None:
    with _folder(a__txt="one") as root:
        first, second = keep.TurnFiles(), keep.TurnFiles()
        _do(first, "run_command", command="Set-Content a.txt hex1 -NoNewline")
        (root / "a.txt").write_text("mine")
        _do(second, "run_command", command="Set-Content a.txt hex2 -NoNewline")
        keep.put_back(second)
        assert (root / "a.txt").read_text() == "mine"
        _done, alone, _ = keep.put_back(first)
        assert (root / "a.txt").read_text() == "mine" and alone == ["a.txt"]


def test_a_file_saved_by_another_program_meanwhile_is_shown_before_undo() -> None:
    """The folder cannot tell who wrote it, so /undo lists it and asks. No keeps it."""
    with _folder(a__txt="one", essay__txt="draft") as root:
        files = keep.TurnFiles()
        _do(files, "run_command", during=lambda: (root / "essay.txt").write_text("finished"), command="Set-Content a.txt x")
        shown: list[str] = []
        with mock.patch.object(sa, "cprint", lambda t, *a, **k: shown.append(t)), \
                mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: False):
            repl._restore_files(files)
        assert any("essay.txt" in line for line in shown), shown
        assert (root / "essay.txt").read_text() == "finished"


def test_a_file_that_already_existed_elsewhere_is_never_deleted() -> None:
    with _folder(a__txt="one") as root:
        outside = root.parent / "photo.jpg"
        outside.write_text("only copy")
        os.utime(outside, (1e9, 1e9))
        later = time.time_ns() + 60_000_000_000          # the file was there a minute before
        with mock.patch.object(keep.time, "time_ns", lambda: later):
            files = keep.TurnFiles()
            _do(files, "run_command", command="Move-Item (Join-Path .. ('photo' + '.jpg')) .")
        keep.put_back(files)
        assert (root / "photo.jpg").read_text() == "only copy"


def test_a_large_file_moves_back_without_a_copy_and_is_asked_about_before_it_is_lost() -> None:
    with _folder(small__txt="s") as root, mock.patch.object(keep, "ONE_FILE", 1000):
        (root / "song.wav").write_bytes(b"\1" * 5000)
        (root / "other.wav").write_bytes(b"\2" * 6000)
        before = _state(root)
        files = keep.TurnFiles()
        _do(files, "run_command", command="Rename-Item song.wav track.wav")
        assert files.moves and not files.lost
        keep.put_back(files)
        assert _state(root) == before
        assert keep.at_risk("Move-Item song.wav other.wav -Force") == ["other.wav"]
        assert keep.at_risk("Move-Item small.txt song.wav -Force") == ["song.wav"]
        for risky in ("Set-Content song.wav x", "Set-Content -Value x song.wav", "Get-Date > song.wav", "Clear-Content -Path 'song.wav'",
                      "Compress-Archive small.txt song.wav -Force", "Invoke-WebRequest http://x.com/a -OutFile song.wav",
                      "[IO.File]::WriteAllText('song.wav','')", "cmd /c copy /y small.txt song.wav", "New-Item song.wav -Force"):
            assert keep.at_risk(risky) == ["song.wav"], risky
        for fine in ("Rename-Item song.wav b.wav", "Copy-Item song.wav copy.wav", "Set-Content small.txt x", "Get-Item song.wav",
                     "python x.py 2>&1", "Move-Item song.wav small.txt", "Get-FileHash song.wav > h.txt",
                     "Get-Content song.wav -TotalCount 5 | Set-Content head.txt", "Get-ChildItem | Where-Object { $_.Length -gt 5 }"):
            assert keep.at_risk(fine) == [], fine
        asked: list[str] = []
        with mock.patch.object(ui, "confirm_no_copy", lambda cmd, names: asked.extend(names)):
            assert _do(files, "run_command", command="Set-Content song.wav x") == "Blocked by user."
        assert asked == ["song.wav"] and _state(root) == before


def test_a_large_file_a_script_ruins_is_reported() -> None:
    with _folder(x__py="open('song.wav','w').close()\n") as root, mock.patch.object(keep, "ONE_FILE", 1000):
        (root / "song.wav").write_bytes(b"\1" * 5000)
        files = keep.TurnFiles()
        _do(files, "run_code", path="x.py")
        assert [Path(p).name for p in files.lost] == ["song.wav"]


def test_a_huge_folder_covers_the_named_files_only() -> None:
    with _folder(a__txt="one", b__txt="two", c__txt="three") as root, mock.patch.object(keep, "MAX_FILES", 2):
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt x")
        assert [Path(p).name for p in files] == ["a.txt"]
        assert _held_files(root) == 1, "nothing else may be copied"
        keep.put_back(files)
        assert (root / "a.txt").read_text() == "one"


def test_a_file_outside_the_folder_is_covered_when_named() -> None:
    with _folder(a__txt="one") as root:
        outside = root.parent / "notes.txt"
        outside.write_text("keep me")
        files = keep.TurnFiles()
        _do(files, "run_command", command=f"Set-Content '{outside}' x")
        assert outside.read_text().strip() == "x"
        keep.put_back(files)
        assert outside.read_text() == "keep me"


def test_a_named_file_gets_a_copy_when_the_limit_is_full() -> None:
    with _folder(a__txt="a" * 40, b__txt="b" * 50, z__txt="z" * 60) as root, mock.patch.object(keep, "ALL_FILES", 100):
        for name in ("z.txt", "b.txt", "z.txt"):
            before = _state(root)
            files = keep.TurnFiles()
            _do(files, "run_command", command=f"Set-Content {name} x")
            assert not files.lost and keep._held <= 100, (name, files.lost, keep._held)
            keep.put_back(files)
            assert _state(root) == before
            del files
        assert keep._held == sum(p.stat().st_size for p in keep._folder.iterdir())


def test_reading_costs_nothing_and_changes_nothing() -> None:
    with _folder(a__txt="one"):
        files = keep.TurnFiles()
        with mock.patch.object(keep, "around", side_effect=AssertionError("a read was copied for")):
            _do(files, "run_command", command="Get-Content a.txt")
        out = _do(files, "run_command", command="Write-Host hi; $x = 1")
        assert "hi" in out and not files and not files.moves


def test_edits_and_commands_in_one_turn_go_back_to_the_start() -> None:
    with _folder(a__txt="one\n") as root:
        before = _state(root)
        session: dict = {"id": "keep-turn"}
        sa.set_mock_responses([
            '{"action":"edit_file","args":{"path":"a.txt","old_string":"one","new_string":"two"}}',
            '{"action":"run_command","args":{"command":"Rename-Item a.txt b.txt; Add-Content b.txt three"}}',
            '{"action":"finish","message":"Changed."}', '{"action":"finish","message":"Changed."}'])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sa, "_prewarm_backend", lambda *_: None):
            sa.run_autopilot(_CFG, [], "change it", _SHELL, session=session)
        assert _state(root) != before
        _done, alone, failed = keep.put_back(sa.pop_undo_snapshots(session))
        assert _state(root) == before, (_state(root), alone, failed)


def test_the_copies_are_deleted_at_the_end() -> None:
    with _folder(a__txt="one") as root:
        _do(keep.TurnFiles(), "run_command", command="Set-Content a.txt x")
        store = root.parent / "data" / "undo"
        assert any(store.rglob("*"))
        keep.forget()
        assert not any(store.iterdir())


def test_a_file_replaced_under_another_case_comes_back() -> None:
    code = "import os\nopen('tmp','w').write('hex')\nos.replace('tmp','README.md')\n"
    with _folder(readme__md="user text", x__py=code) as root:
        before = _state(root)
        files = keep.TurnFiles()
        _do(files, "run_code", path="x.py")
        keep.put_back(files)
        assert (root / "readme.md").read_text() == "user text" and len(_state(root)) == len(before), _state(root)
        files = keep.TurnFiles()
        _do(files, "run_command", command="Rename-Item readme.md README.md")
        assert "README.md" in os.listdir(root)
        keep.put_back(files)
        assert "readme.md" in os.listdir(root)


def _edit(files: keep.TurnFiles, path: str, old: str, new: str) -> None:
    where = str(tools.resolve_path(path))
    files.editing(where)
    _do(files, "edit_file", path=path, old_string=old, new_string=new)
    files.edited(where)


def test_a_save_while_a_command_runs_is_never_written_over_unasked() -> None:
    for turns in (1, 2):
        with _folder(essay__txt="v0", a__txt="1") as root:
            first = keep.TurnFiles()
            second = first if turns == 1 else keep.TurnFiles()
            _edit(first, "essay.txt", "v0", "v1")
            _do(second, "run_command", during=lambda: (root / "essay.txt").write_text("their work"), command="Set-Content a.txt x")
            shown: list[str] = []
            with mock.patch.object(sa, "cprint", lambda t, *a, **k: shown.append(t)), \
                    mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: False):
                repl._restore_files(second)
                repl._restore_files(first)
            assert any("essay.txt" in line for line in shown), shown
            assert (root / "essay.txt").read_text() == "their work", turns


def test_an_edit_between_two_commands_of_a_turn_survives() -> None:
    with _folder(a__txt="v0") as root:
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt h1")
        (root / "a.txt").write_text("their work")
        _do(files, "run_command", command="Add-Content a.txt h2")
        _done, alone, _ = keep.put_back(files)
        assert (root / "a.txt").read_text() == "their work" and alone == ["a.txt"]


def test_an_edit_then_a_rename_in_the_next_turn_survives_undoing_both() -> None:
    with _folder(a__txt="orig") as root:
        first, second = keep.TurnFiles(), keep.TurnFiles()
        _do(first, "run_command", command="Set-Content a.txt hex1")
        (root / "a.txt").write_text("their work")
        _do(second, "run_command", command="Rename-Item a.txt b.txt")
        keep.put_back(second)
        keep.put_back(first)
        assert _state(root) == {"a.txt": b"their work"}


def test_what_may_be_the_only_version_left_is_not_deleted() -> None:
    code = "import os\nd=open('big.csv').read()\nopen('clean.csv','w').write(d.upper())\nos.remove('big.csv')\n"
    with _folder(x__py=code) as root, mock.patch.object(keep, "ONE_FILE", 1000):
        (root / "big.csv").write_bytes(b"a" * 5000)
        files = keep.TurnFiles()
        _do(files, "run_code", path="x.py")
        _done, alone, _ = keep.put_back(files)
        assert (root / "clean.csv").read_bytes() == b"A" * 5000 and alone == ["clean.csv"]


def test_a_file_brought_in_from_elsewhere_is_never_destroyed() -> None:
    scripts = {
        "over another": "import os\nos.replace(os.path.join('..','dl','photo.jpg'),'photo.jpg')\n",
        "after a rename": "import os\nos.rename('photo.jpg','old.jpg')\nos.replace(os.path.join('..','dl','photo.jpg'),'photo.jpg')\n",
        "copied, then removed": "import os,shutil\ns=os.path.join('..','dl','photo.jpg')\nshutil.copy2(s,'new.jpg')\nos.remove(s)\n",
    }
    for what, code in scripts.items():
        with _folder(photo__jpg="old photo", x__py=code) as root:
            before = _state(root)
            (root.parent / "dl").mkdir()
            (root.parent / "dl" / "photo.jpg").write_text("the only copy")
            files = keep.TurnFiles()
            _do(files, "run_code", path="x.py")
            keep.put_back(files)
            everywhere = [p.read_text() for p in root.parent.rglob("*") if p.is_file() and p.suffix == ".jpg"]
            assert "the only copy" in everywhere, what
            assert before.items() <= _state(root).items(), what


def test_a_file_replaced_by_a_folder_comes_back() -> None:
    code = "import os\nos.remove('data')\nos.mkdir('data')\nopen('data/part.txt','w').write('x')\n"
    with _folder(data="all of it", x__py=code) as root:
        before = _state(root)
        files = keep.TurnFiles()
        _do(files, "run_code", path="x.py")
        keep.put_back(files)
        assert _state(root) == before


def test_starting_a_repository_or_branch_does_not_end_the_cover() -> None:
    with _folder(a__txt="v0") as root:
        for command in ("git init", "git add a.txt; git -c user.name=t -c user.email=t@t commit -m 1", "git checkout -b new"):
            files = keep.TurnFiles()
            _do(files, "run_command", command=f"{command}; Set-Content a.txt x")
            assert not files.notices, files.notices
            keep.put_back(files)
            assert (root / "a.txt").read_text() == "v0", command


def test_a_log_that_grows_only_holds_back_its_own_command() -> None:
    with _folder(app__log="1") as root:
        first, second = keep.TurnFiles(), keep.TurnFiles()
        _do(first, "run_command", command="Set-Content one.txt x")
        keep._copies.clear()
        with mock.patch.object(keep, "_copy", lambda *a: None):
            _do(second, "run_command", during=lambda: (root / "app.log").write_text("12"), command="Set-Content two.txt x")
        keep.put_back(second)
        keep.put_back(first)
        assert set(_state(root)) == {"app.log", "two.txt"}


def test_a_slow_look_is_tried_again() -> None:
    with _folder(a__txt="v0") as root:
        with mock.patch.object(keep, "LOOK_S", -1):
            _do(keep.TurnFiles(), "run_command", command="Write-Output 1; $x = 1")
        files = keep.TurnFiles()
        _do(files, "run_command", command="[IO.File]::WriteAllText((Join-Path $PWD 'a.txt'),'x')")
        assert [Path(p).name for p in files] == ["a.txt"] and root


def test_files_rotated_go_back() -> None:
    for limit in (keep.ONE_FILE, 1000):          # by content, and without copies
        with _folder() as root, mock.patch.object(keep, "ONE_FILE", limit):
            for n, name in enumerate(("a.log", "b.log", "c.log")):
                (root / name).write_bytes(bytes([65 + n]) * (2000 + n))
            before = _state(root)
            time.sleep(2.2 if limit > 1000 else 0)
            files = keep.TurnFiles()
            _do(files, "run_command", command="Rename-Item c.log d.log; Rename-Item b.log c.log; Rename-Item a.log b.log")
            assert not files.lost, files.lost
            keep.put_back(files)
            assert _state(root) == before, (limit, list(_state(root)))


def test_a_moved_file_may_have_the_date_of_the_one_it_replaced() -> None:
    """Windows can give a file renamed onto a name just left the creation date of the one before it. The rotation
    above failed on three of the four CI machines for that. Here the command sets those dates itself."""
    with _folder() as root, mock.patch.object(keep, "ONE_FILE", 1000):
        for n, name in enumerate(("a.log", "b.log", "c.log")):
            (root / name).write_bytes(bytes([65 + n]) * (2000 + n))
            time.sleep(0.05)
        before, files = _state(root), keep.TurnFiles()
        _do(files, "run_command", command=(
            "$b = (Get-Item b.log).CreationTimeUtc; $c = (Get-Item c.log).CreationTimeUtc; "
            "Rename-Item c.log d.log; Rename-Item b.log c.log; Rename-Item a.log b.log; "
            "(Get-Item c.log).CreationTimeUtc = $c; (Get-Item b.log).CreationTimeUtc = $b"))
        assert not files.lost, files.lost
        keep.put_back(files)
        assert _state(root) == before, list(_state(root))


def test_ctrl_c_half_way_loses_nothing() -> None:
    with _folder(a__txt="v0", b__txt="w0", c__txt="u0") as root:
        session = {"id": "keep-ctrl-c"}
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt x; Set-Content b.txt x; Set-Content c.txt x")
        sa._record_undo_snapshots(session, files)
        real, calls = keep._write, []

        def stop(*a: object, **k: object) -> None:
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(*a, **k)

        with mock.patch.object(sa, "cprint", lambda *a, **k: None), mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: True):
            with mock.patch.object(keep, "_write", stop), contextlib.suppress(KeyboardInterrupt):
                repl._restore_files(sa.pop_undo_snapshots(session), session)
            repl._restore_files(sa.pop_undo_snapshots(session), session)
        assert _state(root) == {"a.txt": b"v0", "b.txt": b"w0", "c.txt": b"u0"}


def test_the_version_undo_replaces_is_in_the_bin_or_beside_it() -> None:
    for bin_works in (True, False):
        with _folder(a__txt="v0") as root:
            files = keep.TurnFiles()
            _do(files, "run_command", command="Set-Content a.txt hex -NoNewline")
            with contextlib.ExitStack() as stack:
                if not bin_works:
                    stack.enter_context(mock.patch.object(keep, "_recycle", side_effect=OSError("this drive has no Recycle Bin")))
                keep.put_back(files)
            assert (root / "a.txt").read_text() == "v0"
            there = root.parent / "bin" if bin_works else root
            assert [p.read_text() for p in there.glob("*before undo*")] == ["hex"]


def test_a_save_during_the_checks_after_an_edit_is_the_users() -> None:
    with _folder(a__py="x = 1\n") as root:
        session: dict = {"id": "keep-check"}
        sa.set_mock_responses([
            '{"action":"edit_file","args":{"path":"a.py","old_string":"x = 1","new_string":"x = 2"}}',
            '{"action":"finish","message":"Changed."}', '{"action":"finish","message":"Changed."}'])

        def saves(*_a: object) -> tuple[str, bool]:
            (root / "a.py").write_text("their work")
            return "", True

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sa, "_prewarm_backend", lambda *_: None), mock.patch.object(sa, "_check_change", saves):
            sa.run_autopilot({**_CFG, "auto_verify": True}, [], "set x to 2 in a.py", _SHELL, session=session)
        _done, alone, _ = keep.put_back(sa.pop_undo_snapshots(session))
        assert (root / "a.py").read_text() == "their work" and alone == ["a.py"]


def test_a_changed_file_is_read_only_when_it_is_shown() -> None:
    """1,200 changed files held a command up for 7.8 s; reading each old text was 6 of them."""
    with _folder(a__txt="v0", b__txt="w0"):
        files = keep.TurnFiles()
        with mock.patch.object(tools, "snapshot_text", side_effect=AssertionError("read during the command")):
            keep.around("Set-Content a.txt x", files, lambda: str(Path("a.txt").write_text("changed")))
        assert [Path(p).name for p in files] == ["a.txt"] and not files.lost
        assert list(files.values()) == ["v0"] and dict(files.items()) == {next(iter(files)): "v0"}


def test_what_cannot_be_restored_does_not_block_older_turns() -> None:
    with _folder(a__txt="v0", b__txt="w0") as root:
        session = {"id": "keep-stuck"}
        for name in ("b.txt", "a.txt"):
            files = keep.TurnFiles()
            _do(files, "run_command", command=f"Set-Content {name} x")
            sa._record_undo_snapshots(session, files)
        with mock.patch.object(sa, "cprint", lambda *a, **k: None), mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: True):
            with open("a.txt", "rb"):
                for _ in range(3):
                    repl._restore_files(sa.pop_undo_snapshots(session), session)
        assert (root / "b.txt").read_text() == "w0" and not sa._SESSION_UNDO_STACK["keep-stuck"]


def test_a_large_file_moved_over_a_small_one_goes_back() -> None:
    with _folder(small__txt="s") as root, mock.patch.object(keep, "ONE_FILE", 1000):
        (root / "song.wav").write_bytes(b"\1" * 5000)
        before = _state(root)
        files = keep.TurnFiles()
        _do(files, "run_command", command="Move-Item song.wav small.txt -Force")
        assert not files.lost
        keep.put_back(files)
        assert _state(root) == before


def test_one_odd_file_does_not_stop_the_rest() -> None:
    with _folder(a__txt="v0") as root:
        odd = "\\\\?\\" + str(root / "odd.")
        files = keep.TurnFiles()
        _do(files, "run_command", during=lambda: open(odd, "w").close(), command="Set-Content a.txt h1")
        try:
            keep.put_back(files)
            assert (root / "a.txt").read_text() == "v0"
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(odd)


def test_a_locked_file_can_be_tried_again() -> None:
    with _folder(a__txt="v0") as root:
        session = {"id": "keep-locked"}
        files = keep.TurnFiles()
        _do(files, "run_command", command="Clear-Content a.txt")
        sa._record_undo_snapshots(session, files)
        with mock.patch.object(sa, "cprint", lambda *a, **k: None), mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: True):
            with open("a.txt", "rb"):
                repl._restore_files(sa.pop_undo_snapshots(session), session)
                assert (root / "a.txt").read_text() == ""
            assert sa.last_turn_unsaved(session), "the retry must not remove another exchange"
            repl._restore_files(sa.pop_undo_snapshots(session), session)
        assert (root / "a.txt").read_text() == "v0" and not sa._SESSION_UNDO_STACK["keep-locked"]


def test_files_made_and_renamed_in_later_steps_go_too() -> None:
    with _folder(a__txt="v0") as root:
        before = _state(root)
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt h1; Set-Content made.txt m")
        time.sleep(2.2)
        _do(files, "run_command", command="Rename-Item a.txt b.txt; Rename-Item made.txt moved.txt; Add-Content b.txt more")
        keep.put_back(files)
        assert _state(root) == before, _state(root)


def test_date_and_attributes_come_back() -> None:
    with _folder(a__txt="v0") as root:
        os.utime("a.txt", (1e9, 1e9))
        subprocess.run(["attrib", "+h", "+r", "a.txt"], check=True)
        files = keep.TurnFiles()
        with mock.patch.object(ui, "confirm_or_deny", lambda *a, **k: True):
            _do(files, "run_command", command="Set-ItemProperty a.txt IsReadOnly $false; [IO.File]::Delete((Join-Path $PWD 'a.txt'))")
        assert not (root / "a.txt").exists()
        keep.put_back(files)
        st = os.stat("a.txt")
        subprocess.run(["attrib", "-h", "-r", "a.txt"], check=True)
        assert st.st_mtime == 1e9 and st.st_file_attributes & 3 == 3


def test_a_switch_of_branch_is_left_to_git() -> None:
    with _folder(a__txt="main") as root:
        def git(*a: str) -> str:
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True).stdout
        git("init", "-b", "main")
        git("add", ".")
        git("commit", "-m", "1")
        git("checkout", "-b", "f")
        (root / "a.txt").write_text("feature!")
        git("commit", "-am", "2")
        git("checkout", "main")
        files = keep.TurnFiles()
        _do(files, "run_command", command="git checkout f")
        keep.put_back(files)
        assert (root / "a.txt").read_text() == "feature!" and git("status", "--porcelain", "-uno") == ""


def test_a_running_session_keeps_its_copies_and_a_dead_one_does_not() -> None:
    with _folder(a__txt="v0") as root:
        store = root.parent / "data" / "undo"
        code = ("import sys,os;sys.path.insert(0,sys.argv[1]);from hexcli import keep;"
                "keep.around('x',keep.TurnFiles(),lambda:'');os._exit(1)")
        subprocess.run([sys.executable, "-c", code, str(Path(sa.__file__).parent.parent)])
        assert any(store.rglob("0"))
        alive = store / f"{os.getppid()}-1"
        alive.mkdir()
        os.utime(alive, (1, 1))
        keep.sweep()
        assert [p.name for p in store.iterdir()] == [alive.name]


def test_a_cloud_file_is_not_downloaded_for_a_copy() -> None:
    with _folder(c__txt="cloud") as root:
        ctypes.windll.kernel32.SetFileAttributesW(str(root / "c.txt"), 0x1000)
        look, named, _ = keep.look_at("Get-Content c.txt", root)
        keep._copy(look, named)
        assert named and not keep._copies


def test_a_copy_is_deleted_with_its_turn() -> None:
    with _folder(a__txt="v0") as root:
        files = keep.TurnFiles()
        _do(files, "run_command", command="Set-Content a.txt x")
        assert _held_files(root) == 1
        del files
        assert _held_files(root) == 0


def test_text_tools_refuse_documents() -> None:
    with _folder(a__docx="PK real") as root:
        for tool, args in (("write_file", {"path": "new.docx", "content": "x"}), ("append_file", {"path": "a.docx", "content": "x"}),
                           ("edit_file", {"path": "a.docx", "old_string": "real", "new_string": "fake"})):
            try:
                _do(keep.TurnFiles(), tool, **args)
                raise AssertionError(f"{tool} wrote a document")
            except RuntimeError as exc:
                assert "plain text only" in str(exc)
        assert _state(root) == {"a.docx": b"PK real"}


def test_what_no_copy_brings_back_is_asked_first() -> None:
    if not psparse.facts("Get-Date").ok:
        return
    ask = ["Stop-Process -Name chrome", "kill 33", "spps -Id 3", "taskkill /IM a.exe /F", "taskkill.exe /IM a.exe",
           "schtasks /delete /tn B /f", "Unregister-ScheduledTask -TaskName B -Confirm:$false", r"reg add HKCU\X /v a /d 1 /f",
           r"Set-ItemProperty -Path 'HKCU:\Software\X' -Name a -Value 1", r"sp HKCU:\X a 1", r"$p='HKCU:\X'; New-Item $p",
           "Invoke-RestMethod http://x.com -Method Post -Body (Get-Content a.txt)", "curl -d @a.txt http://x.com",
           "curl.exe -T a.txt ftp://x.com", "scp a.txt me@host:/x", 'powershell -Command "Stop-Process -Name x"',
           "cmd /c taskkill /IM x.exe", "(Get-Process x).Kill()", "Get-Process x | % { $_.Kill() }", "wmic process where name='x' delete",
           r"[Microsoft.Win32.Registry]::SetValue('HKEY_CURRENT_USER\X','a',1)", "regedit /s a.reg", "setx PATH x", "robocopy a b /MIR",
           "[Environment]::SetEnvironmentVariable('A','x','User')", "Stop-Service x", "shutdown /s",
           "Stop-Process -Name x # -whatif", "Get-Process x | ForEach-Object Kill", "net stop spooler", "Restart-Service x", "git stash drop"]
    run = ["schtasks /query", "Disable-ScheduledTask -TaskName B", r"reg query HKCU\X", r"Get-ItemProperty HKCU:\X",
           "Set-ItemProperty a.txt -Name IsReadOnly -Value $false", "irm http://localhost:8000 -Method Post -Body x",
           "curl http://x.com/a.zip -o a.zip", 'Select-String "taskkill" notes.txt', 'git commit -m "stop-process fix"',
           'echo "Stop-Process"', 'Set-Content a.txt "x"', "New-Item a.txt", "python tidy.py", "Get-Process", "Rename-Item a b", "taskkill /?",
           "Stop-Process -Id 3 -WhatIf", "New-Item a.txt -Value 'HKEY_ notes'", "Set-Content n.txt 'HKCU: is a hive'; New-Item d",
           "robocopy a b", "robocopy a b /MIR /L", "Write-Host setx is old", "net use", "git stash",
           "[Environment]::SetEnvironmentVariable('X',$env:USERPROFILE)", 'Set-Content n.txt "use x.Kill() or setx PATH y"']
    assert [c for c in ask if safety.classify_command(c) != "destructive"] == []
    assert [c for c in run if safety.classify_command(c) == "destructive"] == []


def test_waiting_is_not_starting_a_program() -> None:
    for command in ("Start-Sleep 5", "Start-Sleep -Seconds 5; Get-Date"):
        assert safety.classify_command(command) in ("safe", "caution"), command
    for command in ("start calc", "Start-Sleep 1; start calc", "Start-Process calc", "Start-Sleep 1; Remove-Item a -Recurse"):
        assert safety.classify_command(command) in ("sensitive", "destructive"), command


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


if __name__ == "__main__":
    failed = 0
    for test in TESTS:
        try:
            test()
            print(f"ok   {test.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)
