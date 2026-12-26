#!/usr/bin/env python3
"""hexcli.parsing — the wire protocol's text side, lifted out of agent.py.

Everything here is pure text/JSON interpretation with no agent state: trim
helpers, the query normalizers, <think>-stripping, and the JSON-action parser
that turns a model response into a dispatchable action. TOOL_NAMES lives here
because it is the action vocabulary this parser interprets; agent.py re-binds
it (and everything else) by name, so `sa.parse_agent_action` and friends keep
working for every existing caller and eval.

Split stage 1 (docs/V2X_ROADMAP.md, "The Split"). Function bodies are moved
verbatim — behavior changes do not belong in split commits.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
from typing import Any

# ruff is an optional hard dependency: if present, lint_code is registered as a
# live tool and injected into the system prompt. If absent, the tool simply does
# not appear — no fallback needed since verify_syntax covers the critical path.
_RUFF: str | None = shutil.which("ruff")

TOOL_NAMES = frozenset({
    "run_command", "read_file", "edit_file", "write_file",
    "append_file", "list_directory", "search_files", "find_files",
    "verify_syntax", "search_memory", "run_code",
    "fetch_url", "batch", "delegate", "search_library",
    *(["lint_code"] if _RUFF else []),
})


# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

def trim_text(text: str, limit: int) -> str:
    """Head-only truncation. Use trim_tool_output for command/tool results."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated to {limit} chars]"


def trim_tool_output(text: str, limit: int) -> str:
    """Head+tail truncation for tool results.

    Command output carries its verdict at the END — exit summaries, stack
    traces, assertion messages. v1.7's head-only trim hid exactly the part
    the model needed to recover from a failure, so keep both ends.
    """
    if len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = max(0, limit - head)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[{omitted} chars omitted]...\n{text[-tail:]}" if tail else trim_text(text, limit)


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def is_help_request(query: str) -> bool:
    normalized = re.sub(r"[?!.,]+", "", normalize_text(query))
    return normalized in {"help", "/help", "what can you do", "what is this", "how do i use this"}


def is_small_talk(query: str) -> bool:
    normalized = re.sub(r"[?!.,]+", "", normalize_text(query))
    return normalized in {"hi", "hello", "hey", "whats up", "what is up", "yo"}


def local_meta_response(query: str, config: dict[str, Any]) -> str | None:
    normalized = re.sub(r"[?!.,]+", "", normalize_text(query))
    model = str(config.get("model", "unknown")).strip() or "unknown"
    backend = str(config.get("backend", "ollama")).strip()
    label = f"{model} via {'Ollama' if backend == 'ollama' else 'local OpenAI-compatible endpoint'}"
    if any(p in normalized for p in ("what model are you", "which model are you", "what llm")):
        return f"Using {label}."
    if normalized in {"who are you", "what are you"}:
        return f"Local coding and system agent powered by {label}."
    return None


