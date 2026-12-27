"""hexcli.handoff: work passed between Hex and Claude Code in the same folder, through one short-lived note each way.

.shellai/handoff-to-claude.md is written by Hex: the requests, the answers, the changed files as diffs, and what
failed or was left undone. It comes from records Hex already holds; no model is asked, so nothing in it is a guess.
.shellai/handoff-to-hex.md is written by Claude Code. Whoever picks a note up deletes it.
"""
from __future__ import annotations

import contextlib
import difflib
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from hexcli.tools import plain, text_now

_ANSWER_MAX = 600
_DIFF_MAX = 4000
_INCOMING_MAX = 2000          # about 500 tokens of a 4K window
_SKIP_DIRS = {"node_modules", "__pycache__", "venv", "env", "build", "dist", "target"}


def outgoing(root: Path) -> Path:
    return root / ".shellai" / "handoff-to-claude.md"


def incoming(root: Path) -> Path:
    return root / ".shellai" / "handoff-to-hex.md"


def take(root: Path) -> tuple[str, bool]:
    """The note left for Hex, removed from the folder; '' when there is none.
    A note too long for the window is read in parts: True while a part waits."""
    path = incoming(root)
    if not path.is_file():
        return "", False
    text = plain(path.read_text(encoding="utf-8", errors="replace")).strip()
    if len(text) > _INCOMING_MAX:
        cut = text.rfind("\n", _INCOMING_MAX // 2, _INCOMING_MAX)
        cut = cut if cut > 0 else _INCOMING_MAX
        path.write_text(text[cut:].strip(), encoding="utf-8")
        return text[:cut].rstrip(), True
    path.unlink()
    with contextlib.suppress(OSError):      # only when nothing else is in it
        path.parent.rmdir()
    return text, False


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "\n…"


def _name(path: str, root: Path) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return path


def first_versions(stack: list[dict[str, str | None]]) -> dict[str, str | None]:
    """Each changed file as it was before the session's first change to it."""
    first: dict[str, str | None] = {}
    for turn in stack:
        for path, text in turn.items():
            first.setdefault(path, text)
    return first


def _changes(first: dict[str, str | None], root: Path) -> list[str]:
    out = []
    for path, before in first.items():
        name, p = _name(path, root), Path(path)
        try:
            after = text_now(p)
        except OSError as exc:
            out.append(f"### {name} (could not be read: {exc.strerror})")
            continue
        old = None if before is None else before.replace("\r\n", "\n")
        if after == old:
            continue
        if "\0" in (old or "")[:8000] or "\0" in (after or "")[:8000]:
            out.append(f"### {name} (changed, not text)")
            continue
        what = "created" if before is None else "deleted" if after is None else "changed"
        diff = "\n".join(difflib.unified_diff((old or "").splitlines(), (after or "").splitlines(),
                                              "before", "after", lineterm="", n=2))
        fence = "`" * (4 if "```" in diff else 3)
        out.append(f"### {name} ({what})\n\n{fence}diff\n{_cut(diff, _DIFF_MAX)}\n{fence}")
    return out


def _other_changes(turns: list[dict[str, Any]], known: set[str], root: Path) -> list[str]:
    """Files written since the session's first request that no Hex edit accounts for: a command's work, or the
    user's own. In a git folder, deletions and renames too, which leave no file to look at."""
    try:
        since = datetime.fromisoformat(turns[0]["timestamp"]).timestamp()
    except (IndexError, KeyError, ValueError):
        return []
    out, seen = [], 0
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS]
        for name in files:
            seen += 1
            path = os.path.join(folder, name)
            with contextlib.suppress(OSError):
                if path not in known and os.stat(path).st_mtime >= since:
                    out.append(f"- {_name(path, root)}")
        if seen > 20_000 or len(out) > 40:
            break
    return out + [f"- {line[3:]} ({'renamed' if 'R' in line[:2] else 'deleted'})"
                  for line in _git(root, "status", "--short").splitlines() if "D" in line[:2] or "R" in line[:2]]


def _problems(turns: list[dict[str, Any]]) -> list[str]:
    out = []
    last: dict[tuple[str, str], str] = {}      # a call that failed and later worked is not a problem
    for turn in turns:
        asked = _cut(" ".join(str(turn.get("prompt") or "").split()), 120)
        if turn.get("completion_status") not in (None, "completed"):
            out.append(f"- {str(turn['completion_status']).capitalize()}: {asked}")
        for call in turn.get("tool_calls") or []:
            args = call.get("args_summary") or {}
            last[str(call.get("tool")), str(args.get("path") or args.get("command") or "")] = str(call.get("status"))
    return out + [f"- Failed `{tool}` {_cut(target, 160)}".rstrip()
                  for (tool, target), status in last.items() if status in ("error", "failed")]


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=5, stdin=subprocess.DEVNULL)
        return r.stdout.rstrip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def build(messages: list[dict[str, str]], stack: list[dict[str, str | None]], turns: list[dict[str, Any]],
          root: Path) -> str:
    head = f"# Handoff from Hex CLI, {datetime.now():%Y-%m-%d %H:%M}\n\nFolder: {root}"
    if branch := _git(root, "rev-parse", "--abbrev-ref", "HEAD"):
        head += f"\nBranch: {branch}"
    parts = [head]
    talk = [f"**{'Asked' if m['role'] == 'user' else 'Answered'}:** {_cut(m.get('content', '').strip(), _ANSWER_MAX)}"
            for m in messages if m.get("role") in ("user", "assistant")]
    parts.append("## Conversation\n\n" + ("\n\n".join(talk) or "Empty."))
    parts.append("## Files\n\n" + ("\n\n".join(_changes(first_versions(stack), root)) or "No file is different."))
    if others := _other_changes(turns, set(first_versions(stack)), root):
        parts.append("## Also changed since the session began\n\n" + "\n".join(others))
    if problems := _problems(turns):
        parts.append("## Unfinished or failed\n\n" + "\n".join(problems))
    return "\n\n".join(parts) + "\n"


def write(text: str, root: Path) -> Path:
    path = outgoing(root)
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
