#!/usr/bin/env python3
"""hexcli.lineedit — a real input line for the REPL.

Replaces bare ``input()`` with persistent history, Tab completion, word-wise
editing and multi-line paste. Pure stdlib: the key source is ``msvcrt`` (which
hexcli.agent already depends on for Esc-to-cancel), so this adds no third-party
dependency and keeps the "stdlib + numpy/onnxruntime" rule intact.

Design notes
------------
*Testability.* The editor never touches ``msvcrt`` directly. It pulls tokens
from an injectable ``read_key`` callable and writes through an injectable
``write``. Tests drive it with a scripted token list and assert on the returned
string, so the whole editor is covered by the offline suite with no terminal.

*Rendering.* Every redraw is anchored on the cursor position we set ourselves,
so the anchor is always known: move up ``cursor_row`` rows, clear downward,
rewrite, then move to the computed (row, col).

The one subtlety is deferred wrap: a line of exactly ``width`` characters
leaves the cursor at the right margin rather than on the next row, so a naive
``ceil`` row count is off by one for exact multiples. Rather than special-case
it everywhere, ``_pad`` appends one space to any line whose visible length is
an exact positive multiple of the width. No line is then ever an exact
multiple, ``rows = n // width + 1`` holds universally, and the pad is
invisible.
"""
from __future__ import annotations

import os
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hexcli import paths

# ── key tokens ──────────────────────────────────────────────────────────────
# Multi-character names never collide with printable input, which is always a
# single character.
ENTER = "<enter>"
NEWLINE = "<newline>"        # a newline that came from a paste, not a keypress
BACKSPACE = "<backspace>"
DELETE = "<delete>"
TAB = "<tab>"
LEFT = "<left>"
RIGHT = "<right>"
UP = "<up>"
DOWN = "<down>"
HOME = "<home>"
END = "<end>"
WORD_LEFT = "<word-left>"
WORD_RIGHT = "<word-right>"
KILL_WORD = "<kill-word>"    # Ctrl+W, Ctrl+Backspace
KILL_WORD_FORWARD = "<kill-word-forward>"  # Ctrl+Delete
BUFFER_START = "<buffer-start>"  # Ctrl+Home: the first line of a multi-line entry
BUFFER_END = "<buffer-end>"      # Ctrl+End
KILL_LINE = "<kill-line>"    # Ctrl+K
KILL_TO_START = "<kill-to-start>"  # Ctrl+U
UNDO = "<undo>"              # Ctrl+Z
REDO = "<redo>"              # Ctrl+Y
CLEAR_SCREEN = "<clear-screen>"    # Ctrl+L
INTERRUPT = "<interrupt>"    # Ctrl+C
EOF_KEY = "<eof>"            # Ctrl+D on an empty buffer
ESCAPE = "<escape>"
ZOOM_IN = "<zoom-in>"        # Ctrl+Plus  (main row or numpad)
ZOOM_OUT = "<zoom-out>"      # Ctrl+Minus
PASTE = "<paste>"            # prefix: the rest of the token is pasted text
EXHAUSTED = "<exhausted>"    # key source ran out (tests / closed stdin)
IDLE = "<idle>"              # nothing typed for a while: a chance to repaint
RESIZE = "<resize>"          # the console window was resized: re-anchor

_ANSI_RE = re.compile(r"\033\[[0-9;?]*[A-Za-z]")

# Extended (0x00 / 0xe0 prefixed) scancodes on Windows.
_EXTENDED = {
    "H": UP, "P": DOWN, "K": LEFT, "M": RIGHT,
    "G": HOME, "O": END, "S": DELETE,
    "s": WORD_LEFT, "t": WORD_RIGHT,
    "\x93": KILL_WORD_FORWARD, "w": BUFFER_START, "u": BUFFER_END,
}
_CONTROL = {
    "\r": ENTER, "\n": NEWLINE, "\t": TAB,
    "\x08": BACKSPACE, "\x7f": KILL_WORD,   # 0x7f is Ctrl+Backspace on a Windows console
    "\x01": HOME, "\x05": END,
    "\x02": LEFT, "\x06": RIGHT,
    "\x0e": DOWN, "\x10": UP,
    "\x03": INTERRUPT, "\x04": EOF_KEY,
    "\x0b": KILL_LINE, "\x15": KILL_TO_START, "\x17": KILL_WORD,
    "\x0c": CLEAR_SCREEN, "\x1b": ESCAPE,
    "\x1a": UNDO, "\x19": REDO,
}


def _cell_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def visible_len(text: str) -> int:
    """Cells ignoring ANSI styling — what the terminal actually shows. Wide
    (CJK, emoji) glyphs count two."""
    return sum(_cell_width(ch) for ch in _ANSI_RE.sub("", text))


