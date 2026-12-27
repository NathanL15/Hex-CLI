"""Copies of the files a command or script may change, so /undo can put them back.

The edit tools name the one file they touch. A command does not: `python
tidy.py` or `Get-Content a.csv | Set-Content a.csv` can empty any file, and
reading the command's text cannot tell. So the folder is looked at before and
after. Files not copied yet are copied first, the ones the command names and
then the smallest, within a limit on size and time.

Every change is one entry in the turn's journal: the file before and the state
Hex left it in. Undo goes through the entries backwards and acts on a file only
while it is still exactly in that state. Anything else is somebody's later
work, and neither that entry nor an earlier one for the file touches it.

The copies stay in the data folder and are deleted when Hex closes.
"""
from __future__ import annotations

import atexit
import contextlib
import ctypes
import hashlib
import itertools
import os
import re
import shutil
import stat
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import lockfile, netuse, paths, tools

SKIP_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".shellai",
                       ".mypy_cache", ".ruff_cache", ".pytest_cache"})
MAX_FILES = 5000                 # files looked at
ONE_FILE = 20 << 20
ALL_FILES = 200 << 20            # copies of unchanged files held at once
ALL_CHANGED = 500 << 20          # copies the turns still need
SHOWN = 1 << 20                  # larger files are not shown by /diff
LOOK_S, COPY_S = 1.0, 1.5        # before a command
_NOT_HERE = 0x400000 | 0x1000    # a cloud file that is not on this disk: reading it would download it
_MOUNT_POINT = 0xA0000003        # a junction
_ATTRIBUTES = 0x1 | 0x2 | 0x4 | 0x20     # read-only, hidden, system, archive


class Seen(NamedTuple):
    path: str
    size: int
    mtime: int
    born: int
    flags: int

    @property
    def stamp(self) -> tuple[int, int]:
        return self.size, self.mtime


Look = dict[str, Seen]           # by _key(path)


class Copy:
    """A copy on disk that a journal entry needs. The file goes when the entry does."""

    def __init__(self, path: Path, size: int) -> None:
        self.path, self.size, self.gone = path, size, False

    def drop(self) -> None:
        self.gone = True
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.drop()


class State(NamedTuple):
    size: int
    mtime: int
    digest: str                  # empty for a file too large to read each time


@dataclass
class Change:
    path: str
    before: Copy | bytes | None = None       # None: there was no file
    seen: Seen | None = None                 # its date and attributes then
    after: State | None = None               # None: Hex left no file
    command: bool = False                    # found by comparing the folder; no edit tool named it
    moved_from: str = ""


