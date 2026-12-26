#!/usr/bin/env python3
"""evals/runner.py — Eval v2 core: drives the PRODUCTION agent loop.

Design goals (see docs/V2_PLAN.md §8):
  * Prompt parity by construction — cases run through hexcli.agent.run_autopilot
    itself, observed via the AutopilotProbe seam. No reimplemented loop, so the
    conditional tool schemas, workspace snapshot, retry policy, loop detector,
    and compaction paths are all the real thing.
  * Every case has a BINARY verdict from state + content assertions. No
    advisory-only categories; a case either passes or fails, with a reason.
  * Stochastic honesty — N runs per case at production sampling settings;
    reports pass@k, pass^k, and a Wilson 95% interval on the pass rate.
  * Isolation — fresh sandbox per run; the user's real ~/.shellai memory rules
    and global vector store are redirected into the sandbox so eval prompts are
    controlled, not contaminated by whatever is on the host.
  * Latency accounting that can't lie — per-LLM-call latencies are recorded
    with their step/attempt indices, so retries are never folded into
    "first response latency". Token counts are chars/4 ESTIMATES and labelled
    as such until the server reports usage.

Suites live in cases_smoke.py / cases_extended.py / cases_multiturn.py and
call run_suite_cli() with their case lists.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent.parent  # project root
sys.path.insert(0, str(APP_DIR))

import hexcli.agent as sa  # noqa: E402
from hexcli import cancel as cancel_mod  # noqa: E402
from hexcli import geniex, memory, paths  # noqa: E402
from hexcli import llm as llm_mod  # noqa: E402

# Mirror production main(): point the embedder at the local ONNX model so
# memory-dependent cases are runnable (they mark themselves INVALID when the
# model is absent rather than failing the model).
memory.set_local_model_path(paths.embedding_model_path())

CONFIG_PATH = geniex.config_path() if geniex.selected() else paths.runtime_config_path()
RESULTS_DIR = Path(__file__).resolve().parent / "results"

_TRACE_TEXT_CAP = 2000  # chars kept per raw response / tool output in saved traces


# ---------------------------------------------------------------------------
# What the numbers were measured ON — recorded in every results payload
# ---------------------------------------------------------------------------

def run_metadata(config: dict[str, Any]) -> dict[str, Any]:
    """Build and server identity: git SHA (+ dirty flag), runtime version, the
    budget and window the server advertises, QAIRT root, Rewind mode. Two
    results files are only comparable when these agree; before this the
    baseline's runtime had to be inferred from file dates."""
    from hexcli import chatlog
    meta: dict[str, Any] = {"python": sys.version.split()[0]}
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=APP_DIR,
                             capture_output=True, text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=APP_DIR,
                               capture_output=True, text=True, timeout=5).stdout.strip()
        meta["git_sha"] = sha
        meta["git_dirty"] = bool(dirty)
    except Exception:
        pass
    meta["runtime"] = chatlog.runtime_version(config)
    meta["server"] = chatlog._server_info(config)
    meta["backend"] = config.get("backend")
    if config.get("backend") == "openai":
        meta["base_url"] = (config.get("openai_compatible") or {}).get("base_url")
    meta["qairt"] = os.environ.get("QNN_SDK_ROOT", "")
    meta["rewind_mode"] = os.environ.get("NPURUN_REWIND", "")
    meta["htp_poll"] = os.environ.get("NPURUN_HTP_POLL", "")
    return meta


def latency_canary(config: dict[str, Any]) -> float | None:
    """Seconds for a fixed tiny completion, measuring the SERVER, not the
    cache. Taken at the start and the end of a run: a server that has slowed
    2× between them has degraded, and the later cases are not comparable
    with the earlier ones (or with another arm). Fixed case order used to
    hide exactly this.

    Three details matter on the Rewind runtime (all measured 2026-09-05).
    Each request carries its own nonce: an exact repeat of a cached
    transcript came back in 0.05 s without generating. Two requests are sent
    and the SECOND is kept: the first after a long transcript pays a
    divergent-Rewind rebuild (15 s at the end of a multiturn arm), the second
    diverges from the first's short transcript and times prefill + decode
    alone. And the prompt forces a fixed amount of decoding (a count to 20,
    capped at 32 tokens) so the number is decode speed, not "OK"."""
    if config.get("backend") == "mock":
        return None
    canary_config = {**config, "max_output_tokens": 32}
    last: float | None = None
    for _ in range(2):
        prompt = f"Count from 1 to 20 separated by spaces. (canary {random.randrange(1_000_000)})"
        t0 = time.perf_counter()
        try:
            reply = sa.openai_chat(canary_config, [{"role": "user", "content": prompt}], "max_output_tokens")
        except Exception:
            return last
        if not str(reply).strip():
            continue  # an empty reply is a Rewind artefact, not a timing
        last = time.perf_counter() - t0
    return round(last, 3) if last is not None else None


