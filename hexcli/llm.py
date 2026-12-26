#!/usr/bin/env python3
"""hexcli.llm — model transport: streaming, non-streaming, the mock backend,
and the token estimator. Lifted out of agent.py.

call_llm is the single entry point the loop uses; agent.py re-binds it (and
everything else here), so patching sa.call_llm still intercepts every model
call in the loop and in compaction.

Two things deliberately resolve through the agent hub at call time rather
than locally:
  * _CURRENT_SESSION_ID — run_autopilot owns it, and npurun uses it to detect
    continuation turns and skip a dialog reset. Reading a module-local copy
    here would silently break that (and the tests that patch it).
  * the cancellation primitives, via agent's re-bound names, so the eval
    runner's silencers apply.

_MOCK_RESPONSE_QUEUE is mutated in place (never rebound), so agent's alias
stays live for the suites that assert on queue depth.

Split stage 7 (docs/V2X_ROADMAP.md, "The Split"). Bodies moved verbatim
apart from the two hub lookups.
"""
from __future__ import annotations

import contextlib
import json
import queue
import sys
import threading
import time
import urllib.error
from typing import Any

from hexcli import geniex, memory, ui
from hexcli.http_client import http_json_request
from hexcli.ui import C


def _agent():
    from hexcli import agent
    return agent


# The server holds one inference slot and answers 429 + Retry-After while it
# is busy — including the end-of-turn prewarm, which rebuilds a long KV cache
# for ~20 s. The streaming paths open their own connection (see
# _ollama_stream_chat), so they must wait that out here the way
# http_client._http_request does for the keep-alive pool; before this a query
# typed during the prewarm failed outright with "HTTP Error 429".
_BUSY_WAIT_MAX_S = 25.0


def _urlopen_wait_busy(req: Any, timeout_s: int) -> Any:
    import urllib.request
    deadline = time.monotonic() + _BUSY_WAIT_MAX_S
    while True:
        try:
            return urllib.request.urlopen(req, timeout=timeout_s)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or time.monotonic() >= deadline:
                raise
            try:
                delay = float(exc.headers.get("Retry-After") or 1.0)
            except ValueError:
                delay = 1.0
            time.sleep(min(max(delay, 0.2), 3.0))


def __getattr__(name: str) -> Any:
    """Fall back to the agent module for the handful of names this layer
    borrows (Spinner, CancelMonitor, _agent().UserCancelled, DEBUG, ...), so the eval
    runner's patches on hexcli.agent are honoured at call time."""
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(_agent(), name)


_MOCK_RESPONSE_QUEUE: list[str] = []


def set_mock_responses(responses: list[str]) -> None:
    """Load scripted LLM responses. Each call to call_llm pops the next entry.

    Fixture entries are raw strings — identical to what a real LLM would return
    (JSON action objects, finish messages, plain text, etc.).
    """
    _MOCK_RESPONSE_QUEUE[:] = responses


def _pop_mock_response() -> tuple[str, int]:
    """Return (response_text, eval_count); falls back to a finish action."""
    if _MOCK_RESPONSE_QUEUE:
        return (_MOCK_RESPONSE_QUEUE.pop(0), 0)
    return ('{"action":"finish","message":"Mock queue exhausted."}', 0)


class _TokenEstimator:
    """Data-driven replacement for the blanket chars/4 token estimate.

    Every live completion returns an exact token count (the fork emits one
    Genie chunk per generated token), and the text length is known locally —
    so the real chars-per-token ratio of THIS model on THIS workload is
    observable for free. The estimate feeds the context budget, where assuming
    4 chars/token while code-heavy turns actually run ~3.3 means firing
    compaction PAST the ~2,600-token degradation cliff — the v1.7 calibration
    bug one layer down.

    EMA over completions, clamped so one garbage usage report cannot poison
    the budget. Starts at 4.0, which is byte-for-byte the old behaviour until
    real observations arrive. A lower ratio means a HIGHER token estimate and
    therefore earlier compaction — the safe direction.
    """

    def __init__(self) -> None:
        self.ratio = 4.0
        self.observations = 0

    def observe(self, chars: int, tokens: int) -> None:
        if tokens < 20 or chars < 40:
            return  # too small to carry signal
        sample = chars / tokens
        if not 1.5 <= sample <= 8.0:
            return  # implausible; likely a broken usage report
        self.ratio = min(4.5, max(2.5, 0.9 * self.ratio + 0.1 * sample))
        self.observations += 1

    def estimate(self, text_len: int) -> int:
        return int(text_len / self.ratio)


