"""Copies of the files a command or script may change, so /undo can put them back.

The edit tools name the one file they touch. A command does not: `python
tidy.py` or `Get-Content a.csv | Set-Content a.csv` can empty any file, and
reading the command's text cannot tell. So the folder is looked at before and
after. Files not copied yet are copied first, the ones the command names and
then the smallest, within a limit on size and time. What does not fit is not
covered, and `at_risk` says so before a command that would overwrite it.

The copies stay in the data folder and are deleted when Hex closes.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import itertools
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from . import paths, psparse, tools

SKIP_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".shellai",
                       ".mypy_cache", ".ruff_cache", ".pytest_cache"})
MAX_FILES = 5000                 # files looked at
ONE_FILE = 20 << 20
ALL_FILES = 200 << 20            # copies held at once
LOOK_S, COPY_S = 1.0, 1.5        # before a command
_NOT_HERE = 0x400000 | 0x1000    # a cloud file that is not on this disk: reading it would download it

Stamp = tuple[int, int]          # size, modified time
Look = dict[str, Stamp]


class TurnFiles(dict):
    """What one turn changed: path -> the text before, None for a new file.
    `moves` are files a command moved, `by_command` those no edit tool named."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        given = args[0] if args and isinstance(args[0], TurnFiles) else None
        self.moves: list[tuple[str, str]] = given.moves if given else []
        self.by_command: set[str] = given.by_command if given else set()
        self.theirs: set[str] = given.theirs if given else set()   # changed by someone else before this turn did
        self.lost: list[str] = given.lost if given else []         # changed, and no copy was kept

    def add(self, path: str, text: str | None) -> None:
        if path not in self:
            if changed_since(path):
                self.theirs.add(path)
            self[path] = text


_copies: dict[str, tuple[Stamp, Path]] = {}
_held = 0
_number = itertools.count()
_left: dict[str, tuple[Stamp, str] | None] = {}   # each file as Hex last left it; None: Hex left it deleted
_folder: Path | None = None
_too_big: set[str] = set()       # folders with more files than can be looked at


def _store() -> Path:
    global _folder
    if _folder is None:
        root = paths.data_dir() / "undo"
        root.mkdir(parents=True, exist_ok=True)
        for old in root.iterdir():               # from a session that was killed
            with contextlib.suppress(OSError):
                if time.time() - old.stat().st_mtime > 86400:
                    shutil.rmtree(old, ignore_errors=True)
        _folder = root / f"{os.getpid()}-{int(time.time())}"
        _folder.mkdir(exist_ok=True)
        atexit.register(forget)
    return _folder


def forget() -> None:
    """Delete every copy."""
    global _folder, _held
    if _folder is not None:
        shutil.rmtree(_folder, ignore_errors=True)
    _folder, _held = None, 0
    _copies.clear()
    _left.clear()


def _stamp(path: str | Path) -> Stamp | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return None if stat.S_ISDIR(st.st_mode) else (st.st_size, st.st_mtime_ns)


def _digest(path: str | Path) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha1").hexdigest()
    except OSError:
        return ""


