#!/usr/bin/env python3
"""hexcli.repl — the interactive shell, lifted out of agent.py.

run_repl and its helpers: slash-command dispatch, /config and /memory
handlers, /stats, the backend-failure restart flow, and the command list
that drives Tab completion.

Everything agent-resident is referenced through the agent module (sa.X) at
call time, so every existing sa.<name> patch — run_autopilot,
compact_history, sync_session_store, the tool functions — keeps
intercepting REPL-driven calls, and inspect.getsource(sa.run_repl) keeps
working for the suites that cross-check command handling against this
source.

Split stage 6 (docs/V2X_ROADMAP.md, "The Split"). Bodies moved verbatim
apart from the sa. qualification.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hexcli import (
    chatlog,
    diffview,
    keep,
    lineedit,
    memory,
    setup_wizard,
    statusbar,
    telemetry,
    ui,
)
from hexcli import (
    commands as custom_commands,
)


class _AgentProxy:
    """Call-time window onto hexcli.agent, so this module works regardless of
    which side of the agent<->repl cycle imports first, and every sa.<name>
    patch (run_autopilot, compact_history, tool functions, ...) is seen at
    the moment of use rather than frozen at import."""

    def __getattr__(self, name: str) -> Any:
        from hexcli import agent
        return getattr(agent, name)


sa = _AgentProxy()

REPL_COMMANDS = (
    "/help", "/exit", "/quit", "/clear", "/history", "/resume", "/new",
    "/compact", "/config", "/memory", "/tools", "/undo", "/stats", "/diff",
    "/doctor", "/cwd", "/search", "/setup", "/context", "/library", "/handoff",
)


def _closest_command(word: str, extra: tuple[str, ...] = ()) -> str | None:
    """Nearest known slash command, for typo hints."""
    import difflib
    known = list(REPL_COMMANDS) + list(extra)
    matches = difflib.get_close_matches(word.lower(), known, n=1, cutoff=0.6)
    return matches[0] if matches else None


def _handle_config_cmd(query: str, config: dict[str, Any]) -> None:
    parts = query.split(None, 2)
    if len(parts) == 1:
        print()
        for key, kind in sorted(sa._CONFIG_SETTABLE.items()):
            val = config.get(key, "(unset)")
            print(f"  {key:<42}  {str(val):<18}  [{kind}]")
        print()
        return
    key = parts[1]
    if key not in sa._CONFIG_SETTABLE:
        sa.cprint(f"  Unknown config key {key!r}. /config lists the keys.", sa.C.YELLOW)
        return
    if len(parts) == 2:
        sa.cprint(f"  {key} = {config.get(key, '(unset)')!r}  [{sa._CONFIG_SETTABLE[key]}]", sa.C.DIM)
        return
    value_str = parts[2]
    try:
        new_val = sa._coerce_config_value(value_str, sa._CONFIG_SETTABLE[key])
    except (ValueError, TypeError) as exc:
        sa.cprint(f"  Cannot set {key!r}: {exc}", sa.C.RED)
        return
    config[key] = new_val
    sa.cprint(f"  {key} = {new_val!r}", sa.C.BCYAN)


def _handle_memory_cmd(query: str, config: dict[str, Any]) -> None:
    parts = query.split(None, 2)
    sub = parts[1].lower() if len(parts) > 1 else "status"

    if sub == "status":
        enabled = bool(config.get("memory_enabled", True))
        if not enabled:
            sa.cprint("  Memory is off: memory_enabled = false.", sa.C.YELLOW)
            return
        meta_path = Path.cwd() / ".shellai" / "vector_store" / "metadata.json"
        if not meta_path.exists():
            sa.cprint("  No memory entries.", sa.C.DIM)
            return
        try:
            entries = json.loads(meta_path.read_text(encoding="utf-8"))
            size_kb = meta_path.stat().st_size // 1024
            print(f"  Memory store: {len(entries)} entries, {size_kb} KB")
            if entries:
                oldest = entries[0].get("created_at", "?")[:16]
                newest = entries[-1].get("created_at", "?")[:16]
                sa.cprint(f"  Oldest {oldest}, newest {newest}", sa.C.DIM)
        except Exception as exc:
            sa.cprint(f"  Could not read the memory store: {exc}", sa.C.YELLOW)

    elif sub == "list":
        n = 10
        if len(parts) > 2:
            try:
                n = int(parts[2])
            except ValueError:
                pass
        meta_path = Path.cwd() / ".shellai" / "vector_store" / "metadata.json"
        if not meta_path.exists():
            print("  No memory entries.")
            return
        try:
            entries = json.loads(meta_path.read_text(encoding="utf-8"))
            shown = entries[-n:]
            offset = max(0, len(entries) - n)
            print()
            for i, e in enumerate(shown, start=offset + 1):
                ts = e.get("created_at", "?")[:16]
                text = e.get("text", "")[:80]
                tools = ", ".join(e.get("tool_sequence", []) or [])
                print(f"  #{i:>3}  [{ts}]  {text}")
                if tools:
                    print(f"         tools: {tools}")
            print()
        except Exception as exc:
            sa.cprint(f"  Could not read the memory store: {exc}", sa.C.YELLOW)

    elif sub == "search":
        if len(parts) < 3:
            print("  Usage: /memory search <query>")
            return
        result = memory.search_memory_tool(config, parts[2], top_k=5)
        print(f"\n{result}\n")

    elif sub == "clear":
        confirm = (ui.ask_line("  Delete all memory entries? [y/N] ") or "").strip().lower()
        if confirm not in ("y", "yes"):
            sa.cprint("  Cancelled.", sa.C.DIM)
            return
        store_dir = Path.cwd() / ".shellai" / "vector_store"
        deleted: list[str] = []
        for fname in ("vectors.npz", "metadata.json"):
            f = store_dir / fname
            if f.exists():
                try:
                    f.unlink()
                    deleted.append(fname)
                except Exception as exc:
                    sa.cprint(f"  Could not delete {fname}: {exc}", sa.C.YELLOW)
        if deleted:
            sa.cprint("  Memory cleared.", sa.C.DIM)
        else:
            sa.cprint("  Nothing to clear.", sa.C.DIM)

    elif sub == "prune":
        removed = memory.prune_memory_rules()
        if removed:
            sa.cprint("  Memory rules pruned.", sa.C.DIM)
        else:
            sa.cprint("  Nothing to prune.", sa.C.DIM)

    else:
        print("  Usage: /memory [status|list [n]|search <query>|clear|prune]")


def _handle_library_cmd(query: str) -> None:
    from hexcli import library
    parts = query.split(None, 2)
    sub = parts[1].lower() if len(parts) > 1 else "list"
    rest = parts[2].strip().strip('"') if len(parts) > 2 else ""
    try:
        if sub == "list" and not rest:
            found = library.roots()
            for root, n in found:
                print(f"  {root}  {n} file{'' if n == 1 else 's'}")
            if not found:
                sa.cprint("  The library is empty. Add documents with /library add <path>.", sa.C.DIM)
        elif sub == "add" and rest:
            with ui.Spinner("reading documents"):
                done, left = library.add(rest)
            for name, why in left[:10]:
                sa.cprint(f"  Skipped {name}: {why}", sa.C.YELLOW)
            if len(left) > 10:
                sa.cprint("  Other files were skipped too.", sa.C.YELLOW)
            sa.cprint("  Library updated." if done else "  Nothing was added.", sa.C.DIM)
        elif sub == "remove" and rest:
            sa.cprint("  Removed from the library." if library.remove(rest) else "  That is not in the library.", sa.C.DIM)
        elif sub == "search" and rest:
            print(f"\n{library.search_library_tool(rest, 5)}\n")
        else:
            print("  Usage: /library [list|add <path>|remove <path>|search <words>]")
    except KeyboardInterrupt:
        sa.cprint("  Cancelled.", sa.C.DIM)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        sa.cprint(f"  {exc}", sa.C.YELLOW)


def _show_stats(config: dict[str, Any], tel: Any, session: dict[str, Any]) -> None:
    """Summarise this session plus recent history from the telemetry logs.

    telemetry.py has always written rich per-turn records (tool calls, latency
    split, tokens, completion status) — and nothing ever read them back. On
    15 tok/s hardware, time-per-task is the cost metric that matters, so this
    is the number users actually want.
    """
    turns = list(getattr(tel, "turns", []) or [])
    print()
    sa.cprint("  Session", sa.C.BOLD)
    if not turns:
        sa.cprint("  No completed turns yet.", sa.C.DIM)
    else:
        total_time = sum(t.get("total_latency_s", 0) for t in turns)
        think_time = sum(t.get("thinking_latency_s", 0) for t in turns)
        tokens = sum(t.get("tokens_generated", 0) for t in turns)
        agentic = [t for t in turns if t.get("execution_path") == "agentic"]
        errors = [t for t in turns if t.get("completion_status") != "completed"]
        tool_counts: dict[str, int] = {}
        for t in turns:
            for call in t.get("tool_calls", []):
                name = str(call.get("tool", "?"))
                tool_counts[name] = tool_counts.get(name, 0) + 1
        print(f"  Turns:            {len(turns)}  ({len(agentic)} used tools)")
        print(f"  Total time:       {total_time:.0f}s  "
              f"(model {think_time:.0f}s, tools {max(0.0, total_time - think_time):.0f}s)")
        print(f"  Avg turn:         {total_time / len(turns):.1f}s")
        print(f"  Tokens generated: ~{tokens:,}")
        if errors:
            print(f"  Turns with errors: {len(errors)}  "
                  f"({', '.join(sorted({str(t.get('completion_status')) for t in errors}))})")
        if tool_counts:
            top = sorted(tool_counts.items(), key=lambda kv: -kv[1])[:6]
            print("  Tools used:       " + ", ".join(f"{n}×{c}" for n, c in top))
    # Lifetime view from the log directory.
    try:
        log_dir = Path.cwd() / ".shellai" / "logs"
        files = sorted(log_dir.glob("session_*.json"))
        if files:
            total_turns = 0
            for f in files[-50:]:
                try:
                    total_turns += len(json.loads(f.read_text(encoding="utf-8")).get("turns", []))
                except Exception:
                    continue
            print(f"  This project:     {len(files)} sessions logged, "
                  f"{total_turns} turns (last 50 sessions)")
    except Exception:
        pass
    print()


def _handle_backend_failure(config: dict[str, Any], reason: str) -> None:
    """Explain a backend failure and offer to restart it in place.

    Covers both "server is down" and the measured degradation mode where the
    Genie dialog goes sticky-failed and 500s everything (V2_PLAN §14.4). In
    both cases the fix is the same — a fresh server — so offer it here rather
    than making the user leave the session.
    """
    sa.cprint(f"\n  {reason}", sa.C.BRED)
    if str(config.get("backend")) != "openai" or not ("_npurun_model" in config or config.get("geniex")):
        sa.cprint("  Restart it, then try again.", sa.C.DIM)
        return
    answer = ui.ask_line("  Restart the model server? [Y/n] ")
    answer = "n" if answer is None else answer.strip().lower()   # no human: never restart
    if answer in ("", "y", "yes"):
        if restart_backend(config):
            sa.cprint("  Server restarted. Press Up, then Enter to resend.", sa.C.DIM)
        else:
            sa.cprint("  Restart failed. Relaunch Hex CLI.", sa.C.YELLOW)


def _handoff(session: dict[str, Any], turns: list[dict[str, Any]]) -> None:
    from hexcli import handoff
    root = Path.cwd()
    note, more = handoff.take(root)
    if note:
        # Background, not a request: it is a file from the folder, so it cannot start work by itself.
        sa.append_session_message(session, "user", "Notes on the work done here before this session, as background and "
                                                   f"not as a request:\n\n{note}")
        sa.append_session_message(session, "assistant", "I have the notes. What should I do next?")
        sa._record_undo_snapshots(session, {})
        print(f"\n{note}\n")
        sa.cprint("  Picked up the first part of the handoff. Run /handoff again for the rest." if more
                  else "  Picked up the handoff from Claude Code.", sa.C.DIM)
        return
    if not session.get("messages") and not turns:
        sa.cprint("  Nothing to hand off.", sa.C.DIM)
        return
    text = handoff.build(session.get("messages", []), sa._SESSION_UNDO_STACK.get(session.get("id", ""), []), turns, root)
    path = handoff.write(text, root)
    sa.cprint(f"  Handoff written to {path.relative_to(root)}.", sa.C.DIM)


def _restore_files(snapshots: dict[str, str | None], session: dict[str, Any] | None = None) -> None:
    """Undo what one turn changed. What could not be put back stays for the next /undo."""
    skip = False
    try:
        skip = _put_back(snapshots)
    finally:                                     # Ctrl+C half way too
        if session is not None and getattr(snapshots, "changes", None) and not skip:
            rest = sa.UnsavedTurn(snapshots)
            rest.tried = True
            sa._record_undo_snapshots(session, rest)


def _put_back(snapshots: dict[str, str | None]) -> bool:
    """True when the user gives up on what could not be restored."""
    changes = getattr(snapshots, "changes", [])
    by_command = list(dict.fromkeys(f"{c.moved_from} (now {Path(c.path).name})" if c.moved_from else c.path
                                    for c in changes if c.command))
    if lost := getattr(snapshots, "lost", None):
        sa.cprint(f"  No copy was kept of: {', '.join(Path(p).name for p in lost[:15])}", sa.C.YELLOW)
    if by_command:
        # A command's changes are found by looking at the folder, so a file another program
        # saved in the same seconds is among them. The user decides.
        sa.cprint("  Changed while the agent's command ran:", sa.C.DIM)
        for path in by_command[:15]:
            sa.cprint(f"    {path}", sa.C.DIM)
        if len(by_command) > 15:
            sa.cprint(f"    and {len(by_command) - 15} more", sa.C.DIM)
        if not ui.confirm_or_deny("  Put these back? [y/N] "):
            changes[:] = [c for c in changes if not c.command]
    done, alone, failed = keep.put_back(snapshots)
    if done:
        sa.cprint(f"  Files restored: {', '.join(done)}", sa.C.DIM)
    if alone:
        sa.cprint(f"  Left as they are: {', '.join(alone)}", sa.C.YELLOW)
    if failed:
        sa.cprint(f"  Could not restore: {', '.join(failed)}", sa.C.YELLOW)
        return bool(getattr(snapshots, "tried", False)) and ui.confirm_or_deny("  Skip these from now on? [y/N] ")
    return False


def restart_backend(config: dict[str, Any]) -> bool:
    """Stop and respawn the local model server. Returns True when healthy."""
    if config.get("geniex"):
        from . import geniex
        with sa.Spinner("restarting"):
            return geniex.restart(config)
    model = str(config.get("_npurun_model") or "")
    bind = sa._backend_url(config).split("//")[-1].split("/")[0]
    if not model or bind.split(":")[0] not in ("127.0.0.1", "localhost"):
        return False
    # The launcher owns the choice of binary, SDK and Rewind settings, so a
    # restart brings up the same server it started, with the same log file.
    from . import launcher
    if not launcher.NPURUN_EXE.exists():
        return False
    for image in sorted({launcher.NPURUN_EXE.name, "npurun.exe"}):
        try:
            subprocess.run(["taskkill", "/F", "/IM", image], capture_output=True, timeout=15)
        except Exception:
            pass
    time.sleep(2)
    try:
        launcher._start_npurun_server(model, bind)
    except Exception:
        return False
    with sa.Spinner("restarting"):
        for _ in range(45):
            time.sleep(2)
            if sa.ping_backend(config):
                return True
    return False


def _last_error_text(scope: dict[str, Any]) -> str:
    """The exception bound in the enclosing except-block, as text (for the
    chat log's turn_end); empty when there is none."""
    exc = scope.get("exc")
    return f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else ""


def _editor_writer(live: Any) -> Any:
    """The line editor's output path when the status area is up."""
    if live is None:
        return None
    target = live._inner if getattr(live.margin, "pad", 0) else live._inner._base

    def write(s: str) -> None:
        target.write(s)
        target.flush()
    return write


def run_repl(config: dict[str, Any]) -> int:
    shell_exe = sa.detect_shell(str(config.get("shell_exe", "") or ""))
    keep.sweep()
    sessions = sa.load_history_store(config)
    current_session = sa.create_session()
    tel = telemetry.SessionTelemetry(config)
    session_start = 0            # the turns before it belong to an earlier session
    clog = chatlog.ChatLog(config, version=sa.VERSION)

    ui.disable_quick_edit()
    ui.enable_vt_processing()
    ui.install_margin(int(config.get("side_padding", 0) or 0))
    ui.apply_saved_console_font()
    # The status bar: input box pinned at the bottom with context, NPU and
    # memory under it. Up before the banner, so the first thing on screen is
    # the finished layout. Between reads the live area draws it under
    # whatever the turn prints; while reading, the editor draws it as its
    # chrome. main() uninstalls it on the way out, whichever way the loop
    # ends. `current_session` is rebound by /new and /resume; the lambda
    # reads the name at call time, so the gauge follows.
    live = statusbar.install(config, lambda: sa.context_fill_percent(current_session, config))
    npu_model = str(config.get("_npurun_model") or (config.get("geniex") or {}).get("model") or "")
    pending_query: str | None = None   # the question of the turn now running (see _reprint)

    def _banner() -> None:
        ui.print_banner(npu_model or str(config.get("model", "?")),
                        str(config.get("backend", "ollama")),
                        engine="Hexagon NPU" if npu_model else None)
        if live is not None:
            live.banner_printed()

    def _fresh_screen(with_banner: bool) -> None:
        """Clear the screen for /clear and /new. The box comes down without
        padding first: text written while it is up is conversation and is
        anchored above the box at the bottom, which is where the banner
        landed on the first attempt (2026-09-13). With the box down the
        banner keeps the top, and resume() pins the box under it again."""
        if live is not None:
            live.suspend()
        os.system("cls" if os.name == "nt" else "clear")
        if live is not None:
            live.screen_cleared()   # the box and its pad rows are gone with the screen
        sys.stdout.write("\r")      # the clear skipped the margin's fill for this row
        if with_banner:
            _banner()

    _banner()
    from hexcli import handoff
    if handoff.incoming(Path.cwd()).is_file():
        sa.cprint("  Claude Code left a handoff. Type /handoff to pick it up.", sa.C.DIM)
    if live is not None:
        live.enable()   # after the banner: the banner keeps the top, the conversation grows above the box
    sa.prime_backend(config)   # warm the KV cache with this session's prompt while the banner shows

    # Rich line editing where the terminal supports it; bare input() otherwise
    # (piped stdin, CI, --raw) so nothing depends on it being available.
    # Custom commands are discovered once here for Tab completion; dispatch
    # below re-reads the file each use, so edits apply without a restart.
    custom_names = tuple(sorted(custom_commands.discover()))
    def _relayout() -> None:
        """Lay the screen out again at the current size: banner at the top,
        the conversation anchored above the box, blank rows between.

        Called at the prompt after a resize or a zoom, once the editor has
        taken its own rows down. The terminal re-wraps what was on screen
        at the new width; when that takes more rows than the window has,
        Windows Terminal drops the top rows into its scrollback, where
        nothing the program writes can reach them, so the banner (and a
        short conversation) would otherwise be gone for good. Reprinting
        through the same path a turn uses (box up, transcript consumes the
        pad, box down) reproduces the live layout exactly.
        """
        if live is None:
            ui.redraw_transcript(current_session)
            return
        ui.clear_screen()
        live.screen_cleared()
        _reprint(live.enable)                               # box at the bottom, pad under the banner
        live.disable()                                      # box down; cursor where the editor starts

    def _reprint(pin: Callable[[], None]) -> None:
        """Banner, then the box (`pin` puts it on the last rows, the pad
        under the banner), then the conversation growing upward into the
        pad. Also the live area's hook for a resize during a turn: it
        replays the turn's own output after this, and the question of the
        running turn is not in the session yet, so it is echoed here."""
        _banner()
        pin()
        ui.redraw_transcript(current_session, clear=False, pending=pending_query)

    if live is not None:
        live.on_relayout = _reprint

    def _zoom(delta: int) -> bool:
        """Ctrl+Plus / Ctrl+Minus. Returns True when the screen was redrawn."""
        if ui.console_zoom(delta) is None:
            return False
        _relayout()
        return True

    def _resize() -> None:
        """The window was resized while at the prompt."""
        _relayout()

    def _context_brief() -> None:
        """The numbers that decide the next turn (/context, and the tail of /stats)."""
        sys_tokens = sa.estimate_tokens(sa.build_autopilot_prompt(
            cwd=str(Path.cwd()), max_steps=int(config.get("max_agent_steps", 15))))
        msgs = current_session.get("messages", [])
        hist_tokens = sa._TOKEN_ESTIMATOR.estimate(sum(len(m.get("content", "")) for m in msgs))
        sa.show_context_brief(current_session, config,
                              budget=sa._history_budget_tokens(config),
                              system_prompt_tokens=sys_tokens,
                              history_tokens=hist_tokens)

    read_line = lineedit.make_reader(
        config, tuple(REPL_COMMANDS) + custom_names, lambda: sorted(sa._CONFIG_SETTABLE),
        command_help={**ui.COMMAND_HELP, **{c: "custom command" for c in custom_names}},
        on_zoom=_zoom, on_resize=_resize,
        chrome=live.chrome if live is not None else None,
        placeholder="ask, or / for commands" if live is not None else "",
        # The editor draws its own rows straight to the console, under the
        # live area's wrapper: those cursor moves are not transcript output.
        # With a side padding the margin layer adds the fill after each
        # newline; without one it would only reflow words the editor has
        # already laid out, so go to the base stream.
        write=_editor_writer(live),
        # A light band behind the echoed message marks the user's turns.
        finish_style=ui.user_row if (live is not None and config.get("user_highlight", True)) else None,
        # Where the editor sits, and how far the window scrolled when a
        # multi-line entry grew past the bottom: the live area moves its
        # pad bookkeeping with it.
        geometry=statusbar.console_geometry if live is not None else None,
        on_grow=live.note_scroll if live is not None else None,
        make_room=live.make_room if live is not None else None,
        give_room=live.give_room if live is not None else None,
    ) or (lambda p: input(p))

    while True:
        prompt = sa.repl_prompt(config, sa.context_fill_percent(current_session, config),
                                boxed=live is not None)
        if live is not None:
            live.disable()
        try:
            query = read_line(prompt).strip()
        except EOFError:
            print()
            sa.sync_session_store(sessions, current_session)
            return 0
        except KeyboardInterrupt:
            print()
            continue
        finally:
            if live is not None:
                live.enable()


        if not query:
            continue

        norm = sa.normalize_text(query)
        if query.startswith("/"):
            clog.command(query)

        # ── exit ──────────────────────────────────────────────────────────
        if norm in {"/exit", "/quit"}:
            sa.sync_session_store(sessions, current_session)
            clog.event("session_end")
            return 0

        # ── help / tools ──────────────────────────────────────────────────
        if norm == "/help":
            print(f"\n{sa.HELP_TEXT}\n")
            continue
        if norm == "/tools":
            print(f"\n{sa.TOOLS_HELP}\n")
            continue

        # ── history ───────────────────────────────────────────────────────
        if norm == "/history":
            sa.sync_session_store(sessions, current_session)
            sessions = sa.load_history_store(config)
            sa.render_history_list(sessions, str(current_session.get("id", "")))
            continue

        # ── search saved sessions ─────────────────────────────────────────
        if norm == "/search" or norm.startswith("/search "):
            parts = query.split(None, 1)
            term = parts[1].strip() if len(parts) > 1 else ""
            if not term:
                sa.cprint("  Usage: /search <text>", sa.C.DIM)
                continue
            sa.sync_session_store(sessions, current_session)
            sessions = sa.load_history_store(config)
            hits = sa.sessions_search(sessions, term)
            ui.render_search_results(term, hits)
            continue

        # ── diff: what changed in the last turn ───────────────────────────
        if norm == "/diff":
            snaps = sa._SESSION_UNDO_SNAPSHOTS.get(current_session.get("id", ""), {})
            if not snaps and not getattr(snaps, "moves", None):
                sa.cprint("  No file changes in the last turn.", sa.C.DIM)
            else:
                print(diffview.render_turn_diffs(snaps, lambda p: sa.tools.text_now(Path(p))))
            continue

        # ── context: just the numbers that decide the next turn ───────────
        if norm == "/context":
            _context_brief()
            continue

        # ── stats: session summary + context usage ─────────────────────────
        if norm == "/stats" or norm.startswith("/stats "):
            _show_stats(config, tel, current_session)
            _context_brief()
            if clog.path:
                sa.cprint(f"  Chat log: {clog.path}", sa.C.DIM)
                print()
            continue

        # ── doctor: diagnose the installation without leaving the REPL ────
        if norm == "/doctor":
            from . import doctor
            doctor.run_doctor(config)
            continue

        # ── setup: interactive config wizard ──────────────────────────────
        if norm == "/setup":
            wizard_path = Path(str(config.get("_config_path", "")) or sa.DEFAULT_CONFIG_PATH)
            # Through ask_line, so the status box is lowered for each question.
            def _wizard_ask(prompt: str) -> str:
                if not sys.stdin.isatty():
                    return input(prompt)   # piped answers still work
                answer = ui.ask_line(prompt)
                if answer is None:
                    raise KeyboardInterrupt
                return answer
            setup_wizard.run_wizard(config, wizard_path, ask=_wizard_ask)
            continue

        # ── clear screen + context ────────────────────────────────────────
        # v2.0 made /clear screen-only because the old silent alias-for-/new
        # lost sessions without a trace. In practice the split was noise: you
        # clear when the current thread is done, and an announced fresh
        # session is not silent data loss — the old one stays one /resume
        # away. /clear is now the one reset command; /new remains an alias
        # that keeps the scrollback.
        if norm == "/clear":
            # The banner comes back only if it was still on screen: a
            # cleared long conversation stays clear.
            _fresh_screen(with_banner=live is None or live.banner_visible)
            sa.sync_session_store(sessions, current_session)
            current_session, session_start = sa.create_session(), len(tel.turns)
            sa.cprint("  Chat history cleared.", sa.C.DIM)
            if live is not None:
                live.resume()
            continue

        # ── new session ───────────────────────────────────────────────────
        if norm == "/new":
            _fresh_screen(with_banner=True)   # a new session starts the way the program does
            sa.sync_session_store(sessions, current_session)
            current_session, session_start = sa.create_session(), len(tel.turns)
            sa.cprint("  New session started.", sa.C.DIM)
            if live is not None:
                live.resume()
            continue

        # ── resume ────────────────────────────────────────────────────────
        if norm == "/resume" or norm.startswith("/resume "):
            sa.sync_session_store(sessions, current_session)
            sessions = sa.load_history_store(config)
            parts = norm.split()
            if len(parts) != 2 or not parts[1].isdigit():
                sa.cprint("  Usage: /resume <n>", sa.C.DIM)
                continue
            idx = int(parts[1]) - 1
            if idx < 0 or idx >= len(sessions):
                sa.cprint("  No session with that number.", sa.C.YELLOW)
                continue
            current_session, session_start = sessions[idx], len(tel.turns)
            # Show what was resumed: the conversation, reprinted, then the notice.
            if live is not None:
                live.screen_cleared()
            ui.redraw_transcript(current_session)
            sa.cprint(f"\n  Resumed session: {current_session['title']}", sa.C.DIM)
            continue

        # ── compact ───────────────────────────────────────────────────────
        if norm == "/compact":
            try:
                sa.compact_history(config, current_session)
                sa.sync_session_store(sessions, current_session)
            except sa.UserCancelled:
                sa.cprint("\n  Cancelled.", sa.C.DIM)
            except Exception as exc:  # noqa: BLE001
                ui.error_box(str(exc))
                if sa.DEBUG:
                    raise
            continue

        # ── undo ──────────────────────────────────────────────────────────
        if norm == "/undo":
            msgs: list[dict[str, str]] = current_session.get("messages", [])
            if sa.last_turn_unsaved(current_session):
                _restore_files(sa.pop_undo_snapshots(current_session), current_session)
            elif len(msgs) >= 2:
                current_session["messages"] = msgs[:-2]
                sa.touch_session(current_session)
                _restore_files(sa.pop_undo_snapshots(current_session), current_session)
                sa.sync_session_store(sessions, current_session)
                sa.cprint("  Last exchange removed.", sa.C.DIM)
            elif len(msgs) == 1:
                current_session["messages"] = []
                sa.touch_session(current_session)
                sa.pop_undo_snapshots(current_session)
                sa.cprint("  Last message removed.", sa.C.DIM)
            else:
                sa.cprint("  Nothing to undo.", sa.C.DIM)
            continue

        # ── cwd ───────────────────────────────────────────────────────────
        if norm == "/cwd" or norm.startswith("/cwd "):
            parts_cwd = query.strip().split(None, 1)
            if len(parts_cwd) == 2:
                new_path = parts_cwd[1].strip()
                try:
                    os.chdir(sa.resolve_path(new_path))
                    sa.cprint(f"  cwd: {Path.cwd()}", sa.C.DIM)
                except Exception as exc:
                    sa.cprint(f"  Cannot change to '{new_path}': {exc}", sa.C.RED)
            else:
                sa.cprint(f"  cwd: {Path.cwd()}", sa.C.DIM)
            continue

        # ── config ────────────────────────────────────────────────────────
        if norm == "/config" or norm.startswith("/config "):
            _handle_config_cmd(query.strip(), config)
            continue

        # ── memory ────────────────────────────────────────────────────────
        if norm == "/memory" or norm.startswith("/memory "):
            _handle_memory_cmd(query.strip(), config)
            continue

        # ── library ───────────────────────────────────────────────────────
        if norm == "/handoff":
            try:
                _handoff(current_session, tel.turns[session_start:])
            except OSError as exc:
                sa.cprint(f"  The handoff failed: {exc}", sa.C.YELLOW)
            sa.sync_session_store(sessions, current_session)
            continue

        if norm == "/library" or norm.startswith("/library "):
            _handle_library_cmd(query.strip())
            continue

        # Custom commands — user-authored prompt templates. Consulted only
        # after every built-in above has declined, so a custom file can
        # never shadow a real command. The expanded template falls through
        # to mode dispatch as an ordinary query.
        ran_custom = False
        if query.startswith("/"):
            cmd_word = query.split()[0]
            # Belt-and-braces on top of dispatch order: a built-in NAME is
            # never eligible for the custom lookup, even when its handler
            # only matched the "<cmd> <arg>" form (a bare built-in must not
            # run a same-named user template as an agent task).
            is_builtin = cmd_word.lower() in REPL_COMMANDS
            template = None if is_builtin else custom_commands.load(cmd_word)
            if template is not None:
                args_text = query[len(cmd_word):].strip()
                query = custom_commands.expand(template, args_text)
                ran_custom = True

        # Unknown slash command: catch typos HERE. Falling through sends
        # "/hlep" to the model as a task — a 10+ second turn on a 4B that
        # may then start running tools to satisfy a typo.
        if query.startswith("/") and not ran_custom:
            cmd_word = query.split()[0]
            suggestion = _closest_command(cmd_word, extra=custom_names)
            hint = f" Did you mean {suggestion}?" if suggestion else " /help lists the commands."
            sa.cprint(f"  Unknown command {cmd_word}.{hint}", sa.C.YELLOW)
            continue

        # ── agent turn ────────────────────────────────────────────────────
        history: list[dict[str, str]] = current_session.get("messages", [])
        turn = tel.start_turn("autopilot", query)
        probe = clog.turn_start(len(tel.turns), query, history,
                                sa.context_fill_percent(current_session, config))
        pending_query = query
        try:
            sa.clear_turn_stop()
            message = sa.run_autopilot(config, history, query, shell_exe,
                                       session=current_session, turn=turn, probe=probe)
            pending_query = None
            if sa.last_streamed_matches(message) or sa.last_turn_stopped():
                # Streamed already, or the turn ended on a stop notice: the
                # message is on screen (or is raw tool output kept for the
                # history), so no answer box.
                print()
            else:
                sa.render_result("Result", message)
            sa.append_session_message(current_session, "user", query)
            sa.append_session_message(current_session, "assistant", message)
            sa.sync_session_store(sessions, current_session)
            tel.record_turn(turn, status="stopped early" if sa.last_turn_stopped() else "completed")
            clog.turn_end(probe.turn, status="completed", message=message)
            _before = current_session.get("messages", [])
            _n_before, _c_before = len(_before), sum(len(m.get("content", "")) for m in _before)
            sa._maybe_auto_compact(config, current_session, sessions)
            _after = current_session.get("messages", [])
            if len(_after) != _n_before:
                clog.compaction(_n_before, len(_after), _c_before,
                                sum(len(m.get("content", "")) for m in _after))
        except (sa.UserCancelled, KeyboardInterrupt):
            sa.cprint("\n  Cancelled.\n", sa.C.DIM)
            tel.record_turn(turn, status="cancelled")
            clog.turn_end(probe.turn, status="cancelled")
        except urllib.error.HTTPError as exc:
            # Measured 2026-07-30 (V2_PLAN §14.4): after 1-2h of traffic the
            # npurun/Genie dialog degrades into sticky ERROR_QUERY_FAILED and
            # 500s EVERY request until restarted. The eval harness was taught
            # to detect this; the REPL was not — a user just saw errors and
            # had to figure out the restart ritual themselves. Now it is
            # named, and recovery is one keypress.
            if exc.code >= 500:
                _handle_backend_failure(config, f"Model server error: HTTP {exc.code}.")
            else:
                ui.error_box(f"The model server rejected the request: HTTP {exc.code}.")
            tel.record_turn(turn, status="error")
            clog.turn_end(probe.turn, status="error", message=_last_error_text(locals()))
        except urllib.error.URLError:
            if not sa.ping_backend(config):
                _handle_backend_failure(config, "The model server is not responding.")
            else:
                ui.error_box("The model server returned an unexpected response.")
            tel.record_turn(turn, status="error")
            clog.turn_end(probe.turn, status="error", message=_last_error_text(locals()))
        except (ConnectionResetError, ConnectionAbortedError):
            ui.error_box(
                "The model server dropped the stream connection.\n"
                "Turn streaming off: /config use_streaming false"
            )
            tel.record_turn(turn, status="error")
            clog.turn_end(probe.turn, status="error", message=_last_error_text(locals()))
        except Exception as exc:  # noqa: BLE001
            ui.error_box(str(exc))
            tel.record_turn(turn, status="error")
            clog.turn_end(probe.turn, status="error", message=_last_error_text(locals()))
            if sa.DEBUG:
                raise
        finally:
            pending_query = None