class TurnFiles(dict):
    """What one turn changed. The mapping, path -> the text before or None for a new file, is what /diff shows.
    `changes` is the journal /undo works from."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        given = args[0] if args and isinstance(args[0], TurnFiles) else None
        self.changes: list[Change] = given.changes if given else []
        self.lost: list[str] = given.lost if given else []         # changed, and no copy was kept
        self._open: dict[str, tuple[str, bytes | None, Seen | None]] = {}

    @property
    def moves(self) -> list[tuple[str, str]]:
        return [(c.moved_from, c.path) for c in self.changes if c.moved_from]

    def editing(self, path: str) -> None:
        """An edit tool is about to write this file."""
        seen = _see(path)
        snap = tools.snapshot_text(Path(path)) if seen else None
        self._open[_key(path)] = (path, snap.raw if snap is not None else None, seen)
        self.setdefault(path, snap)

    def edited(self, path: str) -> None:
        """It has finished, or failed."""
        if (was := self._open.pop(_key(path), None)) is None:
            return
        name, raw, seen = was
        after = _state(path)
        if (after is None) != (raw is None) or (after and raw is not None and after.digest != _digest_of(raw)):
            self.changes.append(Change(name, raw, seen, after))


_copies: dict[str, tuple[tuple[int, int], Path]] = {}
_held = 0
_needed: list[weakref.ref[Copy]] = []
_number = itertools.count()
_folder: Path | None = None
_too_big: set[str] = set()       # folders with more files than can be looked at
_lost_some = False               # what a command wrote may be all that is left of a file


def _key(path: str | Path) -> str:
    return os.path.normcase(str(path))


def sweep() -> None:
    """Delete the copies of a session that was killed."""
    root = paths.data_dir() / "undo"
    with contextlib.suppress(OSError):
        for old in root.iterdir():
            pid = old.name.split("-")[0]
            if pid.isdigit() and int(pid) != os.getpid() and not lockfile._pid_alive(int(pid)):
                shutil.rmtree(old, ignore_errors=True)


def _store() -> Path:
    global _folder, _held
    if _folder is None:
        sweep()
        _folder = paths.data_dir() / "undo" / f"{os.getpid()}-{int(time.time())}"
        atexit.register(forget)
    if not _folder.is_dir():
        _folder.mkdir(parents=True, exist_ok=True)
        _copies.clear()
        _held = 0
    return _folder


def forget() -> None:
    """Delete every copy."""
    global _folder, _held, _lost_some
    if _folder is not None:
        shutil.rmtree(_folder, ignore_errors=True)
    _folder, _held, _lost_some = None, 0, False
    _copies.clear()
    _needed.clear()


def _seen(path: str, st: os.stat_result) -> Seen:
    return Seen(path, st.st_size, st.st_mtime_ns, getattr(st, "st_birthtime_ns", st.st_ctime_ns), st.st_file_attributes)


def _see(path: str | Path) -> Seen | None:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return _seen(str(path), st) if stat.S_ISREG(st.st_mode) else None


def _digest_of(raw: bytes) -> str:
    return hashlib.sha1(raw).hexdigest()


def _digest(path: str | Path) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha1").hexdigest()
    except OSError:
        return ""


def _state(path: str | Path) -> State | None:
    seen = _see(path)
    if seen is None:
        return None
    return State(seen.size, seen.mtime, "" if seen.size > ONE_FILE or seen.flags & _NOT_HERE else _digest(path))


def _still(path: str, after: State | None) -> bool:
    """The file is as Hex left it."""
    now = _see(path)
    if now is None or after is None:
        return now is None and after is None and not os.path.lexists(path)
    return now.size == after.size and (now.mtime == after.mtime or bool(after.digest) and _digest(path) == after.digest)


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
                st = entry.stat(follow_symlinks=False)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() not in SKIP_DIRS and st.st_reparse_tag != _MOUNT_POINT:
                        todo.append(entry.path)
                    continue
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                look[_key(entry.path)] = _seen(entry.path, st)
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
        elif (seen := _see(path)) is not None:
            look[_key(path)] = seen
            named.append(_key(path))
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


def _drop(key: str) -> None:
    global _held
    if have := _copies.pop(key, None):
        _held -= have[0][0]
        have[1].unlink(missing_ok=True)


def _make_room(size: int, look: Look, wanted: bool) -> bool:
    """These copies are of files nobody has changed, so any may go: other folders' first, and for a file the
    command names also this folder's."""
    for key in [k for k in _copies if k not in look] + (list(_copies) if wanted else []):
        if _held + size <= ALL_FILES:
            break
        _drop(key)
    return _held + size <= ALL_FILES


def _copy(look: Look, named: list[str]) -> None:
    global _held
    until = time.monotonic() + COPY_S
    first = dict.fromkeys(named)
    for key in [*first, *sorted((k for k in look if k not in first), key=lambda k: look[k].size)]:
        seen = look[key]
        have = _copies.get(key)
        if have and have[0] == seen.stamp or seen.flags & _NOT_HERE:
            continue
        if seen.size > ONE_FILE:
            if key in first:
                continue
            break                                 # sorted: the rest is larger
        if _held + seen.size > ALL_FILES and not _make_room(seen.size, look, key in first):
            break
        if time.monotonic() > until:
            break
        target = _store() / str(next(_number))
        try:
            shutil.copyfile(seen.path, target)
        except OSError:
            continue
        now = _see(seen.path)
        if now is None or now.stamp != seen.stamp:     # written while it was copied
            continue
        _drop(key)
        _copies[key] = (seen.stamp, target)
        _held += seen.size


def _take(seen: Seen) -> Copy | None:
    """The copy of this file as it was, handed over to a journal entry."""
    global _held
    key = _key(seen.path)
    have = _copies.get(key)
    if not have or have[0] != seen.stamp or not have[1].is_file():
        return None
    del _copies[key]
    _held -= seen.size
    copy = Copy(have[1], seen.size)
    _needed.append(weakref.ref(copy))
    alive = [c for ref in _needed if (c := ref()) is not None and not c.gone]
    total = sum(c.size for c in alive)
    for old in alive:                             # oldest first
        if total <= ALL_CHANGED:
            break
        old.drop()
        total -= old.size
    _needed[:] = [weakref.ref(c) for c in alive if not c.gone]
    return copy


_WORD = re.compile(r"\"[^\"]*\"|'[^']*'|[^\s,]+")
_REDIRECT = re.compile(r"(?<![->=\w])[0-9*]?>(?![>&])\s*(?=\S)")
_WRITERS = frozenset({"set-content", "clear-content", "clc", "out-file", "tee-object", "tee", "export-csv", "epcsv",
                      "export-clixml"})
_ONTO = frozenset({"copy-item", "move-item", "copy", "cp", "cpi", "move", "mv", "mi", "xcopy"})
_SWITCHES = frozenset({"-force", "-append", "-nonewline", "-notypeinformation", "-noclobber", "-recurse", "-passthru",
                       "-path", "-filepath", "-literalpath", "-usequotes"})
