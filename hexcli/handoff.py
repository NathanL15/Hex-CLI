"""hexcli.handoff: what a session did, written down for whoever continues it.

A session worked offline on a small model is often finished later by a person or a stronger agent. /handoff
writes the requests, the answers, the changed files as diffs, and what failed or was left undone. Everything
comes from records Hex already holds; no model is asked, so nothing in it is a guess.
"""
from __future__ import annotations

import difflib
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

_ANSWER_MAX = 600
_DIFF_MAX = 4000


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
        after = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
        old = None if before is None else before.replace("\r\n", "\n")
        if after == old:
            continue
        what = "created" if before is None else "deleted" if after is None else "changed"
        diff = "\n".join(difflib.unified_diff((old or "").splitlines(), (after or "").splitlines(),
                                              "before", "after", lineterm="", n=2))
        fence = "`" * (4 if "```" in diff else 3)
        out.append(f"### {name} ({what})\n\n{fence}diff\n{_cut(diff, _DIFF_MAX)}\n{fence}")
    return out


def _problems(turns: list[dict[str, Any]]) -> list[str]:
    out = []
    for turn in turns:
        asked = _cut(" ".join(str(turn.get("prompt") or "").split()), 120)
        if turn.get("completion_status") not in (None, "completed"):
            out.append(f"- {str(turn['completion_status']).capitalize()}: {asked}")
        for call in turn.get("tool_calls") or []:
            if call.get("status") == "error":
                args = call.get("args_summary") or {}
                target = args.get("path") or args.get("command") or ""
                out.append(f"- Failed `{call.get('tool')}` {_cut(str(target), 160)}".rstrip())
    return list(dict.fromkeys(out))


def _branch(root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, capture_output=True, text=True,
                           timeout=5, stdin=subprocess.DEVNULL)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def build(messages: list[dict[str, str]], stack: list[dict[str, str | None]], turns: list[dict[str, Any]],
          root: Path) -> str:
    head = f"# Handoff, {datetime.now():%Y-%m-%d %H:%M}\n\nFolder: {root}"
    if branch := _branch(root):
        head += f"\nBranch: {branch}"
    parts = [head]
    talk = [f"**{'Asked' if m['role'] == 'user' else 'Answered'}:** {_cut(m.get('content', '').strip(), _ANSWER_MAX)}"
            for m in messages if m.get("role") in ("user", "assistant")]
    parts.append("## Conversation\n\n" + ("\n\n".join(talk) or "Empty."))
    parts.append("## Files\n\n" + ("\n\n".join(_changes(first_versions(stack), root)) or "No file is different."))
    if problems := _problems(turns):
        parts.append("## Unfinished or failed\n\n" + "\n".join(problems))
    return "\n\n".join(parts) + "\n"


def write(text: str, root: Path) -> Path:
    path = root / ".shellai" / "handoff.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
