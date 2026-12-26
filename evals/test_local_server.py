#!/usr/bin/env python3
"""evals/test_local_server.py: which server `hexcli` talks to, and the restart.

Offline: no server is started and no process is stopped.

Usage: python evals/test_local_server.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexcli.agent as sa  # noqa: E402
from hexcli import config as cfg  # noqa: E402
from hexcli import launcher, paths, repl  # noqa: E402

OLD_DEFAULT = {"backend": "ollama", "model": "qwen2.5-coder:7b"}
NPU = {"backend": "openai", "model": "qwen3-4b", "_npurun_model": "qwen3-4b-instruct-2507",
       "openai_compatible": {"base_url": "http://127.0.0.1:11435/v1", "api_key": "local"}}


def _home(files: dict[str, dict]):
    tmp = tempfile.TemporaryDirectory()
    for name, body in files.items():
        (Path(tmp.name) / name).write_text(json.dumps(body), encoding="utf-8")
    return tmp


def _picked(files: dict[str, dict], runtime: str = "npurun") -> str:
    with _home(files) as home, mock.patch.dict(os.environ, {"HEXCLI_HOME": home, "HEX_RUNTIME": runtime}), \
            mock.patch.object(paths, "CHECKOUT_DIR", None):
        return paths.default_config_path().name


def test_default_config_is_the_local_npu_server() -> None:
    assert cfg.DEFAULT_CONFIG["backend"] == "openai"
    assert cfg.DEFAULT_CONFIG["openai_compatible"]["base_url"] == f"http://127.0.0.1:{launcher.NPURUN_PORT}/v1"


def test_hexcli_uses_the_launchers_config() -> None:
    assert _picked({"shellai_npurun.json": NPU}) == "shellai_npurun.json"
    # Every bare `hexcli` used to write the Ollama defaults here.
    assert _picked({"shellai.json": OLD_DEFAULT, "shellai_npurun.json": NPU}) == "shellai_npurun.json"
    assert _picked({"shellai.json": dict(cfg.DEFAULT_CONFIG), "shellai_npurun.json": NPU}) == "shellai_npurun.json"
    assert _picked({}) == "shellai.json"
    both = {"shellai_npurun.json": NPU, "shellai_geniex.json": {}}
    assert _picked(both) == "shellai_npurun.json" and _picked(both, "geniex") == "shellai_geniex.json"


def test_a_backend_the_user_chose_is_kept() -> None:
    mine = {"backend": "ollama", "model": "llama3:8b"}
    assert _picked({"shellai.json": mine, "shellai_npurun.json": NPU}) == "shellai.json"
    remote = {"backend": "openai", "model": "qwen3-4b", "openai_compatible": {"base_url": "http://10.0.0.5:8000/v1"}}
    assert _picked({"shellai.json": remote, "shellai_npurun.json": NPU}) == "shellai.json"


def test_parse_args_uses_it() -> None:
    with _home({"shellai.json": OLD_DEFAULT, "shellai_npurun.json": NPU}) as home, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": home, "HEX_RUNTIME": "npurun"}), \
            mock.patch.object(paths, "CHECKOUT_DIR", None), mock.patch.object(sys, "argv", ["hexcli"]):
        assert Path(sa.parse_args().config).name == "shellai_npurun.json"


def _restart(config: dict, exe: Path) -> tuple[bool, list, list]:
    kills: list = []
    starts: list = []
    with mock.patch.object(launcher, "NPURUN_EXE", exe), \
            mock.patch.object(repl.subprocess, "run", lambda cmd, **k: kills.append(cmd)), \
            mock.patch.object(launcher.subprocess, "Popen", lambda cmd, **k: starts.append((cmd, k))), \
            mock.patch.object(repl.time, "sleep", lambda s: None), \
            mock.patch.object(sa, "ping_backend", lambda c: True):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, \
                mock.patch.object(launcher, "NPURUN_LOG", Path(d) / "npurun_server.log"):
            ok = repl.restart_backend(config)
            for _, k in starts:
                if hasattr(k.get("stdout"), "close"):
                    k["stdout"].close()
    return ok, kills, starts


def test_restart_finds_the_downloaded_binary() -> None:
    """`hexcli --update` puts npurun-arm64.exe in ~/.shellai/bin."""
    with tempfile.TemporaryDirectory() as d:
        exe = Path(d) / "npurun-arm64.exe"
        exe.write_bytes(b"")
        ok, kills, starts = _restart(NPU, exe)
        assert ok and len(starts) == 1, (ok, starts)
        cmd, kw = starts[0]
        assert cmd == [str(exe), "serve", "--model", "qwen3-4b-instruct-2507", "--bind", "127.0.0.1:11435"], cmd
        assert kw["env"].get("NPURUN_HTP_POLL") == launcher._npurun_env()["NPURUN_HTP_POLL"]
        assert kw["stdout"] is not repl.subprocess.DEVNULL, "the restarted server must keep its log"
        assert any("npurun-arm64.exe" in c for c in kills), kills


def test_restart_leaves_the_local_server_alone_when_the_backend_is_remote() -> None:
    with tempfile.TemporaryDirectory() as d:
        exe = Path(d) / "npurun.exe"
        exe.write_bytes(b"")
        remote = {**NPU, "openai_compatible": {"base_url": "http://10.0.0.5:8000/v1", "api_key": "k"}}
        ok, kills, starts = _restart(remote, exe)
        assert (ok, kills, starts) == (False, [], []), (ok, kills, starts)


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
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed" + ("" if failed else " ✓"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
