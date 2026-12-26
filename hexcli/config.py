#!/usr/bin/env python3
"""hexcli.config — defaults, load/merge, and the /config value tables,
lifted out of agent.py.

DEFAULT_CONFIG is re-bound in agent.py as the same dict object, so every
existing sa.DEFAULT_CONFIG reader (and {**sa.DEFAULT_CONFIG, ...} test
fixture) sees the canonical table.

Split stage 5 (docs/V2X_ROADMAP.md, "The Split"). Bodies moved verbatim.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from hexcli.tools import DEFAULT_TIMEOUT_SECONDS

DEFAULT_CONFIG: dict[str, Any] = {
    "backend": "openai",
    "model": "qwen3-4b",
    "temperature": 0.1,
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    "max_output_tokens": 512,
    "autopilot_max_output_tokens": 2048,
    "compact_max_output_tokens": 512,
    "max_agent_steps": 15,
    "tool_output_limit": 12000,
    # Compiled Genie window. Per-step tool output is budgeted against it so a
    # single tool result can never overflow the window (an overflow returns
    # an EMPTY generation — measured 2026-09-01). Raise only with a bigger
    # bundle.
    "context_window_tokens": 3000,
    "prewarm_after_turn": True,
    "history_retention_days": 30,
    "shell_exe": "",
    "use_streaming": True,
    # Render streamed answers live (text as it arrives, tool intent announced
    # early). Off = the old token-counter behaviour.
    "live_streaming": True,
    # Print a diff after every successful file mutation.
    "show_diffs": True,
    # Network policy for fetch_url, the agent's only outbound channel:
    # "ask" (default) confirms each fetch and denies when non-interactive;
    # "allow" fetches silently; "deny" disables the tool and drops its schema.
    "network_access": "ask",
    # Omit the procedural rules (13/14) when the query cannot trigger them.
    # OFF by default on measured evidence: it saves ~330 prompt tokens and 16%
    # of first-token latency, but extended trap-4 went 5/8 -> 3/18 across three
    # independent A/B runs (Fisher p~=0.017). See docs/V2_PLAN.md §14.15.
    # Opt in only with a bigger-context bundle or a different model.
    "conditional_rules": False,
    # "full" or "lean": the short prompt, for a model trained on it.
    "prompt_shape": "full",
    # Syntax-check a code file right after each edit and put the result in the edit's own output.
    "auto_verify": False,
    # Tool results in the wrapper Qwen's chat template expects, so each step extends the last one's prompt.
    "tool_result_tag": False,
    # Read the files a request names before the model's first reply.
    "prefetch_named": False,
    "prompt_split": True,
    # Byte-stable system prompt (date/cwd move to the first user message).
    # Precondition for KV prefix reuse; default flips after the A/B.
    "prompt_stable_prefix": False,
    # Rich input line: persistent history, Tab completion, multi-line paste.
    # Falls back to bare input() automatically when stdin/stdout is not a tty.
    "rich_input": True,
    "side_padding": 2,
    "input_history_file": "",
    "input_history_limit": 500,
    # Input box pinned at the bottom with a status line under it (context
    # fill, NPU load, memory in use). Needs rich_input and a console.
    "status_bar": True,
    # Light background band behind your echoed messages in the transcript.
    "user_highlight": True,
    # After an unverified file mutation, deflect the first "done" once and ask
    # the agent to check its work. (Was read from config but declared nowhere,
    # so `/config require_verification false` reported an unknown key.)
    "require_verification": True,
    # Name the folder's files with each request.
    "workspace_files": False,
    # Confine file MUTATIONS to the working directory (reads stay free).
    "workspace_write_scope": True,
    # Extra roots the agent may write to (absolute paths, ~ expanded).
    "workspace_write_allow": [],
    "telemetry_enabled": True,
    "chat_log_enabled": True,
    "chat_log_dir": "",
    "memory_enabled": True,
    "autopilot_confirm_destructive": True,
    # Sensitive-data command gate (ssh keys, credential stores, security
    # files, obfuscated execution). Separate from the destructive flag so
    # injection defense holds even when destructive confirms are disabled.
    "autopilot_confirm_sensitive": True,
    # Auto-compact is deterministic (no LLM call) by default: summarising via
    # the same model that is already at its context cliff produced unverified
    # summaries and cost a full extra re-prefill. Set true to restore the
    # LLM summariser for auto-compact; explicit /compact always uses it.
    "auto_compact_uses_llm": False,
    # Override the derived history budget (tokens). Empty = derive from the
    # measured system-prompt size.
    "context_warn_tokens": 0,
    "ollama": {"host": "http://127.0.0.1:11434"},
    "openai_compatible": {
        "base_url": "http://127.0.0.1:11435/v1",
        "api_key": "local",
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def ensure_default_config(path: Path) -> None:
    if not path.exists():
        payload = json.dumps(DEFAULT_CONFIG, indent=2) + "\n"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)


def _user_file(path: Path) -> dict[str, Any]:
    """~/.shellai/shellai.json when it goes with the launcher's config at `path`."""
    from . import geniex, paths
    user = paths.user_config_path()
    if path.resolve() not in (paths.runtime_config_path().resolve(), geniex.config_path().resolve()) \
            or not paths._generated_defaults(user):
        return {}
    return json.loads(user.read_text(encoding="utf-8-sig"))


