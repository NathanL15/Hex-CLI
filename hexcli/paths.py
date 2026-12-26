"""hexcli.paths — where the app keeps its things.

Two homes:

* the package (``hexcli/``), read-only once installed: code and the icon;
* the data directory, ``~/.shellai``: the user config, the runtime config
  the launcher writes, the embedding model for memory, the server log,
  the session history, chat logs, memory stores, input history.

A git checkout is also recognised (``pyproject.toml`` next to the
package). It never wins over the data directory, but files that older
versions kept in the checkout — ``shellai.json``, ``history.json``,
``onnx/``, a downloaded ``npurun-arm64.exe`` — are still found there, so
a developer's checkout keeps working and a first run migrates the
history file rather than losing it.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
CHECKOUT_DIR: Path | None = (
    PACKAGE_DIR.parent if (PACKAGE_DIR.parent / "pyproject.toml").exists() else None
)
DATA_DIR_NAME = ".shellai"

EMBEDDING_MODEL_FILE = "model_qint8_arm64.onnx"
EMBEDDING_TOKENIZER_FILE = "tokenizer.json"
EMBEDDING_BASE_URL = "https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main"
NPURUN_ASSET = "npurun-arm64.exe"


def data_dir(create: bool = True) -> Path:
    """``~/.shellai`` (``HEXCLI_HOME`` overrides it, for tests and sandboxes)."""
    override = os.environ.get("HEXCLI_HOME")
    d = Path(override).expanduser() if override else Path.home() / DATA_DIR_NAME
    if create:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


def _migrated(name: str) -> Path:
    """``~/.shellai/<name>``, copied once from a checkout's ``<name>`` when
    only the checkout has it (older versions kept these files there)."""
    home = data_dir() / name
    if not home.exists() and CHECKOUT_DIR is not None:
        old = CHECKOUT_DIR / name
        if old.exists():
            try:
                shutil.copy2(old, home)
            except OSError:
                return old
    return home


def user_config_path() -> Path:
    """``~/.shellai/shellai.json`` (migrated once from a checkout's copy)."""
    return _migrated("shellai.json")


def runtime_config_path() -> Path:
    """The config the launcher writes for the npurun server (backend wiring)."""
    return _migrated("shellai_npurun.json")


def _generated_defaults(path: Path) -> bool:
    """True when nobody chose the backend in this config file: it names none,
    or the one a first run wrote (Ollama until 2.24.1, npurun since)."""
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        if not {"backend", "model", "openai_compatible"} & cfg.keys():
            return True
        base = str((cfg.get("openai_compatible") or {}).get("base_url") or "")
        chosen = (cfg.get("backend"), cfg.get("model"))
    except (OSError, ValueError, AttributeError, TypeError):
        return False
    return (chosen == ("ollama", "qwen2.5-coder:7b")
            or (chosen == ("openai", "qwen3-4b") and base == "http://127.0.0.1:11435/v1"))


def npurun_model_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / "npurun" / "models" / "qwen3-4b-instruct-2507"


def default_config_path() -> Path:
    """What `hexcli` loads without --config: the launcher's config, so both
    commands use the same server, unless the user config names another one."""
    from . import geniex
    user, runtime = user_config_path(), runtime_config_path()
    if geniex.selected() and geniex.config_path().exists():
        runtime = geniex.config_path()
    if runtime.exists() and (not user.exists() or _generated_defaults(user)):
        return runtime
    return user


def history_path() -> Path:
    """Session history. Migrated once from a checkout's ``history.json``."""
    return _migrated("history.json")


def npurun_log_path() -> Path:
    return data_dir() / "npurun_server.log"


def embedding_dir(for_download: bool = False) -> Path:
    """Where the MiniLM files live: ``~/.shellai/onnx``, or a checkout's
    ``onnx/`` when only that has them. ``for_download`` asks for the place
    to put them."""
    home = data_dir() / "onnx"
    if for_download:
        return home
    checkout = CHECKOUT_DIR / "onnx" if CHECKOUT_DIR else None
    for d in (home, checkout):
        if d is not None and (d / EMBEDDING_MODEL_FILE).exists():
            return d
    return home


def embedding_model_path() -> Path:
    return embedding_dir() / EMBEDDING_MODEL_FILE


def embedding_tokenizer_path() -> Path:
    return embedding_dir() / EMBEDDING_TOKENIZER_FILE


def npurun_bin_dir() -> Path:
    """Where a downloaded npurun binary goes (``~/.shellai/bin``)."""
    return data_dir() / "bin"


def npurun_download_candidates() -> list[Path]:
    """Downloaded binaries, newest home first, then a checkout's copy."""
    out = [npurun_bin_dir() / NPURUN_ASSET]
    if CHECKOUT_DIR is not None:
        out.append(CHECKOUT_DIR / NPURUN_ASSET)
    return out


def icon_path() -> Path:
    return PACKAGE_DIR / "assets" / "hexcli.ico"