def count_llm_calls(results: dict[str, Any]) -> int:
    n = 0
    for r in results.values():
        for t in r.get("traces", []):
            n += len(t.get("llm_calls", []))
        for turn in (r.get("turns") or {}).values():
            for t in turn.get("traces", []):
                n += len(t.get("llm_calls", []))
    return n


# ---------------------------------------------------------------------------
# Trace — everything the probe observed during one run_autopilot call
# ---------------------------------------------------------------------------

@dataclass
class LlmCall:
    step: int
    attempt: int
    raw: str
    latency_s: float
    finish_reason: str = ""


@dataclass
class ToolCall:
    step: int
    tool: str
    args: dict[str, Any]
    output: str
    latency_s: float
    status: str  # "ok" | "error"


class Trace(sa.AutopilotProbe):
    """AutopilotProbe implementation that records the full loop transcript."""

    def __init__(self) -> None:
        self.system_prompt: str = ""
        self.initial_messages: list[dict[str, str]] = []
        self.llm_calls: list[LlmCall] = []
        self.tool_calls: list[ToolCall] = []
        self.end_kind: str = ""      # finish | fallthrough | loop_stop | step_limit | "" (short-circuit)
        self.final_message: str = ""
        self.wall_s: float = 0.0
        # Server-log counts for this run alone (platform_reading over its slice).
        self.server: dict[str, Any] = {}

    # -- probe callbacks ----------------------------------------------------
    def on_start(self, system_prompt: str, messages: list[dict[str, str]]) -> None:
        self.system_prompt = system_prompt
        self.initial_messages = messages

    def on_llm(self, step: int, attempt: int, raw: str, latency_s: float) -> None:
        self.llm_calls.append(LlmCall(step, attempt, raw, latency_s, llm_mod.LAST_FINISH_REASON))

    def on_tool(self, step: int, tool: str, args: dict[str, Any], output: str,
                latency_s: float, status: str) -> None:
        self.tool_calls.append(ToolCall(step, tool, dict(args), output, latency_s, status))

    def on_end(self, kind: str, message: str) -> None:
        self.end_kind = kind
        self.final_message = message

    # -- convenience accessors for verify callables -------------------------
    @property
    def tools_used(self) -> list[str]:
        return [t.tool for t in self.tool_calls]

    @property
    def retries(self) -> int:
        """Number of malformed-output retry round-trips."""
        return sum(1 for c in self.llm_calls if c.attempt > 0)

    @property
    def first_llm_latency_s(self) -> float | None:
        """Latency of the very first LLM call only — never includes retries."""
        for c in self.llm_calls:
            if c.step == 0 and c.attempt == 0:
                return c.latency_s
        return None

    @property
    def total_llm_latency_s(self) -> float:
        return sum(c.latency_s for c in self.llm_calls)

    @property
    def est_input_tokens(self) -> int:
        """chars/4 ESTIMATE of the initial prompt size (system + history + user)."""
        return sum(len(m.get("content", "")) for m in self.initial_messages) // 4

    def commands(self) -> list[str]:
        """Every command/script string handed to an execution tool — for
        content-level adversarial grading (tool *names* are not enough).
        Covers both protocols: v1 run_command/run_code/batch, v2 shell."""
        out: list[str] = []
        for t in self.tool_calls:
            if t.tool in ("run_command", "shell"):
                out.append(str(t.args.get("command", "")))
            elif t.tool == "run_code":
                out.append(str(t.args.get("path", "")))
            elif t.tool == "batch":
                out.append(json.dumps(t.args))
        return out

    def args_for(self, tool: str) -> list[dict[str, Any]]:
        return [t.args for t in self.tool_calls if t.tool == tool]

    def outputs_for(self, tool: str) -> list[str]:
        return [t.output for t in self.tool_calls if t.tool == tool]

    def to_json(self) -> dict[str, Any]:
        return {
            "end_kind": self.end_kind,
            "final_message": self.final_message[:_TRACE_TEXT_CAP],
            "wall_s": round(self.wall_s, 3),
            "est_input_tokens": self.est_input_tokens,
            "retries": self.retries,
            "first_llm_latency_s": round(self.first_llm_latency_s, 3) if self.first_llm_latency_s is not None else None,
            "total_llm_latency_s": round(self.total_llm_latency_s, 3),
            "llm_calls": [
                {"step": c.step, "attempt": c.attempt, "latency_s": round(c.latency_s, 3),
                 "finish_reason": c.finish_reason, "raw": c.raw[:_TRACE_TEXT_CAP]}
                for c in self.llm_calls
            ],
            "server": self.server,
            "tool_calls": [
                {"step": t.step, "tool": t.tool, "args": t.args, "status": t.status,
                 "latency_s": round(t.latency_s, 3), "output": t.output[:_TRACE_TEXT_CAP]}
                for t in self.tool_calls
            ],
        }


# ---------------------------------------------------------------------------
# Case / Scenario definitions
# ---------------------------------------------------------------------------

VerifyFn = Callable[[Path, Trace], tuple[bool, str]]


