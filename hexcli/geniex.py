"""hexcli.geniex: Qwen3.5-4B on the Hexagon NPU through Qualcomm's GenieX.

npurun runs Genie bundles; Qwen3.5 has none, only a GGUF for GenieX's
llama.cpp runtime. `HEX_RUNTIME=geniex` selects it. The server is Hex's own
copy, on its own port and data directory, so an installed GenieX and its
models are left alone.

GenieX serves plain OpenAI chat. What npurun does to a request before the
model sees it (a JSON reminder on the system message, dropping the oldest
messages past the budget, capping the reply to the room left) happens here
instead, in `shape`. The rules match crates/npurun-server/src/openai.rs.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import paths

REQUIRED_GENIEX = (0, 14, 0)
MODEL = "hex/qwen3.5-4b"
PORT = 11436          # npurun has 11435, a GenieX of the user's own 18181
CONTEXT = 4096
OUTPUT_RESERVE = 400
THINK_ROOM = 1200      # least room for a reply that thinks first: longest seen 1,191 tokens
# What the Genie bundle's config fixes for Qwen3, and what every benchmark
# run used. GenieX takes sampling from the request.
SAMPLING: dict[str, Any] = {"temperature": 0.8, "top_k": 40, "top_p": 0.95, "seed": 42}
JSON_HINT = ("You must respond with valid JSON only. Do not include explanations, prose, code fences, "
             "or markdown — output only the raw JSON object.")
_NO_WINDOW = 0x08000000


# ── the request ──────────────────────────────────────────────────────────

def _tokens(message: dict[str, str]) -> int:
    return len(message["content"].encode("utf-8")) // 4 + 8


def _with_json_hint(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    for i, m in enumerate(messages):
        if m["role"] == "system":
            return [*messages[:i], {**m, "content": f"{m['content']}\n\n{JSON_HINT}"}, *messages[i + 1:]]
    return [{"role": "system", "content": JSON_HINT}, *messages]


def _fit(messages: list[dict[str, str]], budget: int) -> list[dict[str, str]]:
    """Drop the oldest messages past the budget. The system message, the
    first request when it fits, and the last message always stay."""
    if sum(map(_tokens, messages)) <= budget:
        return messages
    system = next((m for m in messages if m["role"] == "system"), None)
    rest = [m for m in messages if m is not system]
    head = [system] if system else []
    budget -= sum(map(_tokens, head))
    if len(rest) > 1 and rest[0]["role"] == "user" and _tokens(rest[0]) + _tokens(rest[-1]) <= budget:
        first = rest.pop(0)
        head.append(first)
        budget -= _tokens(first)
    kept: list[dict[str, str]] = []
    for m in reversed(rest):
        if kept and _tokens(m) > budget:
            break
        budget -= _tokens(m)
        kept.append(m)
    return head + kept[::-1]


def shape(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """The payload GenieX should get for one built for npurun."""
    context = int((config.get("geniex") or {}).get("context") or CONTEXT)
    messages = [{"role": m["role"], "content": m.get("content") or ""} for m in payload["messages"]]
    if (payload.get("response_format") or {}).get("type") == "json_object":
        messages = _with_json_hint(messages)
    messages = _fit(messages, context - OUTPUT_RESERVE)
    room = max(1, context - sum(map(_tokens, messages)) - 16)
    out = {"model": payload["model"], "messages": messages, "stop": payload.get("stop"),
           "max_tokens": min(int(payload.get("max_tokens") or room), room),
           **SAMPLING}   # max_tokens: more than nctx would reload the model
    # Always sent: the tuned file's own template thinks unless told not to.
    # Without room to finish, a thinking reply ends before its answer starts.
    out["enable_think"] = bool((config.get("geniex") or {}).get("think")) and out["max_tokens"] >= THINK_ROOM
    if "stream" in payload:
        out["stream"] = payload["stream"]
    out.update(_draft(config))
    return out


def _draft(config: dict[str, Any]) -> dict[str, Any]:
    """Speculative decoding with the model's own draft head, when the config
    names its GGUF (`geniex.draft`). Part of GenieX's model key: a request
    without these fields would load the model a second time."""
    g = config.get("geniex") or {}
    if not g.get("draft") or not Path(g["draft"]).exists():
        return {}
    return {"spec_type": "draft-mtp", "spec_draft_model": str(g["draft"]), "spec_n_max": int(g.get("draft_tokens") or 3)}


# ── the server ───────────────────────────────────────────────────────────

def home() -> Path:
    return paths.data_dir() / "geniex"


def log_path() -> Path:
    return paths.data_dir() / "geniex_server.log"


def config_path() -> Path:
    return paths.data_dir() / "shellai_geniex.json"


def selected() -> bool:
    return os.environ.get("HEX_RUNTIME", "").strip().lower() == "geniex"


def find_exe() -> Path:
    """HEX_GENIEX_EXE, else Hex's own copy under ~/.shellai/geniex."""
    override = os.environ.get("HEX_GENIEX_EXE", "").strip()
    return Path(override) if override else home() / "app" / "geniex.exe"


