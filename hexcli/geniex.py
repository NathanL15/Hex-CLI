"""hexcli.geniex: Qwen3.5-4B on the Hexagon NPU through Qualcomm's GenieX.

npurun runs Genie bundles; Qwen3.5 has none, only a GGUF for GenieX's
llama.cpp runtime. `HEX_RUNTIME=npurun` goes back to the older model. The
server has its own port and data directory, so a GenieX the user runs and
its models are left alone.

GenieX serves plain OpenAI chat. What npurun does to a request before the
model sees it (a JSON reminder on the system message, dropping the oldest
messages past the budget, capping the reply to the room left) happens here
instead, in `shape`. The rules match crates/npurun-server/src/openai.rs.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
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

_PIECE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|[^\W\d_a-zA-Z]+|\d|\n+|[^\S\n]+|[^\w\s]+|_")


def count(text: str) -> int:
    """About how many tokens the model reads `text` as. Four characters a
    token holds for prose only: every digit is a token of its own, so rows of
    numbers came out at a quarter of their size and overflowed the window."""
    n = 0
    for m in _PIECE.finditer(text):
        t = m.group()
        size = len(t)
        if t[0].isdigit() or t[0] == "\n":
            n += 1 + (size - 1) // 16
        elif t.isspace():
            n += (size > 1) + size // 16          # one space belongs to the word after it
        elif not t.isascii():
            n += len(t.encode("utf-8")) // (3 if t[0].isalpha() else 2)
        elif t[0].isalpha():
            n += 1 + (size - 1) // 7
        else:
            n += (size + 2) // 3
    return n


def _tokens(message: dict[str, str]) -> int:
    return count(message["content"]) + 8


def used(messages: list[dict[str, str]]) -> int:
    return sum(map(_tokens, messages))


def _question(messages: list[dict[str, str]]) -> int:
    """The last user message that is not a tool's result. The model's template
    drops the thinking in front of it."""
    return max((i for i, m in enumerate(messages) if m["role"] == "user"
                and not m["content"].strip().startswith("<tool_response>")), default=0)


def _request(messages: list[dict[str, str]]) -> int:
    """The request being worked on. The loop's own reminders ("Your reply was
    not valid JSON") are user messages too, without the "Request:" of a turn."""
    asked = [i for i, m in enumerate(messages) if m["role"] == "user" and "\n\nRequest: " in m["content"]
             and not m["content"].strip().startswith("<tool_response>")]
    return asked[-1] if asked else _question(messages)