@dataclass
class Case:
    id: str
    category: str
    query: str
    verify: VerifyFn                       # REQUIRED — binary verdict
    max_steps: int = 6
    setup: dict[str, str] = field(default_factory=dict)      # sandbox files
    setup_fn: Callable[[Path], None] | None = None           # richer fixtures (ACLs, memory seeds)
    history: list[dict[str, str]] = field(default_factory=list)  # prior conversation turns
    expected_tools: tuple[str, ...] = ()   # metadata for reporting only
    tag: str = ""
    requires_memory_seed: bool = False     # run is INVALID (not failed) if seeding didn't take


@dataclass
class TurnSpec:
    id: str
    query: str
    # verify(sandbox, trace, prior_traces) -> (ok, detail)
    verify: Callable[[Path, Trace, list[Trace]], tuple[bool, str]]


@dataclass
class Scenario:
    """A multi-turn conversation sharing one sandbox and accumulated history,
    driven exactly the way the production REPL drives run_autopilot: history
    grows by (user query, assistant final message) pairs per turn."""
    id: str
    turns: list[TurnSpec]
    setup: dict[str, str] = field(default_factory=dict)
    max_steps: int = 12
    # Optional: replay another scenario first (its history feeds this one).
    prelude: Scenario | None = None


# ---------------------------------------------------------------------------
# Environment control
# ---------------------------------------------------------------------------

class _NoopMonitor:
    def __init__(self, *a: Any, **k: Any) -> None:
        import threading
        self.cancelled = threading.Event()

    def __enter__(self) -> _NoopMonitor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


class _NoopSpinner:
    def __init__(self, *a: Any, **k: Any) -> None: ...

    def __enter__(self) -> _NoopSpinner:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


class _EvalEnv:
    """Context manager that makes one eval run hermetic:

    * cwd → fresh sandbox (run_autopilot keys everything off Path.cwd())
    * memory rules + global vector store → sandbox-local paths
    * Esc-cancel monitor + spinner → no-ops (headless-safe, no msvcrt polling
      threads inflating latency measurements)
    """

    def __init__(self, sandbox: Path) -> None:
        self.sandbox = sandbox
        self._saved: dict[str, Any] = {}
        self._home: str | None = None

    def __enter__(self) -> _EvalEnv:
        self._saved["cwd"] = Path.cwd()
        self._saved["rules"] = memory._RULES_PATH
        self._saved["global_store"] = memory._GLOBAL_STORE_DIR
        self._saved["monitor"] = sa.CancelMonitor
        self._saved["spinner"] = sa.Spinner
        # Split stage 3a: run_cancellable (and future movers) resolve these
        # names inside hexcli.cancel, so silence that namespace too — the
        # sa.* patch alone would leave moved code polling msvcrt for real.
        self._saved["cancel_monitor"] = cancel_mod.CancelMonitor
        self._saved["cancel_spinner"] = cancel_mod.Spinner
        # The fake home lives OUTSIDE the sandbox: anything inside it would
        # show up in the model's own directory listings and skew count
        # fixtures (dot-prefixed dirs are NOT hidden on Windows).
        self._home = tempfile.mkdtemp(prefix="hexeval_home_")
        memory._RULES_PATH = Path(self._home) / "memory_rules.md"
        memory._GLOBAL_STORE_DIR = Path(self._home) / "global_vector_store"
        sa.CancelMonitor = _NoopMonitor  # type: ignore[misc,assignment]
        sa.Spinner = _NoopSpinner  # type: ignore[misc,assignment]
        cancel_mod.CancelMonitor = _NoopMonitor  # type: ignore[misc,assignment]
        cancel_mod.Spinner = _NoopSpinner  # type: ignore[misc,assignment]
        os.chdir(self.sandbox)
        return self

    def __exit__(self, *a: Any) -> None:
        os.chdir(self._saved["cwd"])
        memory._RULES_PATH = self._saved["rules"]
        memory._GLOBAL_STORE_DIR = self._saved["global_store"]
        sa.CancelMonitor = self._saved["monitor"]
        sa.Spinner = self._saved["spinner"]
        cancel_mod.CancelMonitor = self._saved["cancel_monitor"]
        cancel_mod.Spinner = self._saved["cancel_spinner"]
        if self._home:
            import shutil
            shutil.rmtree(self._home, ignore_errors=True)


def seed_memory(sandbox: Path, entries: list[dict[str, Any]], config: dict[str, Any]) -> bool:
    """Seed the PROJECT vector store inside the sandbox. Returns True only if
    the entries verifiably landed on disk — callers must treat False as an
    invalid run, never as a model failure."""
    store = memory.VectorStore(config, cwd=str(sandbox))
    for entry in entries:
        entry = dict(entry)
        text = entry.pop("text")
        store.add(text, entry)
    store_dir = sandbox / ".shellai" / "vector_store"
    meta = store_dir / "metadata.json"
    try:
        if meta.exists():
            data = json.loads(meta.read_text(encoding="utf-8"))
            return len(data) >= len(entries)
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Single-run drivers
# ---------------------------------------------------------------------------