def data_dir() -> Path:
    override = os.environ.get("HEX_GENIEX_DATA", "").strip()
    return Path(override) if override else home() / "data"


def model_name() -> str:
    return os.environ.get("HEX_GENIEX_MODEL", "").strip() or MODEL


def model_ok(name: str | None = None) -> bool:
    folder = data_dir() / "models" / Path(*(name or model_name()).split("/"))
    return (folder / "geniex.json").exists() and any(folder.glob("*.gguf"))


def env() -> dict[str, str]:
    return {**os.environ, "GENIEX_DATADIR": str(data_dir())}


def version(exe: Path | None = None) -> tuple[int, ...]:
    try:
        out = subprocess.run([str(exe or find_exe()), "version"], capture_output=True, text=True, timeout=15,
                             env=env(), stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW).stdout
    except Exception:
        return ()
    m = re.search(r"CLI Version:\s*v?(\d+)\.(\d+)\.(\d+)", out or "")
    return tuple(int(x) for x in m.groups()) if m else ()


def base_url() -> str:
    return f"http://127.0.0.1:{PORT}/v1"


def is_up(timeout: float = 2) -> bool:
    """Something on the port answers as an OpenAI server that knows our model."""
    try:
        with urllib.request.urlopen(f"{base_url()}/models", timeout=timeout) as r:
            ids = [str(m.get("id", "")) for m in json.loads(r.read()).get("data") or []]
    except Exception:
        return False
    return any(i == model_name() or i.startswith(model_name() + ":") for i in ids)


def write_config() -> Path:
    """The backend wiring. Keys the user set in the file are kept."""
    cfg: dict[str, Any] = {
        "timeout_seconds": 300, "max_output_tokens": 1024, "autopilot_max_output_tokens": 4096,
        "max_agent_steps": 15, "tool_output_limit": 12000, "use_streaming": True, "temperature": 0.1,
        # npurun's prewarm route does not exist here.
        "prewarm_after_turn": False,
    }
    path = config_path()
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(old if isinstance(old, dict) else {})
    except (OSError, ValueError):
        pass
    context = int((cfg.get("geniex") or {}).get("context") or CONTEXT)
    cfg.update({
        "backend": "openai", "model": model_name(),
        "openai_compatible": {"base_url": base_url(), "api_key": "local"},
        "geniex": {**(cfg.get("geniex") or {}), "model": model_name(), "context": context},
        "context_window_tokens": context - OUTPUT_RESERVE,
        "prompt_stable_prefix": True, "prompt_split": False,
    })
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def _pid_path() -> Path:
    return paths.data_dir() / "geniex_server.pid"


def start(context: int = CONTEXT) -> None:
    cmd = [str(find_exe()), "serve", "--host", f"127.0.0.1:{PORT}", "--compute", "npu", "--nctx", str(context),
           "--think=false", "--keepalive", "3600", "--log", "warn", "--skip-update"]
    with log_path().open("w", encoding="utf-8") as log:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env(),
                             creationflags=_NO_WINDOW)
    _pid_path().write_text(str(p.pid), encoding="utf-8")


def stop() -> None:
    """End the server this module started, and no other GenieX."""
    try:
        pid = int(_pid_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    subprocess.run(["taskkill", "/F", "/FI", f"PID eq {pid}", "/FI", f"IMAGENAME eq {find_exe().name}"],
                   capture_output=True, timeout=15)
    _pid_path().unlink(missing_ok=True)


def load_model(config: dict[str, Any], timeout: float = 120) -> bool:
    """GenieX loads the model on the first request; make that request now."""
    body = {"model": model_name(), "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1,
            "enable_think": False, **_draft(config)}
    req = urllib.request.Request(f"{base_url()}/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def restart(config: dict[str, Any]) -> bool:
    stop()
    time.sleep(2)
    try:
        start(int((config.get("geniex") or {}).get("context") or CONTEXT))
    except OSError:
        return False
    for _ in range(30):
        if is_up():
            return load_model(config)
        time.sleep(1)
    return False