def _ends(text: str, budget: int) -> str:
    """The start and the end of a text, cut to about `budget` tokens."""
    if count(text) <= budget:
        return text
    half = len(text) // 2
    while half > 0:
        cut = f"{text[:half]}\n[...]\n{text[len(text) - half:]}"
        size = count(cut)
        if size <= budget:
            return cut
        half = min(half - 1, half * max(0, budget) // size)
    return "[...]"


def smaller(config: dict[str, Any], messages: list[dict[str, str]]) -> dict[str, Any] | None:
    """The config for one more try after the server refused a request, when it
    may have been too long: `count` is an estimate. None when this was that
    try, or when the system prompt leaves no room in half the window."""
    g = config.get("geniex")
    if not g or g.get("refused") or not messages:
        return None
    half = int(g.get("context") or CONTEXT) // 2
    system = used([m for m in messages if m["role"] == "system"])
    if used(messages) <= half - OUTPUT_RESERVE or system > half - 2 * OUTPUT_RESERVE:
        return None
    return {**config, "geniex": {**g, "refused": True, "context": half}}


def _with_json_hint(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    for i, m in enumerate(messages):
        if m["role"] == "system":
            return [*messages[:i], {**m, "content": f"{m['content']}\n\n{JSON_HINT}"}, *messages[i + 1:]]
    return [{"role": "system", "content": JSON_HINT}, *messages]


def _fit(messages: list[dict[str, str]], budget: int) -> list[dict[str, str]]:
    """Drop the oldest messages past the budget. The system message, the
    request being worked on and the last message always stay, the last one cut
    to the room there is. The first request stays when it fits."""
    if used(messages) <= budget:
        return messages
    last, question = len(messages) - 1, _request(messages)
    keep = {i: m for i, m in enumerate(messages) if m["role"] == "system" and i != last}
    budget -= used(list(keep.values()))
    if question not in keep and question != last:
        m = messages[question]
        keep[question] = {**m, "content": _ends(m["content"], budget // 2 - 8)}
        budget -= _tokens(keep[question])
    keep[last] = {**messages[last], "content": _ends(messages[last]["content"], budget - 8)}
    budget -= _tokens(keep[last])
    first = next((i for i, m in enumerate(messages) if m["role"] == "user"), last)
    if first not in keep and _tokens(messages[first]) <= budget:
        keep[first] = messages[first]
        budget -= _tokens(messages[first])
    for i in range(last - 1, -1, -1):
        if i not in keep:
            if _tokens(messages[i]) > budget:
                break
            keep[i] = messages[i]
            budget -= _tokens(messages[i])
    return [keep[i] for i in sorted(keep)]


_THOUGHTS: dict[str, str] = {}      # a reply of this turn -> the thinking in front of it


def remember(reply: str, thinking: str) -> None:
    if len(_THOUGHTS) > 64:
        _THOUGHTS.clear()
    _THOUGHTS.pop(reply.strip(), None)       # the same words may have had other thinking before
    if reply.strip() and thinking.strip():
        _THOUGHTS[reply.strip()] = thinking.strip()


def _with_thoughts(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """This turn's replies with their thinking in front, as the model's own
    template keeps them until the next question. The request then extends the
    one before it, and the server reads only what is new."""
    start = _question(messages)
    return [{**m, "content": f"<think>\n{_THOUGHTS[m['content'].strip()]}\n</think>\n\n{m['content'].strip()}"}
            if i > start and m["role"] == "assistant" and m["content"].strip() in _THOUGHTS else m
            for i, m in enumerate(messages)]


def shape(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """The payload GenieX should get for one built for npurun."""
    context = int((config.get("geniex") or {}).get("context") or CONTEXT)
    messages = [{"role": m["role"], "content": m.get("content") or ""} for m in payload["messages"]]
    if (payload.get("response_format") or {}).get("type") == "json_object":
        messages = _with_json_hint(messages)
    think = bool((config.get("geniex") or {}).get("think"))
    if think:
        kept = _with_thoughts(messages)
        if used(kept) + THINK_ROOM + 16 <= context:
            messages = kept
    messages = _fit(messages, context - OUTPUT_RESERVE)
    room = max(1, context - used(messages) - 16)
    out = {"model": payload["model"], "messages": messages, "stop": payload.get("stop"),
           "max_tokens": min(int(payload.get("max_tokens") or room), room),
           **SAMPLING}   # max_tokens: more than nctx would reload the model
    # Always sent: the tuned file's own template thinks unless told not to.
    # Without room to finish, a thinking reply ends before its answer starts.
    out["enable_think"] = think and out["max_tokens"] >= THINK_ROOM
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
    """HEX_RUNTIME when it names a runtime. Else GenieX, unless only the
    older npurun model is on this machine: that one keeps working."""
    choice = os.environ.get("HEX_RUNTIME", "").strip().lower()
    if choice in ("geniex", "npurun"):
        return choice == "geniex"
    return model_ok() or not paths.npurun_model_dir().exists()


def installed_exe() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / "GenieX CLI" / "geniex.exe"


def find_exe() -> Path:
    """HEX_GENIEX_EXE, else Hex's own copy under ~/.shellai/geniex, else an
    installed GenieX that is new enough."""
    override = os.environ.get("HEX_GENIEX_EXE", "").strip()
    if override:
        return Path(override)
    own = home() / "app" / "geniex.exe"
    installed = installed_exe()
    if version(own) < REQUIRED_GENIEX <= version(installed):
        return installed
    return own


def data_dir() -> Path:
    override = os.environ.get("HEX_GENIEX_DATA", "").strip()
    return Path(override) if override else home() / "data"


def model_name() -> str:
    return os.environ.get("HEX_GENIEX_MODEL", "").strip() or MODEL


def model_dir(name: str | None = None) -> Path:
    return data_dir() / "models" / Path(*(name or model_name()).split("/"))


def model_ok(name: str | None = None) -> bool:
    file = listed_file(name)
    return bool(file) and (model_dir(name) / file).exists()


def listed_file(name: str | None = None) -> str:
    """The file GenieX serves under the name; '' when there is none."""
    try:
        return str(json.loads((model_dir(name) / "geniex.json").read_text(encoding="utf-8"))["ModelFile"]["Q4_0"]["Name"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def add_model(gguf: Path, name: str | None = None) -> Path:
    """Register a Q4_0 GGUF under the name Hex serves. The file is linked
    when it is on the same drive (2.6 GB), copied otherwise."""
    with gguf.open("rb") as f:
        if f.read(4) != b"GGUF":
            raise ValueError(f"{gguf} is not a GGUF file")
    name = name or model_name()
    folder = model_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / gguf.name
    if not (target.exists() and target.samefile(gguf)):
        part = folder / (gguf.name + ".part")
        part.unlink(missing_ok=True)
        try:
            os.link(gguf, part)
        except OSError:
            shutil.copyfile(gguf, part)
        part.replace(target)
    before = listed_file(name)
    none = {"Name": "", "Downloaded": False, "Size": 0}
    (folder / "geniex.json").write_text(json.dumps({
        "Name": name, "ModelName": name.split("/")[-1], "ModelType": "llm", "PluginId": "llama_cpp",
        "ModelFile": {"Q4_0": {"Name": target.name, "Downloaded": True, "Size": target.stat().st_size}},
        "MMProjFile": none, "TokenizerFile": none, "ExtraFiles": []}), encoding="utf-8")
    if before and before != target.name and Path(before).name == before:
        for _ in range(10):       # a server that was just stopped may still have it open
            try:
                (folder / before).unlink(missing_ok=True)
                break
            except OSError:
                time.sleep(0.5)
    return target


def env() -> dict[str, str]:
    return {**os.environ, "GENIEX_DATADIR": str(data_dir())}


def version(exe: Path | None = None) -> tuple[int, ...]:
    exe = exe or find_exe()
    try:
        found = _version(str(exe), exe.stat().st_mtime_ns)
        if not found:
            _version.cache_clear()      # it may only have been slow
        return found
    except OSError:
        return ()


@functools.lru_cache(maxsize=8)
def _version(exe: str, _mtime: int) -> tuple[int, ...]:
    try:
        out = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=30,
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


def _older_choices(ours: dict[str, Any]) -> dict[str, Any]:
    """What the user set beside the npurun model: every known key that does
    not belong to the model or its server."""
    from .config import DEFAULT_CONFIG
    model_keys = {*ours, "backend", "model", "openai_compatible", "ollama", "context_window_tokens", "conditional_rules",
                  "compact_max_output_tokens", "prompt_stable_prefix", "prompt_split"}
    try:
        old = json.loads(paths.runtime_config_path().read_text(encoding="utf-8-sig"))
        kept = {k: v for k, v in old.items() if k in DEFAULT_CONFIG and k not in model_keys}
        # The launcher wrote these too; another value is the user's.
        return kept | {k: old[k] for k in ("max_agent_steps", "tool_output_limit", "use_streaming", "timeout_seconds")
                       if k in old and old[k] != ours[k]}
    except (OSError, ValueError, AttributeError):
        return {}


def write_config() -> Path:
    """The backend wiring. Keys the user set in the file are kept."""
    cfg: dict[str, Any] = {
        "timeout_seconds": 300, "max_output_tokens": 1024, "autopilot_max_output_tokens": 4096,
        "max_agent_steps": 15, "tool_output_limit": 12000, "use_streaming": True, "temperature": 0.1,
        # npurun's prewarm route does not exist here.
        "prewarm_after_turn": False,
        # What the tuned model scored best with. npurun's model keeps the long
        # prompt it is specialised to.
        "prompt_shape": "lean", "auto_verify": True, "tool_result_tag": True, "prefetch_named": True,
        "workspace_files": True,
    }
    path = config_path()
    try:
        old = json.loads(path.read_text(encoding="utf-8-sig"))
        cfg.update(old if isinstance(old, dict) else {})
    except OSError:
        cfg.update(_older_choices(cfg))
    except ValueError:
        cfg.update(_older_choices(cfg))
        path.replace(path.with_name(path.name + ".bak"))
        print(f"  {path.name} was not valid JSON and was moved to {path.name}.bak.")
    context = int((cfg.get("geniex") or {}).get("context") or CONTEXT)
    cfg.update({
        "backend": "openai", "model": model_name(),
        "openai_compatible": {"base_url": base_url(), "api_key": "local"},
        "geniex": {"think": True, **(cfg.get("geniex") or {}), "model": model_name(), "context": context},
        "context_window_tokens": context - OUTPUT_RESERVE,
        "prompt_stable_prefix": True, "prompt_split": False,
    })
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def _pid_path() -> Path:
    return paths.data_dir() / "geniex_server.pid"


def start(context: int = CONTEXT) -> subprocess.Popen[bytes]:
    cmd = [str(find_exe()), "serve", "--host", f"127.0.0.1:{PORT}", "--compute", "npu", "--nctx", str(context),
           "--think=false", "--keepalive", "3600", "--log", "warn", "--skip-update"]
    with log_path().open("w", encoding="utf-8") as log:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env(),
                             creationflags=_NO_WINDOW)
    _pid_path().write_text(str(p.pid), encoding="utf-8")
    return p


def stop() -> None:
    """End the server this module started, and no other GenieX."""
    try:
        pid = int(_pid_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    image = Path(os.environ.get("HEX_GENIEX_EXE", "").strip() or "geniex.exe").name
    subprocess.run(["taskkill", "/F", "/FI", f"PID eq {pid}", "/FI", f"IMAGENAME eq {image}"],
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


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "add":
        print("usage: python -m hexcli.geniex add <model.gguf>")
        return 2
    try:
        print(f"Added {add_model(Path(argv[1]).expanduser().resolve())}")
        write_config()
    except (OSError, ValueError) as exc:
        print(f"Not added: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