_TOKEN_ESTIMATOR = _TokenEstimator()


def _clear_progress_row() -> None:
    """Wipe the "label... N tokens" row. Only on a terminal: a pipe or a
    log never got the row, and the erase would land in the capture."""
    try:
        if not sys.stderr.isatty():
            return
    except Exception:  # noqa: BLE001
        return
    sys.stderr.write("\r\033[K")
    sys.stderr.flush()


def estimate_tokens(text: str) -> int:
    """Estimated token count of `text` for budget decisions."""
    return _TOKEN_ESTIMATOR.estimate(len(text))


def _ollama_stream_chat(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    token_key: str,
    label: str = "thinking",
    json_format: bool = False,
) -> tuple[str, int]:
    """Stream from Ollama /api/chat. Returns (content, eval_count)."""
    host = config["ollama"]["host"].rstrip("/")
    url = f"{host}/api/chat"
    payload: dict[str, Any] = {
        "model": config["model"],
        "messages": messages,
        "stream": True,
        "options": {
            "temperature": config["temperature"],
            "num_predict": int(config.get(token_key, 2048)),
        },
    }
    if json_format:
        payload["format"] = "json"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")

    line_q: queue.Queue[bytes | None] = queue.Queue()
    err_box: dict[str, BaseException] = {}

    def read_lines(resp: Any) -> None:
        try:
            for raw in resp:
                line_q.put(raw)
        except BaseException as exc:  # noqa: BLE001
            err_box["value"] = exc
        finally:
            line_q.put(None)

    parts: list[str] = []
    eval_count = 0
    tok = 0

    # A dedicated connection per call, not the shared keep-alive pool used by
    # the non-streaming helpers below: the response body here is read by a
    # background thread and can be abandoned mid-stream (cancel, or the
    # "done" line arriving before the socket reaches EOF), which would leave
    # a shared connection in an indeterminate state for the next reuse.
    try:
        with _urlopen_wait_busy(req, int(config["timeout_seconds"])) as resp:
            reader = threading.Thread(target=read_lines, args=(resp,), daemon=True)
            with _agent().CancelMonitor() as monitor:
                reader.start()
                while True:
                    if monitor.cancelled.is_set():
                        raise _agent().UserCancelled()
                    try:
                        raw = line_q.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if raw is None:
                        break
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    chunk = (data.get("message") or {}).get("content", "")
                    if chunk:
                        parts.append(chunk)
                        tok += 1
                        if ui._live_area() is None and sys.stderr.isatty():   # the bar shows progress; a pipe gets none
                            sys.stderr.write(
                                f"\r{C.DIM}  {label}... {tok} tokens{C.RESET}"
                            )
                            sys.stderr.flush()
                    if data.get("done"):
                        eval_count = data.get("eval_count", tok)

        if "value" in err_box:
            exc = err_box["value"]
            if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
                sys.stderr.write(f"\r{C.YELLOW}  Stream dropped; retrying.{C.RESET}          \n")
                sys.stderr.flush()
                return ollama_chat_non_stream(config, messages, token_key, json_format=json_format), 0
            raise exc

        return "".join(parts), eval_count
    finally:
        _clear_progress_row()


def ollama_chat_non_stream(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    token_key: str,
    json_format: bool = False,
) -> str:
    host = config["ollama"]["host"].rstrip("/")
    payload: dict[str, Any] = {
        "model": config["model"],
        "messages": messages,
        "stream": False,
        "options": {
            "temperature": config["temperature"],
            "num_predict": int(config.get(token_key, 2048)),
        },
    }
    if json_format:
        payload["format"] = "json"
    resp = http_json_request(f"{host}/api/chat", payload, {}, int(config["timeout_seconds"]))
    return str((resp.get("message") or {}).get("content", "")).strip()


