#!/usr/bin/env python3
"""hexcli.diffview — render what the agent actually changed.

Until now a file mutation showed only "◆ edit_file" and the user had to trust
it. The harness already holds both sides (undo snapshots are captured before
the first write to each path), so rendering a diff costs ZERO model tokens and
no latency — the cheapest trust feature available on 15 tok/s hardware.

Pure formatting: takes before/after text, returns coloured lines. No I/O.
"""
from __future__ import annotations

import difflib

from .ui import C

_MAX_HUNK_LINES = 40      # per file, before eliding the middle
_MAX_LINE_CHARS = 200
_MAX_FILES = 20           # a command can change hundreds


def render_diff(before: str | None, after: str, path: str,
                color: bool = True, max_lines: int = _MAX_HUNK_LINES) -> str:
    """Unified diff for one file. `before=None` means the file was created."""
    if "\0" in (before or "")[:8000] or "\0" in after[:8000]:
        return _head(f"{'+ created' if before is None else '~'} {path} (not text)", color)
    if before is None:
        lines = after.splitlines()
        shown = lines[:max_lines]
        out = [_head(f"+ created {path} ({len(lines)} lines)", color)]
        out += [_add("+" + _clip(ln), color) for ln in shown]
        if len(lines) > max_lines:
            out.append(_dim(f"  … {len(lines) - max_lines} more lines", color))
        return "\n".join(out)

    before = before.replace("\r\n", "\n")   # snapshots keep the file's own line endings
    if before == after:
        return _dim(f"  {path}: no change", color)

    diff = list(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        lineterm="", n=2,
    ))
    # Drop the ---/+++ header lines; the path is in our own header.
    body = [ln for ln in diff[2:] if ln]
    added = sum(1 for ln in body if ln.startswith("+"))
    removed = sum(1 for ln in body if ln.startswith("-"))

    out = [_head(f"~ {path}  (+{added} −{removed})", color)]
    if len(body) > max_lines:
        head_n = max_lines // 2
        tail_n = max_lines - head_n
        shown = body[:head_n] + [f"… {len(body) - max_lines} more diff lines …"] + body[-tail_n:]
    else:
        shown = body
    for ln in shown:
        clipped = _clip(ln)
        if ln.startswith("+"):
            out.append(_add(clipped, color))
        elif ln.startswith("-"):
            out.append(_rem(clipped, color))
        elif ln.startswith("@@"):
            out.append(_dim(clipped, color))
        else:
            out.append(_plain(clipped, color))
    return "\n".join(out)


def changed_lines(before: str, after: str, limit: int = 400) -> str:
    """The lines of `after` that differ from `before`, each run with one line of context either side."""
    old, new = before.replace("\r\n", "\n").split("\n"), after.replace("\r\n", "\n").split("\n")
    shorter = min(len(old), len(new))
    head = next((i for i in range(shorter) if old[i] != new[i]), shorter)
    tail = next((i for i in range(shorter - head) if old[-1 - i] != new[-1 - i]), shorter - head)
    a, b = old[head:len(old) - tail], new[head:len(new) - tail]
    if len(a) * len(b) > 250_000:        # matching takes seconds on a large rewrite, and only `limit` is shown
        runs = [(0, 1), (len(b) - 1, len(b))]
    else:
        runs = [op[3:] for op in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op[0] != "equal"]
    parts = ["\n".join(new[max(0, head + start - 1):head + end + 1]) for start, end in runs]
    text = "\n...\n".join(parts)
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n..."


def render_turn_diffs(snapshots: dict[str, str | None],
                      read_current, color: bool = True) -> str:
    """Diffs for every path a turn touched.

    `snapshots` is the undo map {resolved_path: original_or_None};
    `read_current(path)` returns the file's text now (or None if deleted).
    """
    blocks: list[str] = [_head(f"~ moved {was} to {now}", color) for was, now in getattr(snapshots, "moves", ())]
    for path in list(snapshots)[:_MAX_FILES]:
        before = snapshots[path]
        try:
            after = read_current(path)
        except Exception:
            continue
        if after is None:
            blocks.append(_head(f"- deleted {path}", color))
            continue
        blocks.append(render_diff(before, after, path, color=color))
    if len(snapshots) > _MAX_FILES:
        blocks.append(_dim(f"  and {len(snapshots) - _MAX_FILES} more files", color))
    return "\n".join(blocks)


def _clip(line: str) -> str:
    return line if len(line) <= _MAX_LINE_CHARS else line[:_MAX_LINE_CHARS] + " …"


def _head(t: str, color: bool) -> str:
    return f"{C.BCYAN}{t}{C.RESET}" if color else t


def _add(t: str, color: bool) -> str:
    return f"{C.GREEN}{t}{C.RESET}" if color else t


def _rem(t: str, color: bool) -> str:
    return f"{C.RED}{t}{C.RESET}" if color else t


def _dim(t: str, color: bool) -> str:
    return f"{C.DIM}{t}{C.RESET}" if color else t


def _plain(t: str, color: bool) -> str:
    return t