def _wrap_visible(text: str, width: int) -> str:
    """Insert a newline after every `width` visible characters, leaving ANSI
    styling untouched and never ending on a newline."""
    out: list[str] = []
    col = 0
    i = 0
    while i < len(text):
        m = _ANSI_RE.match(text, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        w = _cell_width(text[i])
        if col + w > width:
            out.append("\n")
            col = 0
        out.append(text[i])
        col += w
        i += 1
    return "".join(out)


def _wrap_words_visible(text: str, width: int) -> str:
    """Like _wrap_visible, but a row that would end mid-word breaks at the
    last space on it instead (the space is dropped); a word wider than the
    row still breaks hard. For finished lines, where no cursor arithmetic
    depends on the break positions."""
    out: list[str] = []
    col = 0
    space_at: int | None = None   # index in `out` of the last space on this row
    col_after_space = 0
    i = 0
    while i < len(text):
        m = _ANSI_RE.match(text, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        ch = text[i]
        w = _cell_width(ch)
        if col + w > width:
            if space_at is not None and ch != " ":
                out[space_at] = "\n"
                col -= col_after_space
            else:
                out.append("\n")
                col = 0
            space_at = None
            if ch == " " and col == 0:
                i += 1   # a break at a space: the space is the break
                continue
        out.append(ch)
        col += w
        if ch == " ":
            space_at = len(out) - 1
            col_after_space = col
        i += 1
    return "".join(out)


# ── key source ──────────────────────────────────────────────────────────────

_VK_ZOOM_IN = frozenset({0xBB, 0x6B})    # VK_OEM_PLUS, VK_ADD
_VK_ZOOM_OUT = frozenset({0xBD, 0x6D})   # VK_OEM_MINUS, VK_SUBTRACT
# Keys whose key-down carries no character and that msvcrt drops silently.
_VK_MODIFIERS = frozenset({0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0x90, 0x91,
                           0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})
_CTRL_PRESSED = 0x0008 | 0x0004          # LEFT_CTRL_PRESSED | RIGHT_CTRL_PRESSED
_SHIFT_PRESSED = 0x0010
_VK_RETURN = 0x0D


def _console_peek() -> Callable[[], str | None] | None:
    """A look at the head of the console input queue, ahead of ``msvcrt``.

    Ctrl+Plus / Ctrl+Minus produce no character, so ``getwch`` never returns
    them — it skips the event. The returned callable blocks until an event is
    queued, then: returns a zoom token for those chords (consuming the event);
    returns "" after consuming an event msvcrt would drop anyway (key-ups,
    bare modifiers, mouse/focus events) so the Ctrl key-down that precedes
    the chord cannot hide it; returns None to hand a real key to msvcrt.
    The factory returns None where stdin is not a console (tests, pipes).
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _KeyEvent(ctypes.Structure):
        _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD), ("wVirtualScanCode", wintypes.WORD),
                    ("UnicodeChar", wintypes.WCHAR), ("dwControlKeyState", wintypes.DWORD)]

    class _Event(ctypes.Union):
        _fields_ = [("KeyEvent", _KeyEvent), ("_raw", ctypes.c_byte * 16)]

    class _Record(ctypes.Structure):
        _fields_ = [("EventType", wintypes.WORD), ("Event", _Event)]

    k32 = ctypes.windll.kernel32
    handle = k32.GetStdHandle(-10)
    mode = wintypes.DWORD()
    if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
        return None
    rec = _Record()
    count = wintypes.DWORD()

    def consume() -> None:
        k32.ReadConsoleInputW(handle, ctypes.byref(rec), 1, ctypes.byref(count))

    def peek() -> str | None:
        # 100 ms slices, so a Ctrl+C at the prompt is still raised promptly.
        # After a second with nothing queued, hand back IDLE so the editor
        # can refresh the status line it draws under the input.
        waited = 0
        while k32.WaitForSingleObject(handle, 100) != 0:
            waited += 1
            if waited >= _IDLE_SLICES:
                return IDLE
        if not k32.PeekConsoleInputW(handle, ctypes.byref(rec), 1, ctypes.byref(count)) or not count.value:
            return ""
        if rec.EventType == 4:  # WINDOW_BUFFER_SIZE_EVENT: the window resized
            # A drag produces a burst of these; handle the last size once.
            consume()
            while (k32.PeekConsoleInputW(handle, ctypes.byref(rec), 1, ctypes.byref(count))
                   and count.value and rec.EventType == 4):
                consume()
            return RESIZE
        if rec.EventType != 1:  # not a KEY_EVENT
            consume()
            return ""
        key = rec.Event.KeyEvent
        if key.bKeyDown and key.wVirtualKeyCode == _VK_RETURN and key.dwControlKeyState & _SHIFT_PRESSED:
            # Shift+Enter: a new line inside the entry, as in every chat UI.
            # msvcrt would hand this over as a plain Enter and submit.
            consume()
            return NEWLINE
        if key.bKeyDown and key.dwControlKeyState & _CTRL_PRESSED:
            if key.wVirtualKeyCode in _VK_ZOOM_IN:
                consume()
                return ZOOM_IN
            if key.wVirtualKeyCode in _VK_ZOOM_OUT:
                consume()
                return ZOOM_OUT
        if not key.bKeyDown or (key.UnicodeChar == "\x00" and key.wVirtualKeyCode in _VK_MODIFIERS):
            consume()
            return ""
        return None

    return peek


def windows_key_reader() -> Callable[[], str]:
    """Token stream over ``msvcrt``.

    Paste detection: a pasted block arrives as a burst, so a carriage return
    with more input already buffered behind it is a line break inside pasted
    text, not the user pressing Enter. Without this, pasting a three-line
    traceback submits the first line and leaves the rest as stray commands.
    """
    import msvcrt
    peek = _console_peek()
    pending: list[str] = []

    def read() -> str:
        if pending:
            return pending.pop(0)
        while peek is not None:
            token = peek()
            if token is None:
                break
            if token:
                return token
        ch = msvcrt.getwch()
        if not msvcrt.kbhit():
            # Ordinary typing: one key, nothing queued behind it.
            if ch in ("\x00", "\xe0"):
                return _EXTENDED.get(msvcrt.getwch(), "")
            return _CONTROL.get(ch, ENTER if ch == "\r" else ch)
        # A burst. Ctrl+V in a classic console injects the clipboard as
        # keystrokes, so drain everything queued (with a short grace period
        # for the console to finish injecting) and hand it over as ONE paste:
        # one insert, one redraw, and never a submit — the old
        # one-key-at-a-time path retyped the block visibly and treated a
        # carriage return with an empty queue behind it as Enter, so a block
        # that ended in a newline sent itself.
        raw = [ch]
        while True:
            while msvcrt.kbhit():
                raw.append(msvcrt.getwch())
            time.sleep(_BURST_GRACE_S)
            if not msvcrt.kbhit():
                break
        if _is_paste(raw):
            return PASTE + _paste_text(raw)
        tokens = _burst_tokens(raw)
        pending.extend(tokens[1:])
        return tokens[0] if tokens else ""

    return read


_BURST_GRACE_S = 0.02
_PASTE_MIN_CHARS = 3
_IDLE_SLICES = 10            # × 100 ms between idle repaints of the status line


def _is_paste(raw: list[str]) -> bool:
    """Three or more queued characters is a paste, not key rollover."""
    return len(raw) >= _PASTE_MIN_CHARS


def _burst_tokens(raw: list[str]) -> list[str]:
    """A short burst (fast typing) replayed as ordinary tokens."""
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        i += 1
        if ch in ("\x00", "\xe0"):
            if i < len(raw):
                out.append(_EXTENDED.get(raw[i], ""))
                i += 1
            continue
        if ch == "\r":
            out.append(ENTER if i == len(raw) else NEWLINE)
            continue
        out.append(_CONTROL.get(ch, ch))
    return [t for t in out if t]


def _paste_text(raw: list[str]) -> str:
    """Clipboard keystrokes as text: CR and CRLF become newlines, tabs become
    four spaces (the editor measures a tab as one cell), extended-key pairs
    and other control characters are dropped, and one trailing newline is
    removed so the cursor lands at the end of the last pasted line."""
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        i += 1
        if ch in ("\x00", "\xe0"):
            i += 1
            continue
        if ch == "\r":
            out.append("\n")
            if i < len(raw) and raw[i] == "\n":
                i += 1
            continue
        if ch == "\n":
            out.append("\n")
        elif ch == "\t":
            out.append("    ")
        elif ch >= " " and ch != "\x7f":
            out.append(ch)
    text = "".join(out)
    return text[:-1] if text.endswith("\n") else text


# ── history ─────────────────────────────────────────────────────────────────

class History:
    """Newline-delimited history file, most recent last.

    Entries containing newlines are stored with literal ``\\n`` escapes so the
    file stays one-entry-per-line and survives hand editing.
    """

    def __init__(self, path: Path | None = None, limit: int = 500) -> None:
        self.path = path
        self.limit = limit
        self.entries: list[str] = []
        self.load()

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        self.entries = [
            line.replace("\\n", "\n")
            for line in raw.splitlines()
            if line.strip()
        ][-self.limit:]

    def add(self, entry: str) -> None:
        entry = entry.strip()
        # Skip blanks and immediate repeats; re-running the same command twice
        # should not need two Up presses to get past.
        if not entry or (self.entries and self.entries[-1] == entry):
            return
        self.entries.append(entry)
        del self.entries[:-self.limit]
        self.save()

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                "\n".join(e.replace("\n", "\\n") for e in self.entries) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass  # history is a convenience; never break the REPL over it


# ── completion ──────────────────────────────────────────────────────────────

def _path_candidates(fragment: str) -> list[str]:
    frag = fragment.replace("/", os.sep)
    directory, _, stem = frag.rpartition(os.sep)
    base = Path(directory) if directory else Path(".")
    try:
        names = sorted(p.name + (os.sep if p.is_dir() else "")
                       for p in base.iterdir())
    except OSError:
        return []
    prefix = (directory + os.sep) if directory else ""
    low = stem.lower()
    return [prefix + n for n in names if n.lower().startswith(low)]


def default_completer(
    commands: Sequence[str],
    config_keys: Callable[[], Iterable[str]] | None = None,
) -> Callable[[str], list[str]]:
    """Completer over slash commands, their arguments, and file paths.

    Returns a function mapping the text left of the cursor to candidate
    completions *of the final word*.
    """

    def complete(text: str) -> list[str]:
        stripped = text.lstrip()
        parts = stripped.split()
        trailing_space = text.endswith((" ", "\t"))
        word = "" if trailing_space else (parts[-1] if parts else "")

        # First word, and it looks like a command → complete command names.
        if stripped.startswith("/") and len(parts) <= 1 and not trailing_space:
            return [c for c in commands if c.startswith(word.lower())]

        head = parts[0].lower() if parts else ""
        if head == "/config" and len(parts) <= 2 and config_keys is not None:
            return sorted(k for k in config_keys() if k.startswith(word))
        if head in {"/resume", "/memory"}:
            return []  # arguments are not on disk in a predictable place
        return _path_candidates(word)

    return complete


def common_prefix(items: Sequence[str]) -> str:
    if not items:
        return ""
    first, last = min(items), max(items)
    for i, ch in enumerate(first):
        if i >= len(last) or last[i] != ch:
            return first[:i]
    return first


# ── the editor ──────────────────────────────────────────────────────────────

def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_-."


class LineEditor:
    """A single-buffer line editor supporting embedded newlines."""

    CONT_PROMPT = "...  "

    def __init__(
        self,
        *,
        history: History | None = None,
        completer: Callable[[str], list[str]] | None = None,
        command_help: Mapping[str, str] | None = None,
        read_key: Callable[[], str] | None = None,
        write: Callable[[str], None] | None = None,
        width: int | None = None,
        height: int | None = None,
        styled: bool | None = None,
        margin: int = 0,
        on_zoom: Callable[[int], Any] | None = None,
        on_resize: Callable[[], Any] | None = None,
        chrome: Callable[[int], tuple[list[str], list[str]]] | None = None,
        placeholder: str = "",
        finish_style: Callable[[str, int], str] | None = None,
        geometry: Callable[[], tuple[int, int] | None] | None = None,
        on_grow: Callable[[int], Any] | None = None,
        make_room: Callable[[int], int] | None = None,
        give_room: Callable[[int], int] | None = None,
    ) -> None:
        self.history = history or History()
        self.completer = completer
        self.command_help: Mapping[str, str] = dict(command_help or {})
        # Undo/redo over the entry: (buffer, pos) snapshots. Typing a word
        # is one step (a run of non-space characters, then the space), a
        # kill or a paste is one step; a cursor move is none.
        self._undo: list[tuple[str, int]] = []
        self._redo: list[tuple[str, int]] = []
        self._undo_kind = ""
        # The / menu: which of the matching commands is selected.
        self._menu_index = 0
        self._menu_key: str | None = None
        self._read_key = read_key or windows_key_reader()
        self._write = write or (lambda s: (sys.stdout.write(s), sys.stdout.flush()) and None)
        self._forced_width = width
        self._forced_height = height
        # Left margin the output stream adds after every "\n" and "\r"
        # (ui.install_margin). Rows then start `margin` columns in, so the
        # usable width shrinks by that much and wraps must be explicit
        # newlines — a terminal auto-wrap would start the next row at column 0.
        self.margin = max(0, int(margin or 0))
        self.on_zoom = on_zoom
        # Called when the console window is resized: the caller reprints the
        # transcript at the new width and re-pins the box (repl wires this to
        # ui.redraw_transcript + the status area), then the editor re-anchors.
        self.on_resize = on_resize
        self._last_size: tuple[int, int] | None = None
        # Rows drawn above and below the input while editing (the box and
        # the status line, hexcli.statusbar). Called with the usable width
        # on every render; each row must already fit in it. Not part of the
        # transcript: the finished line is written without them.
        self.chrome = chrome
        # Dim hint shown after the prompt while nothing is typed; never part
        # of the finished line.
        self.placeholder = placeholder
        # Applied to each physical row of the finished line as it is left on
        # screen (row text, usable width) -> styled row; the caller uses it
        # to put a light band behind the user's message.
        self.finish_style = finish_style
        # Where the editor's first row sits in the window (from `geometry`,
        # (cursor row, height)), so a multi-row entry that would run past
        # the bottom can tell the caller how far the window scrolled
        # (`on_grow(rows)`): the caller keeps its own row bookkeeping right.
        # Before scrolling, `make_room(n)` asks the caller to free rows above
        # (blank pad rows under the banner are deleted, so the banner keeps
        # its place; returns how many it freed); `give_room(n)` puts them
        # back when the entry shrinks again.
        self.geometry = geometry
        self.on_grow = on_grow
        self.make_room = make_room
        self.give_room = give_room
        self._borrowed = 0
        self._anchor_row: int | None = None
        self.styled = sys.stdout.isatty() if styled is None else styled
        self.buffer = ""
        self.pos = 0
        self._rendered_rows = 0
        self._cursor_row = 0
        self._last_text: str | None = None
        self._hist_index: int | None = None
        self._hist_prefix = ""
        self._saved_draft = ""

    # -- geometry -----------------------------------------------------------

    @property
    def width(self) -> int:
        if self._forced_width:
            return self._forced_width
        try:
            return max(20, os.get_terminal_size().columns)
        except OSError:
            return 80

    @property
    def height(self) -> int:
        if self._forced_height:
            return self._forced_height
        try:
            return max(4, os.get_terminal_size().lines)
        except OSError:
            return 24

    @property
    def usable(self) -> int:
        """Columns a row can hold inside the margins — the same figure the
        output stream wraps at (ui._Margin.usable), so it never wraps us."""
        return max(10, self.width - 2 * self.margin)

    def _pad(self, visible: int) -> str:
        """See module docstring: kill the exact-multiple wrap ambiguity."""
        w = self.usable
        return " " if visible and visible % w == 0 else ""

    def _rows(self, visible: int) -> int:
        return visible // self.usable + 1

    def _fit(self, text: str, words: bool = False) -> str:
        """With a margin, break rows with explicit newlines (see __init__)."""
        if not self.margin:
            return text
        return (_wrap_words_visible if words else _wrap_visible)(text, self.usable)

    # -- rendering ----------------------------------------------------------

    def _layout(self, prompt: str, chrome: bool = True, pad: bool = True,
                words: bool = False) -> tuple[str, int, int, int]:
        """Return (text_to_write, total_rows, cursor_row, cursor_col).
        `pad=False` skips the deferred-wrap spare row: the finished line
        needs no cursor arithmetic, and a styled spare row would show.
        `words=True` breaks rows at spaces (the finished echo); the cursor
        figures are then meaningless."""
        prompt_lines = prompt.split("\n")
        buf_lines = self.buffer.split("\n")
        above: list[str] = []
        below: list[str] = []
        if chrome and self.chrome is not None:
            above, below = self.chrome(self.usable)

        # Logical lines: chrome rows above; the prompt's leading lines stand
        # alone; its last line is the prefix of the first buffer line; later
        # buffer lines get the continuation prompt; chrome rows below.
        logical: list[tuple[str, int]] = []   # (rendered text, visible width)
        for line in above:
            logical.append((line, visible_len(line)))
        # The / menu sits between the top rule and the input row. The box is
        # pinned to the window's last rows, so rows added BELOW the input
        # pushed the input row and the caret up when the menu appeared; rows
        # above it grow the box upward and the caret stays put.
        menu = self._menu_rows() if chrome else []
        logical.extend(menu)
        for line in prompt_lines[:-1]:
            logical.append((line, visible_len(line)))
        last_prompt = prompt_lines[-1]
        prefixes = [last_prompt] + [self.CONT_PROMPT] * (len(buf_lines) - 1)
        for prefix, line in zip(prefixes, buf_lines):
            logical.append((prefix + line, visible_len(prefix) + len(line)))
        if chrome and self.placeholder and not self.buffer:
            hint = self.placeholder[: max(0, self.usable - visible_len(last_prompt) - 1)]
            styled = f"\033[2m{hint}\033[0m" if self.styled else hint
            logical[-1] = (last_prompt + styled, visible_len(last_prompt) + len(hint))
        ghost = self._ghost() if chrome else ""
        if ghost:
            # The rest of the best slash-command match, dim, after the
            # cursor. It counts toward the row's width so wrapping stays
            # exact; the cursor arithmetic below only sees the real text.
            text, vis = logical[-1]
            styled = f"\033[2m{ghost}\033[0m" if self.styled else ghost
            logical[-1] = (text + styled, vis + len(ghost))
        for line in below:
            logical.append((line, visible_len(line)))

        # Cursor: which buffer line, and how far into it.
        before = self.buffer[:self.pos]
        cur_line = before.count("\n")
        col_in_line = len(before) - (before.rfind("\n") + 1)
        cursor_logical = len(above) + len(menu) + len(prompt_lines) - 1 + cur_line
        cursor_vis = visible_len(prefixes[cur_line]) + col_in_line

        pieces: list[str] = []
        total_rows = 0
        cursor_row = 0
        for i, (text, vis) in enumerate(logical):
            if i == cursor_logical:
                cursor_row = total_rows + cursor_vis // self.usable
            pieces.append(self._fit(text + (self._pad(vis) if pad else ""), words))
            total_rows += self._rows(vis)
        return "\n".join(pieces), total_rows, cursor_row, cursor_vis % self.usable

    def _move_to_anchor(self) -> str:
        """Cursor → column 0 of the first rendered row."""
        out = "\r"
        if self._cursor_row:
            out += f"\033[{self._cursor_row}A"
        return out

    def _read_anchor(self) -> None:
        self._anchor_row = None
        self._borrowed = 0
        if self.geometry is None:
            return
        # The caller's last cursor moves (the box coming down, the pad) are
        # escape sequences with no newline: a line-buffered stdout still
        # holds them, and the console would report the row from before.
        self._write("")
        try:
            geo = self.geometry()
        except Exception:
            geo = None
        if geo is not None:
            self._anchor_row = geo[0]

    def _note_growth(self, total_rows: int) -> None:
        """More rows than fit below the anchor: first take blank rows from
        above (`make_room`, the content shifts up and the banner stays), and
        only then let the window scroll, reporting that distance once. The
        anchor moves up either way."""
        if self._anchor_row is None:
            return
        # The anchor already moved up with every row freed or scrolled so
        # far, so whatever still hangs past the bottom is new.
        overflow = self._anchor_row + total_rows - self.height
        if overflow <= 0:
            return
        made = 0
        if self.make_room is not None:
            try:
                made = max(0, min(overflow, int(self.make_room(overflow))))
            except Exception:
                made = 0
        self._borrowed += made
        self._anchor_row -= made
        rest = overflow - made
        if rest > 0 and self.on_grow is not None:
            self._anchor_row -= rest
            try:
                self.on_grow(rest)
            except Exception:
                pass

    def _note_shrink(self, total_rows: int) -> None:
        """The entry shrank after growth had pushed rows out: give borrowed
        pad rows back (`give_room`, the content shifts down again) and, for
        rows the window scrolled away, move the anchor down over blank rows
        so the box keeps the window's last rows. Writes directly: the old
        rows are cleared first, or the insert would push them (and the
        cursor) past the bottom, where the console clamps it."""
        if self._anchor_row is None or not (0 < total_rows < self._rendered_rows):
            return
        slack = self.height - (self._anchor_row + total_rows)
        if slack <= 0:
            return
        self._write(self._move_to_anchor() + "\033[J")
        self._cursor_row = 0
        given = 0
        if self.give_room is not None and self._borrowed:
            try:
                given = max(0, min(slack, self._borrowed, int(self.give_room(min(slack, self._borrowed)))))
            except Exception:
                given = 0
        self._borrowed -= given
        self._anchor_row += given
        rest = slack - given
        if rest > 0:
            self._write("\n" * rest)
            self._anchor_row += rest

    def render(self, prompt: str, if_changed: bool = False) -> None:
        text, total_rows, cursor_row, cursor_col = self._layout(prompt)
        if if_changed and text == self._last_text:
            return   # an idle tick with nothing new on the status line
        self._last_text = text
        self._note_growth(total_rows)
        self._note_shrink(total_rows)
        out = [self._move_to_anchor(), "\033[J", text]
        # We are now at the end of the last row; walk back to the anchor and
        # down to the cursor. Both legs are computed, so the next redraw's
        # anchor stays exact.
        end_row = total_rows - 1
        out.append("\r")
        if end_row > cursor_row:
            out.append(f"\033[{end_row - cursor_row}A")
        elif cursor_row > end_row:
            out.append(f"\033[{cursor_row - end_row}B")
        if cursor_col:
            out.append(f"\033[{cursor_col}C")
        self._rendered_rows = total_rows
        self._cursor_row = cursor_row
        payload = "".join(out)
        if self.styled:
            # Hide the cursor only for the duration of this redraw (kills the
            # mid-repaint flicker), then show it again at its final position.
            # Hiding it across the whole read() left users with no caret at
            # all while typing.
            payload = "\033[?25l" + payload + "\033[?25h"
        self._write(payload)

    def _finish_render(self, prompt: str) -> None:
        """Leave the finished line on screen (without the chrome) and the
        cursor below it. The line stays where it was typed: the caller keeps
        the conversation anchored above the input, so the echo is already
        in place."""
        text, total_rows, cursor_row, _ = self._layout(prompt, chrome=False, pad=False, words=True)
        if self.finish_style is not None:
            text = "\n".join(self.finish_style(row, self.usable) for row in text.split("\n"))
        self._write(self._move_to_anchor() + "\033[J" + text + "\n")
        self._rendered_rows = 0
        self._cursor_row = 0
        self._last_text = None

    # -- editing primitives -------------------------------------------------

    def insert(self, text: str) -> None:
        self.buffer = self.buffer[:self.pos] + text + self.buffer[self.pos:]
        self.pos += len(text)

    def _word_start(self) -> int:
        i = self.pos
        while i > 0 and not _is_word_char(self.buffer[i - 1]):
            i -= 1
        while i > 0 and _is_word_char(self.buffer[i - 1]):
            i -= 1
        return i

    def _word_end(self) -> int:
        i, n = self.pos, len(self.buffer)
        while i < n and not _is_word_char(self.buffer[i]):
            i += 1
        while i < n and _is_word_char(self.buffer[i]):
            i += 1
        return i

    def _line_start(self) -> int:
        return self.buffer.rfind("\n", 0, self.pos) + 1

    def _line_end(self) -> int:
        nl = self.buffer.find("\n", self.pos)
        return len(self.buffer) if nl < 0 else nl

    # -- history navigation -------------------------------------------------

    def _history_move(self, delta: int) -> None:
        entries = self.history.entries
        if not entries:
            return
        if self._hist_index is None:
            if delta > 0:
                return  # already at the draft
            self._saved_draft = self.buffer
            # Prefix search: with text typed, Up walks only matching entries —
            # the single most useful history behaviour there is.
            self._hist_prefix = self.buffer[:self.pos]
            self._hist_index = len(entries)

        idx = self._hist_index
        step = -1 if delta < 0 else 1
        while True:
            idx += step
            if idx < 0:
                return
            if idx >= len(entries):
                self._hist_index = None
                self.buffer = self._saved_draft
                self.pos = len(self.buffer)
                return
            if not self._hist_prefix or entries[idx].startswith(self._hist_prefix):
                break
        self._hist_index = idx
        self.buffer = entries[idx]
        self.pos = len(self.buffer)

    # -- completion ---------------------------------------------------------

    def _ghost(self) -> str:
        """The rest of the best slash-command match while a command name is
        being typed at the end of the line: "/he" previews "lp". Empty when
        the name is complete, ambiguous beyond a shared prefix is fine (the
        first match in command order wins, Tab still lists them), and empty
        for anything that is not a bare command word, so paths and
        arguments never trigger a filesystem walk on every keystroke."""
        buf = self.buffer
        if (self.completer is None or self.pos != len(buf) or not buf.startswith("/")
                or any(ch.isspace() for ch in buf)):
            return ""
        try:
            candidates = self.completer(buf)
        except Exception:  # noqa: BLE001 — a preview must never break typing
            return ""
        word = buf.lower()
        if any(c.lower() == word for c in candidates):
            return ""
        items = self._menu_items()
        if items:
            cand = items[self._menu_index]
            return cand[len(buf):] if cand.lower().startswith(word) and len(cand) > len(buf) else ""
        for cand in candidates:
            if cand.lower().startswith(word) and len(cand) > len(buf):
                return cand[len(buf):]
        return ""

    MENU_ROWS = 8

    def _menu_items(self) -> list[str]:
        """The slash commands matching a bare /word at the end of the line,
        in command order; the menu the editor draws under the input row.
        The selection index survives while the list is the same and resets
        when typing changes it."""
        buf = self.buffer
        if (self.completer is None or self.pos != len(buf) or not buf.startswith("/")
                or any(ch.isspace() for ch in buf)):
            self._menu_key = None
            return []
        try:
            items = [c for c in self.completer(buf) if c.startswith("/")]
        except Exception:  # noqa: BLE001
            items = []
        key = "\0".join(items)
        if key != self._menu_key:
            self._menu_key = key
            self._menu_index = 0
        if self._menu_index >= len(items):
            self._menu_index = 0
        return items

    def _menu_rows(self) -> list[tuple[str, int]]:
        """(rendered row, visible width) per menu line, clipped to the width."""
        items = self._menu_items()
        if not items:
            return []
        first = max(0, min(self._menu_index - self.MENU_ROWS + 1, len(items) - self.MENU_ROWS))
        first = max(0, min(first, self._menu_index))
        shown = items[first:first + self.MENU_ROWS]
        name_w = max(len(c) for c in shown)
        rows: list[tuple[str, int]] = []
        for n, cand in enumerate(shown, first):
            desc = self.command_help.get(cand, "custom command" if cand not in self.command_help and cand in items else "")
            avail = max(0, self.usable - 4 - name_w - 2)
            desc = desc[:avail]
            plain = f"  {'▸' if n == self._menu_index else ' '} {cand.ljust(name_w)}  {desc}".rstrip()
            if self.styled and n == self._menu_index:
                text = f"\033[1m{plain}\033[0m"
            elif self.styled:
                text = f"\033[2m{plain}\033[0m"
            else:
                text = plain
            rows.append((text, visible_len(plain)))
        if len(items) > len(shown):
            more = f"    … {len(items) - len(shown)} more"
            rows.append((f"\033[2m{more}\033[0m" if self.styled else more, len(more)))
        return rows

    def _complete(self, prompt: str) -> None:
        if self.completer is None:
            return
        left = self.buffer[:self.pos]
        try:
            candidates = self.completer(left)
        except Exception:
            return
        if not candidates:
            return
        word = "" if left.endswith((" ", "\t")) else left.split()[-1] if left.split() else ""
        # A path fragment's completions are full path strings, so replace the
        # whole fragment rather than appending to it.
        if len(candidates) == 1:
            replacement = candidates[0]
            suffix = "" if replacement.endswith(os.sep) else " "
            self.buffer = left[:len(left) - len(word)] + replacement + suffix + self.buffer[self.pos:]
            self.pos = len(left) - len(word) + len(replacement) + len(suffix)
            return
        shared = common_prefix(candidates)
        if len(shared) > len(word):
            self.buffer = left[:len(left) - len(word)] + shared + self.buffer[self.pos:]
            self.pos = len(left) - len(word) + len(shared)
            return
        self._show_candidates(candidates, prompt)

    def _show_candidates(self, candidates: Sequence[str], prompt: str) -> None:
        shown = list(candidates[:40])
        width = max((len(c) for c in shown), default=0) + 2
        per_row = max(1, self.width // width)
        lines = []
        for i in range(0, len(shown), per_row):
            lines.append("".join(c.ljust(width) for c in shown[i:i + per_row]).rstrip())
        if len(candidates) > len(shown):
            lines.append(f"... and {len(candidates) - len(shown)} more")
        self._write(self._move_to_anchor() + "\033[J" + "\n".join(lines) + "\n")
        self._cursor_row = 0
        self.render(prompt)

    # -- main loop ----------------------------------------------------------

    def read(self, prompt: str = "> ") -> str:
        """Read one logical input. Raises KeyboardInterrupt / EOFError like
        ``input()`` does, so callers keep their existing handlers."""
        self.buffer, self.pos = "", 0
        self._hist_index, self._hist_prefix, self._saved_draft = None, "", ""
        self._undo, self._redo, self._undo_kind = [], [], ""
        self._menu_index, self._menu_key = 0, None
        self._rendered_rows, self._cursor_row = 0, 0
        self._last_text = None
        self._last_size = (self.usable, self.height)
        self._read_anchor()
        try:
            self.render(prompt)
            while True:
                key = self._read_key()
                if key == "":
                    continue
                if key == RESIZE:
                    self._handle_resize(prompt)
                    continue
                if key == IDLE:
                    # A resize event can be missed (WT sends it late, or the
                    # peek dropped it); catch it by size comparison too.
                    if (self.usable, self.height) != self._last_size:
                        self._handle_resize(prompt)
                    else:
                        self.render(prompt, if_changed=True)
                    continue
                result = self._handle(key, prompt)
                if result is not None:
                    self._finish_render(prompt)
                    self.history.add(result)
                    return result
                self.render(prompt)
        except (KeyboardInterrupt, EOFError):
            # Ctrl+C / Ctrl+D: keep what was typed on screen, drop the
            # chrome, and leave the cursor on a fresh row like a finished
            # line would; the caller's handler then prints as it always did.
            self._finish_render(prompt)
            raise
        finally:
            if self.styled:
                self._write("\033[?25h")

    def _handle_resize(self, prompt: str) -> None:
        """Recover the display after the window was resized, touching only
        our own rows: the transcript above stays exactly as the terminal
        reflowed it.

        The terminal re-wraps every row we wrote at the old width. The cursor
        is still on the input row (terminals keep it on its cell), so the
        number of rows now sitting between the top of the box and the cursor
        is the sum, over the rows we wrote before the cursor row, of how many
        rows each occupies at the new width, plus the cursor's own wrap
        offset. Walk up that far, clear to the end of the screen (everything
        below the box top is ours), let the caller re-pin the box, and render
        at the new width.
        """
        old_usable, _old_height = self._last_size or (self.usable, self.height)
        m = self.margin
        saved_width = self._forced_width
        self._forced_width = old_usable + 2 * m
        try:
            text, _rows, cursor_row, cursor_col = self._layout(prompt)
        finally:
            self._forced_width = saved_width
        new_width = max(1, self.usable + 2 * m)

        def occupied(row: str) -> int:
            cells = m + visible_len(row)
            return max(1, -(-cells // new_width))

        up = sum(occupied(r) for r in text.split("\n")[:cursor_row]) + (m + cursor_col) // new_width
        self._write("\r" + (f"\033[{up}A" if up else "") + "\033[J")
        self._cursor_row = 0
        self._rendered_rows = 0
        self._last_text = None
        if self.on_resize is not None:
            try:
                self.on_resize()
            except Exception:
                pass
        self._last_size = (self.usable, self.height)
        self._read_anchor()
        self.render(prompt)

    def _handle(self, key: str, prompt: str) -> str | None:
        """Apply one key. Returns the finished line, or None to keep editing.
        Every change to the text lands on the undo stack; a run of typed
        characters up to a space is one step."""
        if key == UNDO:
            if self._undo:
                self._redo.append((self.buffer, self.pos))
                self.buffer, self.pos = self._undo.pop()
            self._undo_kind = ""
            return None
        if key == REDO:
            if self._redo:
                self._undo.append((self.buffer, self.pos))
                self.buffer, self.pos = self._redo.pop()
            self._undo_kind = ""
            return None
        before = (self.buffer, self.pos)
        result = self._handle_key(key, prompt)
        if self.buffer != before[0]:
            if key == BACKSPACE:
                kind = "backspace"
            elif len(key) == 1 and key.isprintable() and not key.isspace():
                kind = "type"
            else:
                kind = ""
            if not (kind and kind == self._undo_kind):
                self._undo.append(before)
                del self._undo[:-200]
            self._undo_kind = kind
            self._redo.clear()
        elif key not in (LEFT, RIGHT, HOME, END, WORD_LEFT, WORD_RIGHT, BUFFER_START, BUFFER_END, IDLE):
            self._undo_kind = ""
        return result

    def _handle_key(self, key: str, prompt: str) -> str | None:
        buf = self.buffer

        # The / menu: Up/Down pick, Tab takes the pick, Enter runs it.
        menu = self._menu_items() if key in (UP, DOWN, TAB, ENTER) else []
        if menu and key in (UP, DOWN) and len(menu) > 1:
            self._menu_index = (self._menu_index + (-1 if key == UP else 1)) % len(menu)
            return None
        if menu and key == TAB:
            self.buffer = menu[self._menu_index] + " "
            self.pos = len(self.buffer)
            return None
        if menu and key == ENTER and buf.lower() != menu[self._menu_index].lower():
            self.buffer = menu[self._menu_index]
            self.pos = len(self.buffer)
            buf = self.buffer

        if key == ENTER:
            # A trailing backslash is an explicit "keep going" — the one way to
            # get a multi-line entry without pasting. It must be preceded by
            # whitespace: on Windows every completed directory ends in "\", and
            # treating that as a continuation made Tab-completing a folder and
            # pressing Enter do nothing at all.
            if buf.endswith("\\") and (len(buf) == 1 or buf[-2] in " \t"):
                self.buffer = buf[:-1] + "\n"
                self.pos = len(self.buffer)
                return None
            return buf
        if key == NEWLINE:
            self.insert("\n")
            return None
        if key == INTERRUPT:
            raise KeyboardInterrupt
        if key in (EOF_KEY, EXHAUSTED):
            if buf:
                return buf if key == EXHAUSTED else None
            raise EOFError
        if key == TAB:
            self._complete(prompt)
            return None
        if key == BACKSPACE:
            if self.pos:
                self.buffer = buf[:self.pos - 1] + buf[self.pos:]
                self.pos -= 1
            return None
        if key == DELETE:
            self.buffer = buf[:self.pos] + buf[self.pos + 1:]
            return None
        if key == LEFT:
            self.pos = max(0, self.pos - 1)
            return None
        if key == RIGHT:
            if self.pos == len(buf):
                ghost = self._ghost()
                if ghost:
                    # Accept the preview; the space means "now the argument",
                    # as a Tab completion does.
                    self.buffer = buf + ghost + " "
                    self.pos = len(self.buffer)
                    return None
            self.pos = min(len(buf), self.pos + 1)
            return None
        if key == WORD_LEFT:
            self.pos = self._word_start()
            return None
        if key == WORD_RIGHT:
            self.pos = self._word_end()
            return None
        if key == HOME:
            self.pos = self._line_start()
            return None
        if key == END:
            self.pos = self._line_end()
            return None
        if key == KILL_WORD:
            start = self._word_start()
            self.buffer = buf[:start] + buf[self.pos:]
            self.pos = start
            return None
        if key == KILL_WORD_FORWARD:
            self.buffer = buf[:self.pos] + buf[self._word_end():]
            return None
        if key == BUFFER_START:
            self.pos = 0
            return None
        if key == BUFFER_END:
            self.pos = len(buf)
            return None
        if key == KILL_TO_START:
            start = self._line_start()
            self.buffer = buf[:start] + buf[self.pos:]
            self.pos = start
            return None
        if key == KILL_LINE:
            self.buffer = buf[:self.pos] + buf[self._line_end():]
            return None
        if key in (UP, DOWN):
            self._history_move(-1 if key == UP else 1)
            return None
        if key == CLEAR_SCREEN:
            self._write("\033[2J\033[H")
            self._cursor_row = 0
            self._rendered_rows = 0
            if self.on_resize is not None:
                # The caller re-pins the box (and forgets its old pad rows,
                # which the clear just wiped) exactly as after a resize.
                try:
                    self.on_resize()
                except Exception:
                    pass
            elif self.chrome is not None:
                # Keep the box on the window's last rows after the clear.
                rows = self._layout(prompt)[1]
                self._write("\n" * max(0, self.height - rows))
            self._read_anchor()
            return None
        if key == ESCAPE:
            self.buffer, self.pos = "", 0
            self._hist_index = None
            return None
        if key in (ZOOM_IN, ZOOM_OUT):
            if self.on_zoom is not None and self.on_zoom(1 if key == ZOOM_IN else -1):
                # The handler redrew the screen: the prompt is gone and the
                # cursor sits on a fresh row, so the next render starts there.
                self._cursor_row = 0
                self._rendered_rows = 0
            return None
        if key.startswith(PASTE):
            self.insert(key[len(PASTE):])
            return None
        if len(key) == 1 and (key.isprintable() or key == " "):
            self.insert(key)
        return None


# ── integration helper ──────────────────────────────────────────────────────

def make_reader(
    config: dict[str, Any],
    commands: Sequence[str],
    config_keys: Callable[[], Iterable[str]] | None = None,
    command_help: Mapping[str, str] | None = None,
    on_zoom: Callable[[int], Any] | None = None,
    on_resize: Callable[[], Any] | None = None,
    chrome: Callable[[int], tuple[list[str], list[str]]] | None = None,
    placeholder: str = "",
    write: Callable[[str], None] | None = None,
    finish_style: Callable[[str, int], str] | None = None,
    geometry: Callable[[], tuple[int, int] | None] | None = None,
    on_grow: Callable[[int], Any] | None = None,
    make_room: Callable[[int], int] | None = None,
    give_room: Callable[[int], int] | None = None,
) -> Callable[[str], str] | None:
    """Build the REPL's input function, or None if a rich line is unavailable.

    Callers fall back to ``input()`` on None, so a non-tty (piped stdin, CI,
    ``--raw``) keeps working exactly as before. ``on_zoom`` receives +1 / -1
    for Ctrl+Plus / Ctrl+Minus; the margin follows config["side_padding"],
    the same value the REPL hands ui.install_margin; ``chrome`` is the
    status bar's rows above and below the input (hexcli.statusbar).
    """
    if not bool(config.get("rich_input", True)):
        return None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        import msvcrt  # noqa: F401
    except ImportError:
        return None

    path_text = str(config.get("input_history_file", "") or "")
    path = Path(path_text).expanduser() if path_text else \
        paths.data_dir(create=False) / "input_history"
    editor = LineEditor(
        history=History(path, int(config.get("input_history_limit", 500))),
        completer=default_completer(commands, config_keys),
        command_help=command_help,
        margin=int(config.get("side_padding", 0) or 0),
        on_zoom=on_zoom,
        on_resize=on_resize,
        chrome=chrome,
        placeholder=placeholder,
        write=write,
        finish_style=finish_style,
        geometry=geometry,
        on_grow=on_grow,
        make_room=make_room,
        give_room=give_room,
    )
    return editor.read