def setup_path(path: Path) -> Path:
    """Where /setup saves: the file whose answers win at the next start."""
    from . import paths
    data = _user_file(path)
    return paths.user_config_path() if data and "backend" not in data else path


def load_config(path: Path) -> dict[str, Any]:
    ensure_default_config(path)
    with path.open("r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    user = _user_file(path)
    if "backend" not in user:       # only what the user chose: over the launcher's file
        config = deep_merge(deep_merge(DEFAULT_CONFIG, data), user)
    else:                           # written whole by a first run, and not read before 3.0
        stricter = {"network_access": "deny"} if user.get("network_access") == "deny" else {}
        config = deep_merge({**DEFAULT_CONFIG, **stricter}, data)
    # Per-project override: .shellai/config.json in cwd deep-merges on top.
    project_cfg = Path.cwd() / ".shellai" / "config.json"
    if project_cfg != path and project_cfg.exists():
        try:
            with project_cfg.open("r", encoding="utf-8-sig") as fh:
                project_data = json.load(fh)
            config = deep_merge(config, project_data)
        except Exception:
            pass
    from . import geniex
    if config.get("geniex") and config["openai_compatible"].get("base_url") != geniex.base_url():
        config.pop("geniex")        # the project names another server
    return config


_CONFIG_SETTABLE: dict[str, str] = {
    "model":                          "str",
    "temperature":                    "float",
    "timeout_seconds":                "int",
    "max_output_tokens":              "int",
    "autopilot_max_output_tokens":    "int",
    "compact_max_output_tokens":      "int",
    "max_agent_steps":                "int",
    "tool_output_limit":              "int",
    "context_window_tokens":          "int",
    "prewarm_after_turn":             "bool",
    "history_retention_days":         "int",
    "use_streaming":                  "bool",
    "live_streaming":                 "bool",
    "workspace_write_scope":          "bool",
    "workspace_write_allow":          "list",
    "require_verification":           "bool",
    "workspace_files":                "bool",
    "show_diffs":                     "bool",
    "conditional_rules":              "bool",
    "prompt_shape":                   "str",
    "auto_verify":                    "bool",
    "tool_result_tag":                "bool",
    "prefetch_named":                 "bool",
    "prompt_split":                   "bool",
    "prompt_stable_prefix":           "bool",
    "network_access":                 "str",
    "rich_input":                     "bool",
    "side_padding":                   "int",
    "input_history_file":             "str",
    "input_history_limit":            "int",
    "status_bar":                     "bool",
    "user_highlight":                 "bool",
    "telemetry_enabled":              "bool",
    "chat_log_enabled":               "bool",
    "chat_log_dir":                   "str",
    "memory_enabled":                 "bool",
    "autopilot_confirm_destructive":  "bool",
    "autopilot_confirm_sensitive":    "bool",
    "auto_compact_uses_llm":          "bool",
    "context_warn_tokens":            "int",
}


def _coerce_config_value(value: str, kind: str) -> Any:
    if kind == "bool":
        return value.lower() in ("1", "true", "yes", "on")
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    if kind == "list":
        # Comma- or semicolon-separated; "" clears. Without this, the one
        # setting the write-scope error message tells users to change
        # (workspace_write_allow) could not be changed from inside the tool.
        return [p.strip() for p in re.split(r"[;,]", value) if p.strip()]
    return value