def openai_chat(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    token_key: str,
    json_format: bool = False,
) -> str:
    base_url = config["openai_compatible"]["base_url"].rstrip("/")
    api_key = config["openai_compatible"].get("api_key", "local")
    payload: dict[str, Any] = {
        "model": config["model"],
        "temperature": config["temperature"],
        "max_tokens": int(config.get(token_key, 2048)),
        "messages": messages,
        "stop": ["<|im_end|>", "<|im_start|>"],
    }
    if json_format:
        payload["response_format"] = {"type": "json_object"}
    if _agent()._CURRENT_SESSION_ID is not None:
        payload["session_id"] = _agent()._CURRENT_SESSION_ID
    if config.get("geniex"):
        payload = geniex.shape(config, payload)
    try:
        resp = http_json_request(
            f"{base_url}/chat/completions", payload,
            {"Authorization": f"Bearer {api_key}"}, int(config["timeout_seconds"])
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 400 and (less := geniex.smaller(config, messages)):
            return openai_chat(less, messages, token_key, json_format=json_format)
        raise
    choices = resp.get("choices") or []
    if not choices:
        # A 200 with no choices is the server's request watchdog ending a
        # stalled request (fork 0.2.3). Hand back an empty reply: the loop
        # retries one of those, which is what it does when the streamed
        # path produces nothing, instead of ending the turn with an error.
        return ""
    global LAST_FINISH_REASON
    LAST_FINISH_REASON = str(choices[0].get("finish_reason") or "")
    # A reply that ran out of tokens while thinking has "content": null.
    message = choices[0].get("message") or {}
    reply = str(message.get("content") or "").strip()
    if config.get("geniex"):
        geniex.remember(reply, str(message.get("reasoning_content") or ""))
    return reply


def _openai_stream_chat(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    token_key: str,
    label: str = "thinking",
    json_format: bool = False,
) -> tuple[str, int]:
    """Stream from an OpenAI-compatible SSE endpoint. Returns (content, token_count).

    SSE format (per chunk):  data: {"choices":[{"delta":{"content":"..."},...}]}
    Terminator:              data: [DONE]
    """
    base_url = config["openai_compatible"]["base_url"].rstrip("/")
    api_key = config["openai_compatible"].get("api_key", "local")
    url = f"{base_url}/chat/completions"

    payload: dict[str, Any] = {
        "model": config["model"],
        "temperature": config["temperature"],
        "max_tokens": int(config.get(token_key, 2048)),
        "messages": messages,
        "stream": True,
        "stop": ["<|im_end|>", "<|im_start|>"],
    }
    if json_format:
        payload["response_format"] = {"type": "json_object"}
    if _agent()._CURRENT_SESSION_ID is not None:
        payload["session_id"] = _agent()._CURRENT_SESSION_ID
    if config.get("geniex"):
        payload = geniex.shape(config, payload)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")

    line_q: queue.Queue[bytes | None] = queue.Queue()
    err_box: dict[str, BaseException] = {}

    def read_lines(resp: Any) -> None:
        try:
            for raw in resp:
                line_q.put(raw)
        except BaseException as exc:  # noqa: BLE001
            err_box["value"] = exc
        finally:
            line_q.put(None)

    global LAST_FINISH_REASON
    parts: list[str] = []
    thinking: list[str] = []
    thinks = bool((config.get("geniex") or {}).get("think"))
    endless = False
    dropped: BaseException | None = None
    tok = 0
    renderer = _make_live_renderer(config, label) if config.get("use_streaming", True) else None

    # Dedicated per-call connection — see _ollama_stream_chat for why the
    # shared keep-alive pool isn't used here.
    try:
        with _urlopen_wait_busy(req, int(config["timeout_seconds"])) as resp:
            reader = threading.Thread(target=read_lines, args=(resp,), daemon=True)
            with _agent().CancelMonitor() as monitor:
                reader.start()
                while True:
                    if monitor.cancelled.is_set():
                        raise _agent().UserCancelled()
                    try:
                        raw = line_q.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if raw is None:
                        # Only now: closing the stream ourselves can raise in the reader too.
                        dropped = err_box.get("value")
                        if config.get("geniex") and dropped is None and not LAST_FINISH_REASON:
                            dropped = ConnectionResetError("the reply ended in the middle")
                        break
                    line = raw.strip()
                    if not line:
                        continue
                    # The space after "data:" is optional: npurun sends it, GenieX does not.
                    text = line.decode("utf-8", errors="replace")
                    if not text.startswith("data:"):
                        continue
                    text = text[5:].strip()
                    if text == "[DONE]":
                        break
                    try:
                        data = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    LAST_FINISH_REASON = str(choices[0].get("finish_reason") or LAST_FINISH_REASON)
                    if thought := (choices[0].get("delta") or {}).get("reasoning_content"):
                        thinking.append(thought)
                        if thinks and not parts and len(thinking) > geniex.THINK_ROOM:
                            endless = True
                            break
                    delta = (choices[0].get("delta") or {}).get("content", "")
                    if delta:
                        parts.append(delta)
                        tok += 1
                        if renderer is not None:
                            renderer.feed(delta)
                        elif ui._live_area() is None and sys.stderr.isatty():
                            sys.stderr.write(
                                f"\r{C.DIM}  {label}... {tok} tokens{C.RESET}"
                            )
                            sys.stderr.flush()

        if dropped is not None:
            if isinstance(dropped, (ConnectionResetError, ConnectionAbortedError)):
                sys.stderr.write(f"\r{C.YELLOW}  Stream dropped; retrying.{C.RESET}          \n")
                sys.stderr.flush()
                if thinks:      # still a stream, so Esc works and nothing can run away
                    config = {**config, "geniex": {**config["geniex"], "think": False}}
                    return _openai_stream_chat(config, messages, token_key, label=label, json_format=json_format)
                return openai_chat(config, messages, token_key, json_format=json_format), 0
            raise dropped

        if endless:     # it would go on until the window is full, minutes later
            config = {**config, "geniex": {**config["geniex"], "think": False}}
            return _openai_stream_chat(config, messages, token_key, label=label, json_format=json_format)
        if renderer is not None:
            renderer.finish()
        if config.get("geniex"):
            geniex.remember("".join(parts), "".join(thinking))
        return "".join(parts), tok
    except urllib.error.HTTPError as exc:
        if exc.code == 400 and (less := geniex.smaller(config, messages)):
            return _openai_stream_chat(less, messages, token_key, label=label, json_format=json_format)
        raise
    finally:
        if renderer is not None:
            _end_live_render(renderer)
        else:
            _clear_progress_row()


def _status_activity(label: str) -> Any:
    """The streaming paths never had a spinner: their progress was the
    text itself, and a spinner would fight it for the same row. With the
    status bar up the spinner lives in the status line instead, so it can
    run alongside the stream and show the step while nothing has arrived
    yet. Without the bar this is a no-op, exactly as before."""
    if ui._live_area() is None:
        return contextlib.nullcontext()
    return _agent().Spinner(label)


def _make_live_renderer(config: dict[str, Any], label: str) -> Any:
    """Renderer that prints the answer as it arrives, or None when live
    rendering is off / inappropriate (evals, delegate sub-loops, compaction).

    v1.7 showed only a token counter, so a 20-90s answer looked like a hang
    (review finding W6). The renderer streams the finish message's TEXT and
    announces tool intent early, without ever showing raw JSON.
    """
    if not config.get("live_streaming", True):
        return None
    if _agent()._in_delegate or label in ("compacting", "summarising"):
        return None
    if not sys.stderr.isatty():
        return None  # eval/CI capture: keep logs clean

    from .markdown_stream import MarkdownStream
    from .stream_render import StreamRenderer

    state = {"started": False}
    markdown = MarkdownStream()   # headings, bullets, bold, code spans and fences, live

    def emit(text: str) -> None:
        if not state["started"]:
            _clear_progress_row()
            state["started"] = True
            # The answer is now arriving, not being thought about: relabel the
            # status line (the spinner started by _status_activity keeps ticking).
            live = ui.LIVE_AREA
            if live is not None and live.enabled:
                live.set_activity("responding")
            # One blank line between whatever came before (the question, a
            # tool card) and the answer. A pipe gets the answer alone.
            if sys.stdout.isatty():
                sys.stdout.write("\n")
        sys.stdout.write(markdown.feed(text))
        sys.stdout.flush()

    def on_tool(name: str) -> None:
        live = ui.LIVE_AREA
        if live is not None and live.enabled:
            live.set_activity(f"▸ {name}")   # in the status line, not on the transcript
            return
        sys.stderr.write(f"\r{C.DIM}  ▸ {name}{C.RESET}" + " " * 20)
        sys.stderr.flush()

    r = StreamRenderer(emit, on_tool)
    r._live_started = state  # type: ignore[attr-defined]
    r._markdown = markdown  # type: ignore[attr-defined]
    return r


def _end_live_render(renderer: Any) -> None:
    global _LAST_STREAMED_TEXT
    started = getattr(renderer, "_live_started", {}).get("started", False)
    _LAST_STREAMED_TEXT = getattr(renderer, "text_emitted", "") if started else ""
    if started:
        markdown = getattr(renderer, "_markdown", None)
        tail = markdown.finish() if markdown is not None else ""
        sys.stdout.write(tail + "\n")
        sys.stdout.flush()
    else:
        _clear_progress_row()


# What the most recent model call streamed to the screen. Reset at the start
# of every call_llm, so after a turn it holds the FINAL call's text (or "" if
# that call did not stream: mock backend, non-tty, delegate, a dropped-stream
# retry). The REPL uses it to skip the "Result" box when the answer is
# already on screen word for word.
_LAST_STREAMED_TEXT = ""

# finish_reason of the most recent non-streamed reply ("" otherwise). The eval
# runner records it per call: a "length" reply leaves Rewind's cache stale.
LAST_FINISH_REASON = ""


def last_streamed_matches(message: str) -> bool:
    """True when `message` is what the final model call already streamed,
    ignoring whitespace differences (the parser trims the message; the
    margin layer reflows it)."""
    streamed = " ".join(_LAST_STREAMED_TEXT.split())
    return bool(streamed) and streamed == " ".join(message.split())


def ollama_generate_with_system(config: dict[str, Any], system: str, prompt: str) -> str:
    host = config["ollama"]["host"].rstrip("/")
    payload: dict[str, Any] = {
        "model": config["model"],
        "system": system,
        "prompt": prompt.strip(),
        "stream": False,
        "options": {
            "temperature": config["temperature"],
            "num_predict": int(config.get("max_output_tokens", 512)),
        },
    }
    resp = http_json_request(f"{host}/api/generate", payload, {}, int(config["timeout_seconds"]))
    return str(resp.get("response", "")).strip()


def openai_generate_with_system(config: dict[str, Any], system: str, prompt: str) -> str:
    return openai_chat(
        config,
        [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "max_output_tokens",
    )


def llm_generate(config: dict[str, Any], system: str, prompt: str) -> str:
    if config.get("backend") == "mock":
        return _pop_mock_response()[0]
    if config["backend"] == "ollama":
        return ollama_generate_with_system(config, system, prompt)
    if config["backend"] == "openai":
        return openai_generate_with_system(config, system, prompt)
    raise RuntimeError(f"Unsupported backend: {config['backend']}")


def call_llm(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    token_key: str,
    *,
    label: str = "thinking",
    json_format: bool = False,
) -> tuple[str, int]:
    """Unified LLM call with correct cancellation.

    Streaming path (_ollama_stream_chat) manages its own CancelMonitor; calling
    it through run_cancellable would create two competing monitors on the same
    console input buffer. Non-streaming path uses run_cancellable + Spinner.
    Resets _LAST_STREAMED_TEXT so it only ever describes this call.
    Holds memory._NPU_INFERENCE_LOCK: the NPU runs one inference at a time.
    """
    global _LAST_STREAMED_TEXT, LAST_FINISH_REASON
    _LAST_STREAMED_TEXT = ""
    LAST_FINISH_REASON = ""
    with memory._NPU_INFERENCE_LOCK:
        if config.get("backend") == "mock":
            # Mock fixtures carry no real token counts — never feed the
            # estimator from them.
            return _pop_mock_response()

        if config["backend"] == "ollama" and config.get("use_streaming", True):
            with _status_activity(label):
                text, count = _ollama_stream_chat(
                    config, messages, token_key, label=label, json_format=json_format)
            _TOKEN_ESTIMATOR.observe(len(text), count)
            return text, count

        # GenieX is always read as a stream, so that endless thinking can be stopped.
        if config["backend"] == "openai" and (config.get("use_streaming", True) or config.get("geniex")):
            with _status_activity(label):
                text, count = _openai_stream_chat(
                    config, messages, token_key, label=label, json_format=json_format)
            _TOKEN_ESTIMATOR.observe(len(text), count)
            return text, count

        result_box: dict[str, Any] = {}
        error_box: dict[str, BaseException] = {}

        def _work() -> None:
            try:
                if config["backend"] == "ollama":
                    content = ollama_chat_non_stream(config, messages, token_key, json_format=json_format)
                elif config["backend"] == "openai":
                    content = openai_chat(config, messages, token_key, json_format=json_format)
                else:
                    raise RuntimeError(f"Unsupported backend: {config['backend']}")
                result_box["value"] = (content, 0)
            except BaseException as exc:  # noqa: BLE001
                error_box["value"] = exc

        thread = threading.Thread(target=_work, daemon=True)
        with _agent().CancelMonitor() as monitor, _agent().Spinner(label):
            thread.start()
            while thread.is_alive():
                if monitor.cancelled.is_set():
                    raise _agent().UserCancelled()
                thread.join(0.05)

        if "value" in error_box:
            raise error_box["value"]
        return result_box.get("value", ("", 0))