_OUT_OPTIONS = frozenset({"-outfile", "-destinationpath", "-o", "--output"})
_DOTNET_WRITE = re.compile(r"(?:\]::|\.)(?:WriteAll\w+|Create|CreateText|OpenWrite)\(\s*(\"[^\"]+\"|'[^']+')", re.IGNORECASE)


def _targets(command: str, depth: int = 0) -> Iterator[Path]:
    """The files this command says it writes over."""
    def at(word: str) -> Path:
        return tools.resolve_path(word.strip("\"'"))

    bare = netuse._without_quoted(command)
    for m in _REDIRECT.finditer(bare):
        if word := _WORD.match(command, m.end()):
            yield at(word.group().rstrip(";)}|"))
    for m in _DOTNET_WRITE.finditer(command):
        yield at(m.group(1))
    start = 0
    for end in [*(m.start() for m in re.finditer(r"[;|&\n{}()]", bare)), len(command)]:
        words, start = _WORD.findall(command[start:end]), end + 1
        if not words:
            continue
        name = words[0].lower().removesuffix(".exe")
        low = [w.lower() for w in words]
        plain = [w for i, w in enumerate(words[1:], 1)
                 if not w.startswith("-") and not (name in ("copy", "move", "xcopy") and re.fullmatch(r"/\w+", w))
                 and (not low[i - 1].startswith("-") or low[i - 1] in _SWITCHES)]
        for i, option in enumerate(low[:-1]):
            if option in _OUT_OPTIONS and (name != "compress-archive" or "-force" in low):
                yield at(words[i + 1])
        if (name in _WRITERS or name in ("new-item", "ni") and "-force" in low) and "-append" not in low and plain:
            yield at(plain[0])
        if name == "compress-archive" and "-force" in low and "-destinationpath" not in low and len(plain) > 1:
            yield at(plain[1])
        if name in _ONTO:
            if "-destination" in low[:-1]:
                onto = words[low.index("-destination") + 1]
            elif len(plain) > 1:
                onto = plain.pop()
            else:
                continue
            target = at(onto)
            if target.is_dir():
                for source in plain:
                    path = at(source)
                    for one in path.parent.glob(path.name) if any(c in source for c in "*?") else [path]:
                        yield target / one.name
            else:
                yield target
    if depth < 3:
        for inner in netuse.nested_commands(command):
            yield from _targets(inner, depth + 1)


def at_risk(command: str) -> list[str]:
    """Files this command would overwrite that are too large to keep a copy of."""
    out: dict[str, None] = {}
    with contextlib.suppress(OSError, ValueError, RuntimeError, NotImplementedError):
        for path in _targets(command):
            if (seen := _see(path)) and seen.size > ONE_FILE:
                out[path.name] = None
    return list(out)


def _branch(cwd: Path) -> str:
    """What the repository's HEAD names; empty outside one."""
    for folder in (cwd, *cwd.parents):
        with contextlib.suppress(OSError):
            return (folder / ".git" / "HEAD").read_text(encoding="utf-8")
    return ""


def around(command: str, files: TurnFiles | None, run: Callable[[], str]) -> str:
    """Run it, and add what it changed to `files`."""
    if files is None:
        return run()
    started = time.time_ns()
    try:
        cwd = Path.cwd().resolve()
        before, named, folders = look_at(command, cwd)
        _copy(before, named)
        branch = _branch(cwd)
    except Exception:  # noqa: BLE001 - keeping copies must never stop a command
        return run()
    try:
        return run()
    finally:                                     # a cancelled or failed command changed files too
        with contextlib.suppress(Exception):
            # After a switch of branch the old files would be edits on the new one. Git has them.
            if _branch(cwd) == branch:
                _compare(before, folders, files, started)