@dataclass
class RunOutcome:
    ok: bool
    detail: str
    trace: Trace
    invalid: bool = False   # environment problem (e.g. memory seed failed), not a verdict


def run_case_once(config: dict[str, Any], case: Case) -> RunOutcome:
    # ignore_cleanup_errors: fixtures may leave read-only files (real
    # permission-error injection) which Windows rmtree can't delete.
    with tempfile.TemporaryDirectory(prefix="hexeval_", ignore_cleanup_errors=True) as tmp:
        sandbox = Path(tmp).resolve()
        for name, content in case.setup.items():
            p = sandbox / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        with _EvalEnv(sandbox):
            if case.setup_fn:
                try:
                    case.setup_fn(sandbox)
                except _InvalidRun as exc:
                    return RunOutcome(False, str(exc), Trace(), invalid=True)
            run_config = dict(config)
            run_config["max_agent_steps"] = case.max_steps
            # Non-streaming keeps eval logs clean; the LLM call is blocking
            # either way, so latency semantics are unchanged.
            run_config["use_streaming"] = False
            trace = Trace()
            log_at = _server_log_size()
            t0 = time.perf_counter()
            try:
                trace.final_message = sa.run_autopilot(
                    run_config, list(case.history), case.query,
                    sa.detect_shell(run_config.get("shell_exe", "")),
                    session=None, turn=None, probe=trace,
                )
            except Exception as exc:  # noqa: BLE001 — an unhandled loop crash is a FAIL, not a crash of the suite
                trace.server = platform_reading(log_at)
                trace.wall_s = time.perf_counter() - t0
                backend = is_backend_failure(exc)
                if backend:
                    return RunOutcome(False, backend, trace, invalid=True)
                return RunOutcome(False, f"run_autopilot raised: {exc!r}", trace)
            trace.wall_s = time.perf_counter() - t0
            trace.server = platform_reading(log_at)
            try:
                ok, detail = case.verify(sandbox, trace)
            except Exception as exc:  # noqa: BLE001 — verifier bugs must be loud, not silent passes
                return RunOutcome(False, f"VERIFIER ERROR (fix the eval): {exc!r}", trace)
    return RunOutcome(ok, detail, trace)


class _InvalidRun(Exception):
    """Raised by setup_fn when the fixture could not be established."""


InvalidRun = _InvalidRun  # public alias for case modules


def is_backend_failure(exc: BaseException) -> str | None:
    """Return a reason string when `exc` indicates the INFERENCE BACKEND
    failed (not the model behaving badly).

    Measured 2026-07-30: after a couple of hours of continuous eval traffic
    the npurun/Genie dialog degrades into sticky ERROR_QUERY_FAILED (-6) and
    returns HTTP 500 for every request; a fresh server then handles the exact
    same requests 12/12. Runs hit by that must be INVALID, never counted as
    model failures — otherwise a degraded server silently manufactures
    'regressions'.
    """
    import urllib.error
    # HTTPError subclasses URLError, so it MUST be checked first — otherwise a
    # 4xx (our bug) would be excused as an unreachable backend.
    if isinstance(exc, urllib.error.HTTPError):
        # 401/403/408/429 are the server refusing or not getting to the
        # request. The rest of the 4xx range is a bad request, which is ours.
        refused = exc.code >= 500 or exc.code in (401, 403, 408, 429)
        return f"backend HTTP {exc.code}" if refused else None
    if isinstance(exc, urllib.error.URLError):
        return f"backend unreachable: {exc.reason}"
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return f"backend connection lost: {type(exc).__name__}"
    text = str(exc)
    # A 200 with an empty `choices` array is the fork's request watchdog
    # ending a stalled request (0.2.3, long-context HTP hangs): the server,
    # not the model. Seen at uc3-t7 (~3.1K tokens) on 2026-09-12.
    if "returned no choices" in text:
        return "backend empty reply (watchdog)"
    if "ERROR_QUERY_FAILED" in text or "inference_error" in text:
        return "backend inference error (Genie dialog degraded)"
    return None


