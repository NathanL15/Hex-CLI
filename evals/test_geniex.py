#!/usr/bin/env python3
"""evals/test_geniex.py: the GenieX runtime: the request, the config, the server's own process.

Offline: a stub HTTP server stands in for GenieX and no model is loaded.

Usage: python evals/test_geniex.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import traceback
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexcli import agent, doctor, geniex, launcher, llm, repl  # noqa: E402


def _msg(role: str, n: int, mark: str = "x") -> dict[str, str]:
    return {"role": role, "content": f"{mark} " * n}


def _config(url: str = "http://127.0.0.1:1/v1", **more) -> dict:
    return {"backend": "openai", "model": "hex/m", "temperature": 0.1, "timeout_seconds": 10, "use_streaming": True,
            "max_output_tokens": 1024, "autopilot_max_output_tokens": 4096, "geniex": {"model": "hex/m"},
            "openai_compatible": {"base_url": url, "api_key": "local"}, **more}


def test_long_conversations_lose_their_oldest_messages() -> None:
    chat = [_msg("system", 2000), _msg("user", 100, "f"), _msg("assistant", 900, "a"), _msg("user", 1300, "b"),
            _msg("assistant", 300, "c"), _msg("user", 50, "z")]
    out = geniex.shape(_config(), {"model": "hex/m", "messages": chat, "max_tokens": 4096})
    assert [m["content"][0] for m in out["messages"]] == ["x", "f", "c", "z"], [m["content"][0] for m in out["messages"]]
    used = sum(map(geniex._tokens, out["messages"]))
    assert used <= geniex.CONTEXT - geniex.OUTPUT_RESERVE and used + out["max_tokens"] < geniex.CONTEXT
    big = geniex.shape(_config(geniex={"context": 8192}), {"model": "hex/m", "messages": chat, "max_tokens": 4096})
    assert len(big["messages"]) == len(chat) and big["max_tokens"] <= 4096
    alone = geniex.shape(_config(), {"model": "hex/m", "messages": [_msg("user", 9000)]})
    assert len(alone["messages"]) == 1 and alone["max_tokens"] >= 300


def test_json_replies_are_asked_for_in_the_system_message() -> None:
    p = {"model": "hex/m", "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}]}
    out = geniex.shape(_config(), {**p, "response_format": {"type": "json_object"}, "session_id": "s", "stream": True})
    assert out["messages"][0]["content"] == f"S\n\n{geniex.JSON_HINT}"
    assert out["enable_think"] is False and out["stream"] is True and out["temperature"] == 0.8
    assert "session_id" not in out and "response_format" not in out
    assert geniex.shape(_config(), p)["messages"][0]["content"] == "S"


def test_thinking_is_a_setting_and_needs_room() -> None:
    short = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    payload = {"model": "m", "messages": short, "max_tokens": 4096}
    assert geniex.shape({"geniex": {}}, payload)["enable_think"] is False
    assert geniex.shape({"geniex": {"think": True}}, payload)["enable_think"] is True
    full = {**payload, "messages": [*short, {"role": "user", "content": "x " * 3200}]}
    assert geniex.shape({"geniex": {"think": True}}, full)["enable_think"] is False


def test_thinking_is_sent_back_within_a_turn_only() -> None:
    first, second = '{"action":"read_file","args":{}}', '{"action":"finish","message":"x"}'
    config, wrap = {"geniex": {"think": True}}, "<tool_response>\nTool output:\nok\n</tool_response>"
    turn = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
            {"role": "assistant", "content": first}, {"role": "user", "content": wrap}]
    with mock.patch.dict(geniex._THOUGHTS, {}, clear=True):
        geniex.remember(first + "\n", "\nlook first\n")
        geniex.remember(second, "")
        sent = geniex.shape(config, {"model": "m", "messages": turn})["messages"]
        assert sent[2]["content"] == f"<think>\nlook first\n</think>\n\n{first}"
        assert geniex.shape({"geniex": {}}, {"model": "m", "messages": turn})["messages"][2]["content"] == first
        later = [*turn, {"role": "assistant", "content": second}, {"role": "user", "content": "next question"}]
        assert geniex.shape(config, {"model": "m", "messages": later})["messages"][2]["content"] == first
        full = [*turn[:3], {"role": "user", "content": wrap + "x " * 2900 + "</tool_response>"}]
        assert geniex.shape(config, {"model": "m", "messages": full})["messages"][2]["content"] == first


def test_the_draft_head_is_used_when_the_config_names_it() -> None:
    p = {"model": "hex/m", "messages": [{"role": "user", "content": "q"}]}
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "head.gguf"
        cfg = _config(geniex={"draft": str(f), "draft_tokens": 2})
        assert "spec_type" not in geniex.shape(cfg, p)       # the file is gone: plain decoding
        f.write_bytes(b"x")
        out = geniex.shape(cfg, p)
        assert (out["spec_type"], out["spec_draft_model"], out["spec_n_max"]) == ("draft-mtp", str(f), 2)


class _Stub(BaseHTTPRequestHandler):
    seen: list[dict] = []
    drop = False            # hang up in the middle of a streamed reply that thinks
    endless = False         # think without end when asked to think
    refuse = 0              # answer 400 to this many requests first
    prefix = b"data:"       # GenieX leaves out the space npurun sends

    def log_message(self, *a) -> None:
        pass

    def do_GET(self) -> None:
        self._send({"data": [{"id": "hex/m:Q4_0"}]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append(body)
        if len(self.seen) <= self.refuse:
            self.send_error(400)
            return
        if body.get("stream"):
            loops = self.endless and body.get("enable_think")
            deltas = [{"reasoning_content": "hm "}] * (3000 if loops else 2)
            deltas += [] if loops else [{"content": "he"}, {"content": "llo"}]
            chunks = [{"choices": [{"delta": d, "finish_reason": None}]} for d in deltas]
            chunks.append({"choices": [{"delta": {}, "finish_reason": "length" if loops else "stop"}]})
            data = b"".join(self.prefix + json.dumps(c).encode() + b"\n\n" for c in chunks) + self.prefix + b"[DONE]\n\n"
            if self.drop and body.get("enable_think"):
                data = self.prefix + b'{"choices": [{"delta": {"content": "{\\"action"}}]}\n\n'
            self._raw(data, "text/event-stream")
        else:
            self._send({"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]})

    def _send(self, obj) -> None:
        self._raw(json.dumps(obj).encode(), "application/json")

    def _raw(self, data: bytes, kind: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        with contextlib.suppress(OSError):      # the reader may have hung up
            self.wfile.write(data)


def _served(fn) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    _Stub.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fn(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def test_both_transports_send_the_shaped_request() -> None:
    def go(port: int) -> None:
        for stream in (True, False):
            cfg = _config(f"http://127.0.0.1:{port}/v1", use_streaming=stream)
            text, _ = llm.call_llm(cfg, [{"role": "user", "content": "q"}], "max_output_tokens", json_format=True)
            assert text == "hello", text
        assert len(_Stub.seen) == 2 and all(b["enable_think"] is False and b["top_k"] == 40 for b in _Stub.seen)
        plain = {k: v for k, v in _config(f"http://127.0.0.1:{port}/v1").items() if k != "geniex"}
        llm.call_llm(plain, [{"role": "user", "content": "q"}], "max_output_tokens", json_format=True)
        assert "enable_think" not in _Stub.seen[-1] and _Stub.seen[-1]["response_format"]   # npurun: as before
    _served(go)


def test_streams_with_and_without_the_space_are_read() -> None:
    def go(port: int) -> None:
        for prefix in (b"data:", b"data: "):
            with mock.patch.object(_Stub, "prefix", prefix):
                text, tokens = llm.call_llm(_config(f"http://127.0.0.1:{port}/v1"), [{"role": "user", "content": "q"}],
                                            "max_output_tokens", json_format=True)
            assert (text, tokens, llm.LAST_FINISH_REASON) == ("hello", 2, "stop")
            assert geniex._THOUGHTS["hello"] == "hm hm"
    _served(go)


def test_endless_thinking_is_stopped_and_answered_without() -> None:
    def go(port: int) -> None:
        for stream in (True, False):
            _Stub.seen.clear()
            cfg = _config(f"http://127.0.0.1:{port}/v1", use_streaming=stream, geniex={"model": "hex/m", "think": True})
            with mock.patch.object(_Stub, "endless", True):
                text, _ = llm.call_llm(cfg, [{"role": "user", "content": "q"}], "autopilot_max_output_tokens", json_format=True)
            assert text == "hello" and [b["enable_think"] for b in _Stub.seen] == [True, False]
            assert cfg["geniex"]["think"] is True       # the next step thinks again
    _served(go)


def test_a_reply_cut_in_the_middle_is_asked_for_again() -> None:
    def go(port: int) -> None:
        cfg = _config(f"http://127.0.0.1:{port}/v1", geniex={"model": "hex/m", "think": True})
        with mock.patch.object(_Stub, "drop", True):
            text, _ = llm.call_llm(cfg, [{"role": "user", "content": "q"}], "autopilot_max_output_tokens", json_format=True)
        assert text == "hello"
        assert [(b["stream"], b["enable_think"]) for b in _Stub.seen] == [(True, True), (True, False)]
    _served(go)


def test_a_project_that_names_another_server_gets_plain_requests() -> None:
    from hexcli import config
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HEXCLI_HOME": tmp}), \
            mock.patch.object(config.Path, "cwd", lambda: Path(tmp)):
        project = Path(tmp) / ".shellai"
        project.mkdir()
        (project / "config.json").write_text('{"max_agent_steps": 4}', encoding="utf-8")
        assert config.load_config(geniex.write_config())["geniex"]["think"] is True
        (project / "config.json").write_text('{"model": "m", "openai_compatible": {"base_url": "http://127.0.0.1:1234/v1"}}',
                                             encoding="utf-8")
        assert "geniex" not in config.load_config(geniex.write_config())


def test_config_keeps_what_the_user_set() -> None:
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HEXCLI_HOME": tmp}):
        first = json.loads(geniex.write_config().read_text(encoding="utf-8"))
        assert first["context_window_tokens"] == 3696 and first["prewarm_after_turn"] is False
        first.update(max_agent_steps=9, geniex={"context": 8192}, model="someone/else")
        geniex.config_path().write_text(json.dumps(first), encoding="utf-8")
        again = json.loads(geniex.write_config().read_text(encoding="utf-8"))
        assert again["max_agent_steps"] == 9 and again["context_window_tokens"] == 7792
        assert again["model"] == geniex.MODEL and again["geniex"] == {"think": True, "context": 8192, "model": geniex.MODEL}


def test_is_up_wants_our_model() -> None:
    def go(port: int) -> None:
        with mock.patch.object(geniex, "PORT", port):
            with mock.patch.dict(os.environ, {"HEX_GENIEX_MODEL": "hex/m"}):
                assert geniex.is_up() and geniex.load_model(_config()) and _Stub.seen[-1]["max_tokens"] == 1
            assert not geniex.is_up()      # some other GenieX
    _served(go)


def test_stop_ends_only_the_recorded_process() -> None:
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HEXCLI_HOME": tmp}), \
            mock.patch.object(geniex.subprocess, "run") as run:
        geniex.stop()
        assert not run.called
        geniex._pid_path().write_text("4242", encoding="utf-8")
        geniex.stop()
        cmd = run.call_args[0][0]
        assert "PID eq 4242" in cmd and "IMAGENAME eq geniex.exe" in cmd and "/IM" not in cmd
        assert not geniex._pid_path().exists()


def test_the_launcher_and_doctor_name_what_is_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": tmp, "LOCALAPPDATA": tmp, "HEX_RUNTIME": "geniex"}), \
            mock.patch.object(launcher, "_hold_window"), \
            mock.patch("hexcli.ui.confirm_or_deny", return_value=False), \
            mock.patch.object(launcher, "run_npurun_path", side_effect=AssertionError("npurun started")), \
            mock.patch.object(sys, "argv", ["hex"]):
        assert launcher.main() == 1
        checks = doctor.check_geniex()
        assert checks[0].status == doctor.FAIL and "not found" in checks[0].detail and checks[0].fix == "hexcli --update"


def test_a_failed_load_stops_the_server() -> None:
    """Left up, the next start would skip the load and open a REPL with no model."""
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HEXCLI_HOME": tmp}), \
            mock.patch("hexcli.geniex_setup.runtime_ready", return_value=True), \
            mock.patch.object(geniex, "model_ok", return_value=True), \
            mock.patch.object(geniex, "is_up", side_effect=[False, True]), \
            mock.patch.object(geniex, "start"), mock.patch.object(geniex, "load_model", return_value=False), \
            mock.patch.object(geniex, "stop") as stop, mock.patch.object(launcher, "_hold_window"):
        assert launcher.run_geniex_path() == 1 and stop.call_count == 1


def test_an_install_with_the_older_model_is_told_about_the_new_one() -> None:
    for runtime, told in (("", True), ("npurun", False)):
        out = io.StringIO()
        out.isatty = lambda: True
        with mock.patch.dict(os.environ, {"HEX_RUNTIME": runtime}), mock.patch.object(geniex, "selected", return_value=False), \
                mock.patch.object(launcher, "_npurun_ready", return_value=True), mock.patch.object(launcher, "_dress_console_window"), \
                mock.patch.object(launcher, "run_npurun_path", return_value=0), mock.patch.object(sys, "argv", ["hex"]), \
                contextlib.redirect_stdout(out):
            assert launcher.main() == 0
        assert ("hexcli --update" in out.getvalue()) is told


def test_the_repl_restarts_geniex() -> None:
    with mock.patch.object(geniex, "restart", return_value=True) as again:
        assert repl.restart_backend(_config()) and again.called


def test_a_model_file_is_registered_and_replaces_the_old_one() -> None:
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HEX_GENIEX_DATA": str(Path(d) / "data")}):
        for name in ("a.gguf", "b.gguf", "b.gguf"):
            (Path(d) / name).write_bytes(b"GGUF" + name.encode())
            target = geniex.add_model(Path(d) / name)
        assert geniex.model_ok() and [p.name for p in target.parent.glob("*.gguf")] == ["b.gguf"]
        entry = json.loads((target.parent / "geniex.json").read_text(encoding="utf-8"))
        assert entry["Name"] == geniex.model_name() and entry["ModelFile"]["Q4_0"]["Size"] == 10
        (Path(d) / "page.gguf").write_bytes(b"<html>")
        assert geniex.main(["add", str(Path(d) / "page.gguf")]) == 1
        assert target.exists() and geniex.model_ok()


def test_an_installed_geniex_is_used_only_when_new_enough() -> None:
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"LOCALAPPDATA": d, "HEX_GENIEX_EXE": ""}), \
            mock.patch.object(geniex, "home", lambda: Path(d) / "own"):
        exe = Path(d) / "GenieX CLI" / "geniex.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"")
        own = Path(d) / "own" / "app" / "geniex.exe"
        with mock.patch.object(geniex, "version", lambda *_: (0, 3, 18)):
            assert geniex.find_exe() == own
        with mock.patch.object(geniex, "version", lambda p: (0, 14, 0) if p.exists() else ()):
            assert geniex.find_exe() == exe


def test_a_last_message_larger_than_the_window_is_cut_to_fit() -> None:
    out = geniex.shape(_config(), {"model": "m", "messages": [{"role": "system", "content": "s"},
                                                               {"role": "user", "content": "START" + "é" * 20_000 + "END"}]})
    text = out["messages"][-1]["content"]
    assert text.startswith("START") and text.endswith("END") and out["max_tokens"] >= 300, out["max_tokens"]


def test_dense_text_counts_as_what_it_is() -> None:
    """Real counts from the model's own tokenizer. Four characters a token put
    a file of numbers at a quarter of its size, and the server refused it."""
    for text, real in (("4821,337.2050,2026-03-14,918273645\n" * 50, 1750), ("invoice482 sensor17 total903 " * 100, 1100),
                       ("The quick brown fox jumps over the lazy dog. " * 40, 400)):
        assert 0.8 <= geniex.count(text) / real <= 1.3, (text[:20], geniex.count(text), real)
    rows = "\n".join(f"{i * 7919 % 9999},{i * 31.4159:.4f},2026-03-{i % 28 + 1:02}" for i in range(2000))
    out = geniex.shape(_config(), {"model": "m", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": rows}]})
    assert sum(map(geniex._tokens, out["messages"])) <= geniex.CONTEXT - geniex.OUTPUT_RESERVE
    assert geniex._tokens(out["messages"][-1]) > 3500       # and the room is used


def test_the_question_survives_a_long_file() -> None:
    system, ask = {"role": "system", "content": "rules " * 500}, {"role": "user", "content": "please fix the bug in main.py"}
    call = {"role": "assistant", "content": '{"action":"read_file"}'}
    page = {"role": "user", "content": "<tool_response>\nSTART " + "4821,9 " * 3000 + "END\n</tool_response>"}
    for before in ([], [_msg("user", 40, "old"), _msg("assistant", 40, "o")]):
        for config in (_config(), {**_config(), "geniex": {"context": 2048}}):
            sent = geniex.shape(config, {"model": "m", "messages": [system, *before, ask, call, page]})["messages"]
            assert sent[0] == system and ask in sent and "START" in sent[-1]["content"] and "END" in sent[-1]["content"]
    # The loop's own reminder is not the request.
    turn = [system, {**ask, "content": "Working directory: C:/x\n\nRequest: fix main.py"}, call, page, {"role": "assistant", "content": "{oops"},
            {"role": "user", "content": "Your reply was not valid JSON."}, call, page]
    sent = geniex.shape(_config(), {"model": "m", "messages": turn})["messages"]
    assert turn[1] in sent and "END" in sent[-1]["content"]
    # Half the window cannot hold this one, so the refusal is reported.
    assert geniex.smaller(_config(), [{**system, "content": "rules " * 1500}, ask, call, page]) is None
    assert geniex.smaller(_config(), [system, ask]) is None      # it was not too long
    assert geniex._ends("word " * 50, -5) == "[...]"


def test_a_dense_file_comes_as_a_page_that_fits() -> None:
    config = {"geniex": {"think": True}, "context_window_tokens": 3696, "tool_output_limit": 12000}
    ask = [{"role": "system", "content": "rules " * 500}, {"role": "user", "content": "q"}]
    limit = agent._step_tool_output_limit(config, ask)
    assert agent._dense_output_limit(config, ask, "plain words here. " * 200, limit) == limit
    rows = "4821,337.2050\n" * 2000
    dense = agent._dense_output_limit(config, ask, rows, limit)
    assert dense < limit and geniex.count(rows[:dense]) + geniex.used(ask) <= 3696
    assert agent._dense_output_limit({**config, "geniex": None}, ask, rows, limit) == limit


def test_a_refused_request_is_sent_once_more_smaller() -> None:
    def go(port: int) -> None:
        cfg = _config(f"http://127.0.0.1:{port}/v1")
        ask = [{"role": "user", "content": "word " * 5000}]
        for send in (llm._openai_stream_chat, llm.openai_chat):
            _Stub.seen.clear()
            with mock.patch.object(_Stub, "refuse", 1):
                assert "hello" in send(cfg, ask, "max_output_tokens")
            first, second = (len(b["messages"][0]["content"]) for b in _Stub.seen)
            assert second < first * 0.6
            _Stub.seen.clear()
            with mock.patch.object(_Stub, "refuse", 9):
                try:
                    send(cfg, ask, "max_output_tokens")
                    raise AssertionError("a second refusal must be reported")
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400 and len(_Stub.seen) == 2
    _served(go)


def test_a_reply_without_thinking_forgets_the_older_thinking() -> None:
    geniex.remember("{}", "old")
    geniex.remember("{}", "")
    assert "{}" not in geniex._THOUGHTS


def test_config_keeps_choices_from_the_older_model_and_a_broken_file() -> None:
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HEXCLI_HOME": d}):
        (Path(d) / "shellai_npurun.json").write_text('{"network_access": "deny", "prompt_shape": "full"}', encoding="utf-8")
        cfg = json.loads(geniex.write_config().read_text(encoding="utf-8"))
        assert cfg["network_access"] == "deny" and cfg["prompt_shape"] == "lean"
        geniex.config_path().write_text("{oops", encoding="utf-8")
        geniex.write_config()
        assert (Path(d) / "shellai_geniex.json.bak").read_text(encoding="utf-8") == "{oops"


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
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed{' ✓' if not failed else ''}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