def _compare(before: Look, folders: list[str], files: TurnFiles, started: int) -> None:
    after: Look = {}
    for folder in folders:
        _walk(folder, after, time.monotonic() + LOOK_S * 3)
    for key, seen in before.items():
        if key not in after and (now := _see(seen.path)) is not None:
            after[key] = now
    gone = [k for k in before if k not in after]
    changed = [k for k, seen in before.items() if k in after and after[k].stamp != seen.stamp]
    new = [k for k in after if k not in before]

    # A move keeps the size and the modified time, so a large file needs no copy to go back.
    arrived: dict[tuple[int, int], list[str]] = {}
    for key in new + changed:
        arrived.setdefault(after[key].stamp, []).append(key)
    leaving: dict[tuple[int, int], int] = {}
    for key in gone:
        leaving[before[key].stamp] = leaving.get(before[key].stamp, 0) + 1
    moves = {}
    for key in gone:
        there = arrived.get(before[key].stamp, [])
        if len(there) == 1 and leaving[before[key].stamp] == 1:
            moves[there[0]] = key
    moved = set(moves.values())

    for key in changed:
        _note(before[key], None if key in moves else _state(after[key].path), files)
    for key in gone:
        if key not in moved:
            _note(before[key], None, files)
    for to, was in moves.items():
        files.changes.append(Change(after[to].path, after=_state(after[to].path), command=True,
                                    moved_from=before[was].path))
    for key, seen in before.items():              # only the case of the name changed
        if key in after and key not in moves and after[key].stamp == seen.stamp and after[key].path != seen.path:
            files.changes.append(Change(after[key].path, after=_state(after[key].path), command=True, moved_from=seen.path))
    emptied = {_key(c.path) for c in files.changes if c.after is None} | {_key(c.moved_from) for c in files.changes}
    born = {before[k].born for k in gone}
    for key in new:
        seen = after[key]
        # One that already existed came from outside the folder. Undo must not delete it.
        if key in moves or seen.flags & _NOT_HERE or not (
                seen.born >= started - 2_000_000_000 or seen.born in born or key in emptied):
            continue
        if (state := _state(seen.path)) is not None:
            files.changes.append(Change(seen.path, after=state, command=True))
            files.setdefault(seen.path, None)


def _note(seen: Seen, after: State | None, files: TurnFiles) -> None:
    global _lost_some
    copy = _take(seen)
    if copy is None:
        files.lost.append(seen.path)
        _lost_some = True
        return
    if after and after.size == seen.size and after.digest and _digest(copy.path) == after.digest:
        return                                   # only its date changed
    files.changes.append(Change(seen.path, copy, seen, after, command=True))
    if seen.path not in files:
        files[seen.path] = tools.snapshot_text(copy.path) if seen.size <= SHOWN else "\0"


def _write(path: Path, before: Copy | bytes, seen: Seen | None) -> None:
    """Put the file back in one step, with its date and attributes."""
    if isinstance(before, Copy) and before.gone:
        raise OSError("its copy was deleted to make room")
    path.parent.mkdir(parents=True, exist_ok=True)
    now = _see(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.hextmp")
    try:
        if isinstance(before, Copy):
            shutil.copyfile(before.path, tmp)
        else:
            tmp.write_bytes(before)
        if now and now.flags & 1:
            os.chmod(path, stat.S_IWRITE)
        try:
            tmp.replace(path)
        except OSError:
            if now and now.flags & 1:
                os.chmod(path, stat.S_IREAD)
            raise
    except PermissionError as exc:
        raise PermissionError("another program may have it open") from exc
    finally:
        tmp.unlink(missing_ok=True)
    if seen:
        with contextlib.suppress(OSError):
            os.utime(path, ns=(seen.mtime, seen.mtime))
        if seen.flags & _ATTRIBUTES:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), seen.flags & _ATTRIBUTES)


def _move_back(change: Change) -> str:
    new, old = Path(change.path), Path(change.moved_from)
    old.parent.mkdir(parents=True, exist_ok=True)
    new.rename(old)
    return f"{new.name} back to {old.name}" if new.name != old.name else f"{new.name} moved back"


def _undo(change: Change) -> str:
    path = Path(change.path)
    if change.moved_from:
        return _move_back(change)
    if change.before is None:
        if (now := _see(path)) and now.flags & 1:
            os.chmod(path, stat.S_IWRITE)
        path.unlink(missing_ok=True)
        return f"deleted {path.name}"
    _write(path, change.before, change.seen)
    return path.name


def put_back(files: dict[str, str | None]) -> tuple[list[str], list[str], list[str]]:
    """Undo one turn. Returns what was restored, what was left as it is, and what failed. Only the entries that
    failed stay in the journal, so they can be tried again."""
    done: dict[str, None] = {}
    alone: dict[str, None] = {}
    failed: list[str] = []
    settled: set[str] = set()                    # an earlier entry for these must not act either
    again: set[str] = set()
    left: list[Change] = []
    for change in reversed(files.changes if isinstance(files, TurnFiles) else []):
        keys = {_key(change.path)} | ({_key(change.moved_from)} if change.moved_from else set())
        name = Path(change.path).name
        if keys & again:
            again |= keys
            left.insert(0, change)
        elif keys & settled:
            settled |= keys
        elif (not _still(change.path, change.after)
              or change.moved_from and len(keys) == 2 and os.path.lexists(change.moved_from)
              or change.command and change.before is None and not change.moved_from and _lost_some):
            settled |= keys
            alone[name] = None
        else:
            try:
                done[_undo(change)] = None
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{name}: {exc}")
                again |= keys
                left.insert(0, change)
    if isinstance(files, TurnFiles):
        files.changes[:] = left
    return list(done), list(alone), failed