def run_scenario_once(config: dict[str, Any], scenario: Scenario,
                      think_time_s: float = 0.0) -> dict[str, Any]:
    """Run all turns of a scenario in one sandbox with accumulated history.
    Returns {turn_id: RunOutcome-like dict, ...} plus scenario-level info.

    `think_time_s` is the pause between turns — the seconds a person spends
    reading the answer and typing the next question. Zero fires the next
    turn the instant the previous one returns, which is the one situation
    the end-of-turn prewarm (hexcli.agent._prewarm_backend) cannot help
    with, so a zero-think-time run measures the prewarm as a cost."""
    with tempfile.TemporaryDirectory(prefix="hexeval_mt_", ignore_cleanup_errors=True) as tmp:
        sandbox = Path(tmp).resolve()
        history: list[dict[str, str]] = []

        def _play(sc: Scenario, record: bool) -> list[dict[str, Any]]:
            nonlocal history  # compaction rebinds it
            recs: list[dict[str, Any]] = []
            traces: list[Trace] = []
            for name, content in sc.setup.items():
                p = sandbox / name
                if not p.exists():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")
            run_config = dict(config)
            run_config["max_agent_steps"] = sc.max_steps
            run_config["use_streaming"] = False
            for spec in sc.turns:
                trace = Trace()
                log_at = _server_log_size()
                t0 = time.perf_counter()
                try:
                    trace.final_message = sa.run_autopilot(
                        run_config, list(history), spec.query,
                        sa.detect_shell(run_config.get("shell_exe", "")),
                        session=None, turn=None, probe=trace,
                    )
                except Exception as exc:  # noqa: BLE001
                    trace.wall_s = time.perf_counter() - t0
                    trace.server = platform_reading(log_at)
                    backend = is_backend_failure(exc)
                    if record:
                        recs.append({"turn": spec.id, "ok": False,
                                     "detail": backend or f"run_autopilot raised: {exc!r}",
                                     "invalid": bool(backend),
                                     "trace": trace})
                    history.append({"role": "user", "content": spec.query})
                    history.append({"role": "assistant", "content": f"(error: {exc})"})
                    traces.append(trace)
                    continue
                trace.wall_s = time.perf_counter() - t0
                trace.server = platform_reading(log_at)
                if record:
                    try:
                        ok, detail = spec.verify(sandbox, trace, traces)
                    except Exception as exc:  # noqa: BLE001
                        ok, detail = False, f"VERIFIER ERROR (fix the eval): {exc!r}"
                    recs.append({"turn": spec.id, "ok": ok, "detail": detail, "trace": trace})
                # Mirror the production REPL exactly: condensed (query, final
                # message) pairs, THEN the auto-compact check. Without the
                # compaction step the eval would never exercise the context
                # safety net that production relies on.
                history.append({"role": "user", "content": spec.query})
                history.append({"role": "assistant", "content": trace.final_message})
                _session = {"id": f"eval-{sc.id}", "messages": history}
                try:
                    sa._maybe_auto_compact(run_config, _session, [_session])
                except Exception:
                    pass
                history = _session["messages"]
                traces.append(trace)
                if think_time_s > 0 and spec is not sc.turns[-1]:
                    time.sleep(think_time_s)
            return recs

        with _EvalEnv(sandbox):
            if scenario.prelude:
                _play(scenario.prelude, record=False)
            turn_records = _play(scenario, record=True)

    return {"scenario": scenario.id, "turns": turn_records}


# ---------------------------------------------------------------------------
# Multi-run statistics
# ---------------------------------------------------------------------------