def _walk(folder: str, look: Look, until: float) -> bool:
    """Add every file under `folder`. False when there were too many."""
    todo = [folder]
    while todo:
        try:
            entries = list(os.scandir(todo.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() not in SKIP_DIRS and not entry.is_junction():
                        todo.append(entry.path)
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_file_attributes & _NOT_HERE:
                continue
            look[entry.path] = (st.st_size, st.st_mtime_ns)
        if len(look) >= MAX_FILES or time.monotonic() > until:
            return False
    return True


_QUOTED = re.compile(r"\"([^\"\r\n]+)\"|'([^'\r\n]+)'")


def _named(command: str) -> list[Path]:
    """Paths the command spells out that exist, wildcards expanded."""
    words = [a or b for a, b in _QUOTED.findall(command)] + re.split(r"[\s;|<>(){},=\"']+", command)
    out: dict[Path, None] = {}
    for word in words[:200]:
        if len(word) < 2 or word.startswith("-") or "://" in word:
            continue
        try:
            if any(c in word for c in "*?"):
                parent = tools.resolve_path(str(Path(word).parent))
                found: Iterator[Path] | list[Path] = parent.glob(Path(word).name)
            else:
                path = tools.resolve_path(word)
                found = [path] if path.exists() else []
            for path in found:
                out[path] = None
                if len(out) >= 500:
                    return list(out)
        except (OSError, ValueError, NotImplementedError, RuntimeError):
            continue
    return list(out)


def look_at(command: str, cwd: Path) -> tuple[Look, list[str], list[str]]:
    """The files here and the ones the command names elsewhere: all of them, the named ones, the folders looked in.
    A folder with too many files is left out, so there only the named files are covered."""
    until = time.monotonic() + LOOK_S
    look: Look = {}
    named: list[str] = []
    folders = [str(cwd)]
    for path in _named(command):
        if path.is_dir():
            if not path.is_relative_to(cwd) and path != Path(path.anchor) and not cwd.is_relative_to(path):
                folders.append(str(path))
        elif (stamp := _stamp(path)) is not None:
            look[str(path)] = stamp
            named.append(str(path))
    looked = []
    for folder in folders:
        found: Look = {}
        if folder in _too_big:
            continue
        if _walk(folder, found, until):
            look.update(found)
            looked.append(folder)
        else:
            _too_big.add(folder)
    return look, named, looked


def _drop(path: str) -> None:
    global _held
    if have := _copies.pop(path, None):
        _held -= have[0][0]
        have[1].unlink(missing_ok=True)


def _make_room(size: int, look: Look, wanted: bool) -> bool:
    """What a turn changed is held in memory by then, so any copy may go: other folders' first, and for a
    file the command names also this folder's."""
    for path in [p for p in _copies if p not in look] + (list(_copies) if wanted else []):
        if _held + size <= ALL_FILES:
            break
        _drop(path)
    return _held + size <= ALL_FILES


def _copy(look: Look, named: list[str]) -> None:
    global _held
    until = time.monotonic() + COPY_S
    first = dict.fromkeys(named)
    for path in [*first, *sorted((p for p in look if p not in first), key=lambda p: look[p][0])]:
        size = look[path][0]
        have = _copies.get(path)
        if have and have[0] == look[path]:
            continue
        if size > ONE_FILE:
            if path in first:
                continue
            break                                 # sorted: the rest is larger
        if _held + size > ALL_FILES and not _make_room(size, look, path in first):
            break
        if time.monotonic() > until:
            break
        target = _store() / str(next(_number))
        try:
            shutil.copyfile(path, target)
        except OSError:
            continue
        if _stamp(path) != look[path]:            # written while it was copied
            continue
        _drop(path)
        _copies[path] = (look[path], target)
        _held += size


def _before(path: str, stamp: Stamp) -> tools.Snapshot | None:
    have = _copies.get(path)
    if not have or have[0] != stamp:
        return None
    with contextlib.suppress(OSError):
        return tools.snapshot_text(have[1])
    return None


def left(path: str | Path) -> None:
    """Hex has just written or removed this file."""
    key, stamp = str(path), _stamp(path)
    _left[key] = (stamp, _digest(key) if stamp[0] <= ONE_FILE else "") if stamp else None


def changed_since(path: str | Path) -> bool:
    """Someone else has written, removed or made this file since Hex last touched it."""
    key = str(path)
    if key not in _left:
        return False
    was, now = _left[key], _stamp(key)
    if was is None or now is None:
        return (was is None) != (now is None)
    return now != was[0] and not (was[1] and now[0] == was[0][0] and _digest(key) == was[1])


_OVERWRITES = frozenset({"set-content", "clear-content", "out-file", "tee-object", "export-csv", "export-clixml"})
_ONTO = frozenset({"copy-item", "move-item"})


def at_risk(command: str, cwd: Path) -> list[str]:
    """Files this command would overwrite that are too large to keep a copy of."""
    facts = psparse.facts(command)
    names = {n.lower() for n in facts.names}
    if not (names & (_OVERWRITES | _ONTO) or re.search(r"(?<![-=0-9&])>\s*[^\s&$]", command)):
        return []
    named = _named(command)
    onto = [p for p in named if p.is_file()]
    if names & _ONTO and not names & _OVERWRITES:
        # The source stays or can be moved back; only what is already at the target is lost.
        target = next((p for p in named if p.is_dir()), None)
        onto = [target / p.name for p in onto] if target else sorted(onto, key=lambda p: command.rfind(p.name))[1:]
    return [p.name for p in onto if (s := _stamp(p)) and s[0] > ONE_FILE]


def around(command: str, files: TurnFiles | None, run: Callable[[], str]) -> str:
    """Run it, and add what it changed to `files`."""
    if files is None:
        return run()
    started = time.time_ns()
    try:
        cwd = Path.cwd().resolve()
        before, named, folders = look_at(command, cwd)
        _copy(before, named)
    except Exception:  # noqa: BLE001 - keeping copies must never stop a command
        return run()
    try:
        return run()
    finally:                                     # a cancelled or failed command changed files too
        with contextlib.suppress(Exception):
            _compare(before, folders, files, started)


def _compare(before: Look, folders: list[str], files: TurnFiles, started: int) -> None:
    after: Look = {}
    for folder in folders:
        _walk(folder, after, time.monotonic() + LOOK_S * 3)
    for path in before:
        if path not in after and (stamp := _stamp(path)) is not None:
            after[path] = stamp
    gone = [p for p in before if p not in after]
    new = [p for p in after if p not in before]
    # A move keeps the size and the modified time, so a large file needs no copy to go back.
    arrived: dict[Stamp, list[str]] = {}
    for path in new:
        arrived.setdefault(after[path], []).append(path)
    leaving: dict[Stamp, int] = {}
    for path in gone:
        leaving[before[path]] = leaving.get(before[path], 0) + 1
    for path in gone:
        same = arrived.get(before[path], [])
        if len(same) == 1 and leaving[before[path]] == 1 and path not in files and same[0] not in files:
            files.moves.append((path, same[0]))
            files.by_command.add(same[0])
            left(path)
            left(same[0])
            new.remove(same[0])
        else:
            _note(path, before[path], files)
    for path in new:
        # One that already existed came from outside the folder, or was a cloud file that is now on this disk.
        # Undo must not delete it.
        if path not in files:
            if os.stat(path).st_birthtime_ns < started - 2_000_000_000:
                continue
            files[path] = None
            files.by_command.add(path)
        left(path)
    for path, stamp in before.items():
        if path in after and after[path] != stamp:
            _note(path, stamp, files)


def _note(path: str, stamp: Stamp, files: TurnFiles) -> None:
    if path not in files:
        text = _before(path, stamp)
        if text is None:
            files.lost.append(path)
            return
        now = _stamp(path)
        if now and now[0] == stamp[0]:           # only its date changed
            with contextlib.suppress(OSError):
                if Path(path).read_bytes() == text.raw:
                    return
        if path in _left and (_left[path] or ((-1, -1), ""))[0] != stamp:
            files.theirs.add(path)
        files[path] = text
        files.by_command.add(path)
    left(path)


def put_back(files: dict[str, str | None]) -> tuple[list[str], list[str], list[str]]:
    """Undo one turn. Returns what was restored, what someone else changed since and so was left alone, and what failed."""
    done: list[str] = []
    alone: list[str] = []
    failed: list[str] = []
    theirs = files.theirs if isinstance(files, TurnFiles) else set()

    def one(path: Path, act: Callable[[], str]) -> None:
        if changed_since(path):
            alone.append(path.name)
            return
        try:
            done.append(act())
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{path.name}: {exc}")
            return
        left(path)
        if str(path) in theirs:                  # an earlier turn must not write over their version
            _left[str(path)] = ((-1, -1), "")

    def write(path: Path, text: str | None) -> str:
        if text is None:
            path.unlink(missing_ok=True)
            return f"deleted {path.name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        tools.restore_text(path, text)
        return path.name

    def move(new: Path, old: Path) -> str:
        if old.exists():
            raise FileExistsError(f"{old.name} exists again")
        old.parent.mkdir(parents=True, exist_ok=True)
        new.rename(old)
        left(old)
        return f"{new.name} back to {old.name}" if new.name != old.name else f"{new.name} moved back"

    for name, text in files.items():
        one(Path(name), lambda p=Path(name), t=text: write(p, t))
    for was, now in reversed(files.moves if isinstance(files, TurnFiles) else []):
        one(Path(now), lambda n=Path(now), o=Path(was): move(n, o))
    return done, alone, failed