def strip_thinking(text: str) -> str:
    """Remove <think>...</think> blocks emitted by reasoning models like deepseek-r1."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_STRAY_QUOTE_MSGS = ("Expecting ',' delimiter", "Expecting ':' delimiter",
                     "Expecting property name")
_MAX_QUOTE_REPAIRS = 64
_DECODER = json.JSONDecoder(strict=False)   # raw newlines inside a written file are fine


def _escaped_at(text: str, i: int) -> bool:
    """Is the character at i preceded by an odd run of backslashes?"""
    n = 0
    while i - 1 - n >= 0 and text[i - 1 - n] == "\\":
        n += 1
    return n % 2 == 1


def _repair_stray_quote(text: str, err: json.JSONDecodeError) -> str | None:
    """Escape the quote that ended a string early. A 4B writing 1.6K of HTML
    inside a JSON string forgets the backslash on a closing attribute quote
    (`onclick=\\"input('7')">`, sixteen times in one reply, 2026-09-13): the
    string closes there and the decoder trips on the next token. The last
    unescaped quote before the error is that closer; escape it and let the
    caller decode again. A truncated string (\"Unterminated string\") is not
    repairable and is left alone."""
    if not any(err.msg.startswith(m) for m in _STRAY_QUOTE_MSGS):
        return None
    q = text.rfind('"', 0, err.pos)
    while q > 0 and _escaped_at(text, q):
        q = text.rfind('"', 0, q)
    if q <= 0:
        return None
    return text[:q] + "\\" + text[q:]


def _close_unfinished_object(text: str, start: int, err: json.JSONDecodeError) -> str | None:
    """The reply ended before its last closing brace(s): `{"action":"write_file",
    "args":{...,"content":"..."}` and then nothing. The decoder reports
    "Expecting ',' delimiter" AT THE END of the text; every string is closed
    and the brace depth is still positive. Appending the missing braces is
    the whole repair. 30 of the 185 undecodable replies on record are this
    shape, all one brace short, four of them in the owner's sessions
    (2026-09-13 and 2026-09-18), and the stray-quote repair below used to
    make them worse: it escaped the content's own closing quote, the decoder
    then said "Unterminated string", and the retry feedback told the model
    to fix its quoting -- which it did by escaping everything twice, and the
    file it then wrote had backslashes in it. None when the error is not at
    the end, a string is still open, or the braces already balance."""
    if err.pos < len(text.rstrip()):
        return None
    depth, in_string, escaped = 0, False, False
    for ch in text[start:]:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    if in_string or depth <= 0:
        return None
    return text.rstrip() + "}" * depth


# Only the reply AS SENT is closed this way. Once a stray-quote repair has
# changed the text, a positive depth at the end can be the repair's own
# doing (a write whose content string was cut off, followed by a second
# object: the repairs walk the quotes back until the text "balances" and
# the close would then glue the two objects into one), and that reply must
# stay a retry -- evals/test_backports.py pins it.


def _loads_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in `text`, decoded from its first brace and
    ignoring whatever follows it (a second batched action, prose). Stray
    quotes inside string values are repaired a bounded number of times."""
    start = text.find("{")
    if start < 0:
        return None
    for attempt in range(_MAX_QUOTE_REPAIRS + 1):
        try:
            parsed, _end = _DECODER.raw_decode(text, start)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError as err:
            fixed = (_close_unfinished_object(text, start, err) if attempt == 0 else None) \
                or _repair_stray_quote(text, err)
            if fixed is None:
                return None
            text = fixed
    return None


def decodes_as_sent(raw_text: str) -> bool:
    """The reply's first object is valid JSON with no repair."""
    text = strip_thinking(raw_text)
    start = text.find("{")
    try:
        return start >= 0 and isinstance(_DECODER.raw_decode(text, start)[0], dict)
    except json.JSONDecodeError:
        return False


def _decode_failure(text: str) -> tuple[json.JSONDecodeError | None, str]:
    """The error that finally blocks decoding the first object in `text`,
    after the same stray-quote repairs `parse_json_object` makes, together
    with the repaired text it was raised against. (None, text) when it
    decodes. Reporting the FIRST error instead would describe a quote the
    repair already fixed."""
    start = text.find("{")
    if start < 0:
        return None, text
    last: json.JSONDecodeError | None = None
    for attempt in range(_MAX_QUOTE_REPAIRS + 1):
        try:
            _DECODER.raw_decode(text, start)
            return None, text
        except json.JSONDecodeError as err:
            last = err
            fixed = (_close_unfinished_object(text, start, err) if attempt == 0 else None) \
                or _repair_stray_quote(text, err)
            if fixed is None:
                return err, text
            text = fixed
    return last, text


def looks_truncated(raw_text: str) -> bool:
    """True when the reply stops mid-string instead of being malformed: the
    model was still writing when its output budget ran out. The decoder
    reports an unterminated string and the braces never close. A write_file
    holding more than ~1,500 characters hits this in a 4K window, and the
    model cannot fix it by re-quoting — it has to send the content in two
    parts (claims-1, 2026-09-14)."""
    text = strip_thinking(raw_text).strip()
    if text.endswith("}"):
        return False
    err, _repaired = _decode_failure(text)
    return err is not None and err.msg.startswith("Unterminated string")


def describe_json_error(raw_text: str) -> str:
    """What is wrong with the first JSON object in a reply, for the retry
    feedback: the decoder's message, the character offset and the text
    around it. Empty when the object decodes."""
    text = strip_thinking(raw_text).strip()
    err, repaired = _decode_failure(text)
    if err is None:
        return ""
    start = max(0, repaired.find("{"))
    lo, hi = max(0, err.pos - 40), min(len(repaired), err.pos + 20)
    return f"{err.msg} at character {err.pos - start}, near: {repaired[lo:hi]!r}"


# {"action":"run_code","args{"path":"a.py"}}: the key's closing quote and
# colon left out, sometimes with a bracket or an equals sign in their place.
# The stray-quote repair then read `args{` as a value and the call went out
# with no arguments ("run_code requires 'path'"). On the unquantized 4B this
# is 3 in 10 run_code calls (2026-12-25); on the NPU bundle, 2 replies in
# 10,000 runs. Anchored to the head of the reply, so file contents that hold
# the same characters are never touched.
_ARGS_KEY_RE = re.compile(r'^(\s*\{\s*"action"\s*:\s*"\w+"\s*,\s*"args)\s*(\(|=)?\s*(?=\{)')


def _repair_args_key(text: str) -> str:
    m = _ARGS_KEY_RE.match(text)
    if not m:
        return text
    rest = text[m.end():]
    if m.group(2) == "(":
        rest = re.sub(r"\)\s*\}\s*$", "}", rest)
    return m.group(1) + '":' + rest


def parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = strip_thinking(raw_text).strip()
    text = _repair_args_key(text)
    if not text:
        return None
    # Direct parse
    parsed = _loads_object(text)
    if parsed is not None:
        return parsed
    # Strip markdown fences
    stripped = re.sub(r"^```[a-zA-Z]*\s*|```\s*$", "", text, flags=re.MULTILINE).strip()
    parsed = _loads_object(stripped)
    if parsed is not None:
        return parsed
    # Nothing decodable from the first brace. Batched actions ({edit}{verify}
    # {run}) are handled above: raw_decode takes the FIRST object and ignores
    # the rest, and the loop drives the next step (measured 2026-07-30: the
    # old greedy match discarded such replies and killed uc1-t4/t5/t6). A
    # broken first object is a malformed reply, never skipped for a later
    # one: on 2026-09-13 the finish behind an unparseable write_file was
    # accepted and the turn claimed a file it had not written. The loop
    # retries with the decoder's complaint (describe_json_error).
    return None


def _loads_python_object(text: str) -> dict[str, Any] | None:
    """A dict the model wrote in Python's spelling rather than JSON's:
    {'action': 'finish', 'message': '...'}. One reply in the owner's 427
    logged replies is this (2026-09-15 17:53 turn 3), and the cost is worse
    than a retry: with no JSON to decode, the prose fallback hands the whole
    literal back as the finish message, so the user reads
    "{'action': 'finish', 'message': ...}" as the answer.

    ast.literal_eval evaluates no calls, names or operators, so this cannot
    run anything; the result is still restricted to JSON-shaped data, and to
    a dict that actually looks like an action, so that a stray Python dict
    inside prose does not become one."""
    start = text.find("{")
    if start < 0 or "'" not in text[start:start + 200]:
        return None
    for end in range(len(text), start, -1):
        if text[end - 1] != "}":
            continue
        try:
            value = ast.literal_eval(text[start:end])
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            continue
        if not isinstance(value, dict) or not _json_shaped(value):
            return None
        if not {"action", "tool", "message"} & set(value):
            return None
        return {str(k): v for k, v in value.items()}
    return None


def _json_shaped(value: Any, depth: int = 0) -> bool:
    """True when `value` holds only what JSON can hold. A tuple or a set is
    the model writing Python, not an action we should act on."""
    if depth > 6:
        return False
    if isinstance(value, (str, int, float, bool)) or value is None:
        return True
    if isinstance(value, list):
        return all(_json_shaped(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _json_shaped(v, depth + 1)
                   for k, v in value.items())
    return False


def _meant_tool(tool: str, args: dict[str, Any]) -> str:
    """The tool the arguments belong to, when the name is a sibling's and the
    call could only fail. Qwen3.5 sends `run_code` with a command line in 5 % of
    benchmark turns; the command still goes through the safety check."""
    if tool == "run_code" and args.get("command") and not args.get("path"):
        return "run_command"
    if tool == "search_files" and args.get("glob") and not args.get("pattern"):
        return "find_files"
    return tool


def parse_agent_action(raw_text: str) -> dict[str, Any]:
    parsed = parse_json_object(raw_text)
    if not isinstance(parsed, dict):
        parsed = _loads_python_object(strip_thinking(raw_text))
    if isinstance(parsed, dict):
        action = str(parsed.get("action", "")).strip().lower()
        args = parsed.get("args")
        args = args if isinstance(args, dict) else {}

        if action in TOOL_NAMES:
            return {"action": "tool", "tool": _meant_tool(action, args), "args": args}
        if action == "tool":
            tool = str(parsed.get("tool", "")).strip()
            return {"action": "tool", "tool": _meant_tool(tool, args), "args": args}
        if action == "finish":
            # Some replies nest the message the way tool arguments are nested.
            message = parsed.get("message") or args.get("message") or ""
            return {"action": "finish", "message": str(message).strip()}

        tool = str(parsed.get("tool", "")).strip()
        if tool in TOOL_NAMES:
            return {"action": "tool", "tool": _meant_tool(tool, args), "args": args}

        message = str(parsed.get("message") or "").strip()
        if message:
            # Valid JSON, but the action name (if any) matched nothing. Tag it
            # so the loop can distinguish "model typo'd a tool name" (worth a
            # retry naming the bad action) from an intended finish.
            return {"action": "finish", "message": message,
                    "fallback": "unknown-action", "bad_action": action}

    # No parseable JSON anywhere: the message is just the raw prose. This is
    # the deliberate direct-answer path for knowledge questions — but the loop
    # retries it when the text shows signs of an ATTEMPTED action (see
    # _looks_like_botched_action), because "prose instead of action" was the
    # uc1-t5/t6 failure mode.
    return {"action": "finish", "message": strip_thinking(raw_text).strip(),
            "fallback": "prose"}


def _looks_like_botched_action(raw_text: str) -> bool:
    """Does an unparseable response look like it TRIED to be an action?

    Braces or code fences mean attempted JSON; a tool name means attempted
    tool use. Pure prose with none of those is accepted as an implicit finish
    — that path is load-bearing for direct answers, so this must stay
    conservative about flagging it.
    """
    text = strip_thinking(raw_text)
    if "{" in text or "```" in text:
        return True
    return any(name in text for name in TOOL_NAMES)