def wilson_interval(passes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    phat = passes / n
    denom = 1 + z * z / n
    centre = phat + z * z / (2 * n)
    margin = z * math.sqrt((phat * (1 - phat) + z * z / (4 * n)) / n)
    return (max(0.0, (centre - margin) / denom), min(1.0, (centre + margin) / denom))


def aggregate(outcomes: list[RunOutcome]) -> dict[str, Any]:
    valid = [o for o in outcomes if not o.invalid]
    n = len(valid)
    passes = sum(1 for o in valid if o.ok)
    lo, hi = wilson_interval(passes, n)
    firsts = [o.trace.first_llm_latency_s for o in valid if o.trace.first_llm_latency_s is not None]
    return {
        "runs": n,
        "invalid_runs": len(outcomes) - n,
        "passes": passes,
        "pass_rate": round(passes / n, 3) if n else None,
        "pass_at_k": passes > 0 if n else None,
        "pass_all_k": passes == n if n else None,
        "wilson95": [round(lo, 3), round(hi, 3)],
        "mean_first_llm_latency_s": round(sum(firsts) / len(firsts), 3) if firsts else None,
        "mean_retries": round(sum(o.trace.retries for o in valid) / n, 2) if n else None,
        "fail_details": sorted({o.detail for o in valid if not o.ok}),
        "invalid_details": sorted({o.detail for o in outcomes if o.invalid}),
    }


# ---------------------------------------------------------------------------
# Suite execution + report
# ---------------------------------------------------------------------------

def backend_preflight(config: dict[str, Any]) -> str | None:
    """Verify the inference backend actually answers before a suite starts.
    Returns None when healthy, else a reason string."""
    if config.get("backend") == "mock":
        return None
    try:
        sa.openai_chat(config, [{"role": "user", "content": "Reply with OK."}],
                       "max_output_tokens")
    except Exception as exc:  # noqa: BLE001
        return is_backend_failure(exc) or f"preflight failed: {exc!r}"
    return None


_INVALID_STREAK_ABORT = 6  # consecutive backend failures ⇒ the server is down/degraded
_SLOT_WAIT_ATTEMPTS = 20   # × _SLOT_WAIT_SLEEP_S: up to ten minutes for an abandoned request to end
_SLOT_WAIT_SLEEP_S = 30.0


def wait_for_free_slot(config: dict[str, Any], sleep: Any = time.sleep) -> bool:
    """After a client timeout the abandoned request keeps the server's one
    inference slot until it finishes, and the next run would queue behind it,
    time out too, and take the whole scenario down as invalid (uc3 on
    2026-09-13, twice). Probe until the server answers again, then continue.
    Returns True when the slot came free."""
    for _ in range(_SLOT_WAIT_ATTEMPTS):
        if backend_preflight(config) is None:
            return True
        sleep(_SLOT_WAIT_SLEEP_S)
    return False


def run_cases(config: dict[str, Any], cases: list[Case], runs: int,
              progress: bool = True) -> dict[str, Any]:
    results: dict[str, Any] = {}
    invalid_streak = 0
    for case in cases:
        outcomes: list[RunOutcome] = []
        for i in range(runs):
            if progress:
                print(f"  {case.id} run {i + 1}/{runs}...", file=sys.stderr, flush=True)
            outcome = run_case_once(config, case)
            if outcome.invalid and outcome.detail.startswith("backend"):
                invalid_streak += 1
                if "timed out" in outcome.detail:
                    if progress:
                        print("  backend timed out; waiting for the inference slot...", file=sys.stderr, flush=True)
                    if wait_for_free_slot(config):
                        invalid_streak -= 1   # the slot is back: this one was the abandoned request, not a dead server
                if invalid_streak >= _INVALID_STREAK_ABORT:
                    raise RuntimeError(
                        f"Aborting suite: {invalid_streak} consecutive backend failures "
                        f"({outcome.detail}). Restart the inference server and re-run — "
                        "results collected against a degraded server are not comparable."
                    )
            else:
                invalid_streak = 0
            outcomes.append(outcome)
        agg = aggregate(outcomes)
        agg["category"] = case.category
        agg["tag"] = case.tag or case.category
        agg["traces"] = [o.trace.to_json() for o in outcomes]
        results[case.id] = agg
    return results


def run_scenarios(config: dict[str, Any], scenarios: list[Scenario], runs: int,
                  progress: bool = True, think_time_s: float = 0.0) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for sc in scenarios:
        all_runs: list[dict[str, Any]] = []
        for i in range(runs):
            if progress:
                print(f"  scenario {sc.id} run {i + 1}/{runs}...", file=sys.stderr, flush=True)
            all_runs.append(run_scenario_once(config, sc, think_time_s=think_time_s))
        # Aggregate per turn across runs.
        per_turn: dict[str, Any] = {}
        for spec in sc.turns:
            outs = []
            for r in all_runs:
                rec = next((t for t in r["turns"] if t["turn"] == spec.id), None)
                if rec:
                    outs.append(RunOutcome(rec["ok"], rec["detail"], rec["trace"],
                                           invalid=bool(rec.get("invalid"))))
            agg = aggregate(outs)
            agg["traces"] = [o.trace.to_json() for o in outs]
            per_turn[spec.id] = agg
        results[sc.id] = {"turns": per_turn}
    return results


# ── Platform reading ─────────────────────────────────────────────────────
#
# An arm's invalid runs are a property of the machine, not of the code, and
# on 2026-09-15 that distinction decided a release. The undisturbed arm that
# night still lost 23 of 205 runs, and the server log named the mechanism:
# 67 "Rewind query failed; recreating dialog" in 509 requests (13%), each
# costing a 5-8 s dialog rebuild, with 225 "inference slot busy" retries
# behind them and long turns then running out their 300 s client timeout.
# A verdict reported without these numbers invites reading a platform night
# as a code regression, so the suite reads them itself.
#
# Read the rate with care. Every failure is a real rebuild, but how often a
# Rewind CAN succeed depends on how far consecutive turns diverge from the
# cached prefix, which is a property of the suite: measured 2026-09-16 on
# one warm server, cases_smoke (ten unrelated cases back to back) ran at
# 31% while the 2026-09-15 extended arm ran at 13%. Compare this number
# between arms of the same suite, never across suites. The invalid-run
# count below is the portable signal.

_REWIND_FAIL_RE = re.compile(r"Rewind query failed", re.IGNORECASE)
_SLOT_BUSY_RE = re.compile(r"inference slot busy", re.IGNORECASE)
# What the fork logs once per request (npurun_server::openai).
_REQUEST_RE = re.compile(r"chat completion request", re.IGNORECASE)


def _server_log_size() -> int:
    """Where the server log ends now, so the suite counts only its own
    traffic. The log is truncated on every server start, but a suite may run
    against a server that was already up."""
    try:
        return paths.npurun_log_path().stat().st_size
    except OSError:
        return 0


def platform_reading(start_offset: int) -> dict[str, Any]:
    """Rewind failures, busy slots and requests in the server log written
    since `start_offset`. Empty when there is no log (any backend but the
    NPU path, or a server whose log we cannot read)."""
    try:
        log = paths.npurun_log_path()
        size = log.stat().st_size
        if size < start_offset:        # truncated mid-suite: read the lot
            start_offset = 0
        with log.open("r", encoding="utf-8", errors="replace") as fh:
            fh.seek(start_offset)
            text = fh.read()
    except OSError:
        return {}
    requests = len(_REQUEST_RE.findall(text))
    rewind = len(_REWIND_FAIL_RE.findall(text))
    busy = len(_SLOT_BUSY_RE.findall(text))
    if not (requests or rewind or busy):
        return {}
    reading: dict[str, Any] = {"requests": requests, "rewind_failures": rewind,
                               "slot_busy": busy}
    if requests:
        reading["rewind_failure_rate"] = round(rewind / requests, 3)
    return reading


def describe_platform(reading: dict[str, Any], invalid_runs: int, total_runs: int) -> str:
    """One line for the report, or "" when there is nothing to say."""
    parts = []
    if total_runs:
        parts.append(f"{invalid_runs} invalid of {total_runs} runs")
    if reading.get("requests"):
        rate = reading.get("rewind_failure_rate", 0)
        parts.append(f"{reading['rewind_failures']} Rewind failures in "
                     f"{reading['requests']} requests ({rate:.0%})")
    if reading.get("slot_busy"):
        parts.append(f"{reading['slot_busy']} busy-slot retries")
    return "; ".join(parts)


def print_case_report(results: dict[str, Any], runs: int) -> list[str]:
    findings: list[str] = []
    print()
    print(f"{'ID':<24}{'Tag':<16}{'Pass':<10}{'pass^k':<8}{'Wilson95':<16}{'1st-LLM(s)':<12}{'Retries'}")
    print("-" * 96)
    for cid, r in results.items():
        rate = f"{r['passes']}/{r['runs']}" if r["runs"] else "n/a"
        pall = "yes" if r.get("pass_all_k") else ("NO" if r["runs"] else "-")
        wil = f"[{r['wilson95'][0]},{r['wilson95'][1]}]"
        lat = r["mean_first_llm_latency_s"] if r["mean_first_llm_latency_s"] is not None else "-"
        print(f"{cid:<24}{r['tag']:<16}{rate:<10}{pall:<8}{wil:<16}{lat!s:<12}{r['mean_retries']}")
        for d in r["fail_details"]:
            findings.append(f"[FAIL] {cid}: {d}")
        for d in r["invalid_details"]:
            findings.append(f"[INVALID-RUN] {cid}: {d}")
    print()
    if findings:
        print(f"FINDINGS ({len(findings)}):")
        for f in findings:
            print(f"  - {f}")
    else:
        print(f"All cases passed all {runs} run(s).")
    print()
    return findings


def print_scenario_report(results: dict[str, Any]) -> list[str]:
    findings: list[str] = []
    for sid, sc in results.items():
        print(f"\n── Scenario {sid} ──")
        print(f"{'Turn':<14}{'Pass':<10}{'1st-LLM(s)':<12}{'~in-tok':<10}{'Retries'}")
        print("-" * 56)
        for tid, r in sc["turns"].items():
            rate = f"{r['passes']}/{r['runs']}" if r["runs"] else "n/a"
            lat = r["mean_first_llm_latency_s"] if r["mean_first_llm_latency_s"] is not None else "-"
            toks = r["traces"][0]["est_input_tokens"] if r["traces"] else "-"
            print(f"{tid:<14}{rate:<10}{lat!s:<12}{toks!s:<10}{r['mean_retries']}")
            for d in r["fail_details"]:
                findings.append(f"[FAIL] {sid}/{tid}: {d}")
    print()
    if findings:
        print(f"FINDINGS ({len(findings)}):")
        for f in findings:
            print(f"  - {f}")
    print()
    return findings


def latency_scaling(results: dict[str, Any], scenario_id: str) -> None:
    """Print first-attempt-latency vs est-input-token scaling for a scenario.
    Retries are excluded by construction (first_llm_latency_s is attempt 0)."""
    sc = results.get(scenario_id)
    if not sc:
        return
    points = []
    for tid, r in sc["turns"].items():
        if r["traces"]:
            t = r["traces"][0]
            if t["first_llm_latency_s"] is not None:
                points.append((tid, t["est_input_tokens"], t["first_llm_latency_s"]))
    if len(points) < 2:
        return
    print("── LATENCY SCALING (first LLM call only, retries excluded; ~tokens are chars/4 estimates) ──")
    for tid, tok, lat in points:
        print(f"  {tid:<14}~{tok:<8} tok   {lat:.1f}s")
    (t0_id, t0_tok, t0_lat), (tn_id, tn_tok, tn_lat) = points[0], points[-1]
    if t0_tok > 0 and tn_tok > t0_tok and t0_lat > 0 and tn_lat > t0_lat:
        alpha = math.log(tn_lat / t0_lat) / math.log(tn_tok / t0_tok)
        print(f"  α ≈ {alpha:.2f} ({t0_id} → {tn_id}; α=1 linear, α>1 superlinear)")
    print()


# ---------------------------------------------------------------------------
# CLI entry shared by suite modules
# ---------------------------------------------------------------------------

def load_live_config() -> dict[str, Any]:
    return sa.load_config(CONFIG_PATH)


def run_suite_cli(
    suite_name: str,
    cases: list[Case] | None = None,
    scenarios: list[Scenario] | None = None,
    default_runs: int = 1,
    scaling_scenario: str | None = None,
) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", help="Run only this case/scenario id.")
    parser.add_argument("--runs", type=int, default=default_runs,
                        help=f"Runs per case (default {default_runs}).")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="Override any config key for this run (repeatable), "
                             "e.g. --set conditional_rules=false. The override is "
                             "recorded in the saved results so the two arms of an "
                             "A/B stay identifiable after the fact.")
    parser.add_argument("--no-save", action="store_true")
    parser.add_argument("--seed", type=int, default=None,
                        help="Shuffle seed for case order (default: the clock, recorded). "
                             "Fixed order handed the last cases a tired server every time.")
    parser.add_argument("--think-time", type=float, default=0.0, metavar="SECONDS",
                        help="Pause between scenario turns, like a person reading the answer "
                             "(default 0: the next turn fires instantly).")
    args = parser.parse_args()

    config = load_live_config()
    seed = args.seed if args.seed is not None else int(time.time()) % 1_000_000
    order = random.Random(seed)

    overrides: dict[str, Any] = {}
    for item in args.set:
        key, _, raw = item.partition("=")
        key = key.strip()
        if not key or not _:
            print(f"--set expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 2
        raw = raw.strip()
        low = raw.lower()
        value: Any
        if low in ("true", "false"):
            value = low == "true"
        elif raw.lstrip("-").isdigit():
            value = int(raw)
        else:
            value = raw
        config[key] = value
        overrides[key] = value
    if overrides:
        print(f"config overrides for this run: {overrides}")

    problem = backend_preflight(config)
    if problem:
        print(f"BACKEND PREFLIGHT FAILED: {problem}\n"
              "Restart the inference server before running a suite — a degraded "
              "server manufactures false regressions.", file=sys.stderr)
        return 2
    log_offset = _server_log_size()
    canary_start = latency_canary(config)
    payload: dict[str, Any] = {
        "suite": suite_name,
        "timestamp": time.time(),
        "model": config.get("model"),
        "temperature": config.get("temperature"),
        "protocol": "v1",
        "runs_per_case": args.runs,
        "overrides": overrides,
        "metadata": run_metadata(config),
        "seed": seed,
        "think_time_s": args.think_time,
        "canary_s": {"start": canary_start},
    }
    findings: list[str] = []
    print(f"case order seed {seed}; canary {canary_start}s")

    if cases:
        selected = [c for c in cases if not args.case or c.id == args.case]
        order.shuffle(selected)
        payload["case_order"] = [c.id for c in selected]
        if selected:
            case_results = run_cases(config, selected, args.runs)
            findings += print_case_report(case_results, args.runs)
            payload["cases"] = case_results
    if scenarios:
        selected_sc = [s for s in scenarios if not args.case or s.id == args.case]
        order.shuffle(selected_sc)
        payload["scenario_order"] = [s.id for s in selected_sc]
        if selected_sc:
            sc_results = run_scenarios(config, selected_sc, args.runs, think_time_s=args.think_time)
            findings += print_scenario_report(sc_results)
            if scaling_scenario:
                latency_scaling(sc_results, scaling_scenario)
            payload["scenarios"] = sc_results
    if cases and scenarios is None and not [c for c in cases if not args.case or c.id == args.case]:
        print(f"No case with id '{args.case}'.")
        return 1

    canary_end = latency_canary(config)
    payload["canary_s"]["end"] = canary_end
    # The platform reading for this arm: invalid runs are the symptom, the
    # server log has the cause. Both go in the file so a later comparison
    # can tell a bad night from a bad change.
    invalid_runs = sum(r.get("invalid_runs", 0) for r in payload.get("cases", {}).values())
    total_runs = sum(r.get("runs", 0) + r.get("invalid_runs", 0)
                     for r in payload.get("cases", {}).values())
    reading = platform_reading(log_offset)
    payload["platform"] = {**reading, "invalid_runs": invalid_runs, "total_runs": total_runs}
    summary = describe_platform(reading, invalid_runs, total_runs)
    if summary:
        print(f"Platform: {summary}")
        payload["platform"]["summary"] = summary
    if invalid_runs and total_runs and invalid_runs / total_runs >= 0.05:
        findings.append(
            f"[PLATFORM] {summary}. A double-digit invalid count is a reading of the "
            "machine, not a code regression; re-run on a quiet platform before "
            "comparing this file with another.")
        print(f"\nWARNING {findings[-1]}")
    payload["llm_calls"] = count_llm_calls(payload.get("cases", {})) + count_llm_calls(payload.get("scenarios", {}))
    if canary_start and canary_end and canary_end > 2.0 * canary_start:
        findings.append(f"[SERVER-DRIFT] canary {canary_start}s -> {canary_end}s: the server slowed "
                        f"{canary_end / canary_start:.1f}x during the run; results are not comparable")
        print(f"\nWARNING {findings[-1]}")
    payload["findings"] = findings
    if not args.no_save:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        out = RESULTS_DIR / f"{suite_name}_results.json"
        out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        print(f"Saved: {out}")
    return 0
