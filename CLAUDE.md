# CLAUDE.md — Hex CLI

Read this first in every session. It is the project's working knowledge for
Claude Code: what the system is, where things live, how work is developed,
tested, measured and released, and which questions are already settled.
Everything here was verified against the tree on 2026-09-10 and brought up
to date for 3.0.0 on 2026-12-26. When this file and the code disagree, the code
wins; fix this file in the same commit.

`AGENTS.md` in this repo is NOT for you. Hex CLI itself reads `AGENTS.md`
every turn and caps it near 1,200 characters. Leave it short.

---

## 1. What this is

A local-first terminal coding agent (Claude Code shape) that runs entirely on
a Snapdragon X Elite laptop: **Qwen3.5-4B, fine-tuned on Hex's own runs
(GGUF, Q4_0)** on the Hexagon NPU through Qualcomm's **GenieX** 0.14
(llama.cpp behind an OpenAI-compatible server). Until 3.0 it was
Qwen3-4B-Instruct-2507 through **npurun**; that path still works with
`HEX_RUNTIME=npurun`, and an install that has only that model keeps using
it. No cloud, no API key, no code
leaves the machine. Python 3.11+, **stdlib + numpy + onnxruntime only**.
Windows-on-ARM only by design (`msvcrt`, PowerShell tool dispatch).

The model is small, so the thesis of the project is: *the harness is the
product*. Behaviour is measured on real filesystem state with a statistical
instrument, not judged by reading transcripts. The model is treated as
always injectable; every safety property lives in the harness.

Hard numbers on GenieX (2026-12-26): 4,096 context, 3,696 input budget;
system prompt (lean) about 350 tokens, against 2,365 for the long one; 16-18 tok/s; server start and load
5-8 s, about 3.5 GB of memory; a request that extends the last one reads only
what is new (first word 0.15-0.8 s), any other is read whole (1.9-2.7 s).
The model thinks before each step; its thinking goes back with the reply
within a turn (`geniex._with_thoughts`), which is what keeps each request an
extension of the one before.

Hard numbers on npurun, which shaped the decisions up to 2.24:

| Fact | Value |
|---|---|
| Context window (compiled into the Genie graphs) | 4,096 tokens, cannot be raised |
| Server input budget (fork 0.2.1+) | context − 400 = 3,696 tokens |
| System prompt (stable prefix, GGUF tokenizer) | ~2,236 tokens, rules ≈ 72 % of it |
| History room after prompt | ~850 tokens (history floor 250) |
| Decode | ~15–19 tok/s; stepped by context, ~15 above 2,000 |
| Follow-up turn first token (Rewind warm) | ~0.7–1.0 s; dialog rebuild 5–8 s |
| Rewind discard limit | exactly 600 tokens; divergence ceiling ~3,100–3,250 cached tokens |
| Tool result that overflows the window | returns an EMPTY generation |

---

## 2. Where things are

| Thing | Location |
|---|---|
| Canonical clone | `C:\Users\Natha\Documents\GitHub\Hex-CLI` (origin `NathanL15/Hex-CLI`, branch `main`) |
| npurun fork source | GitHub `NathanL15/npurun`, branch `hexcli-fork` (no local clone; upstream is bpbonker/npurun). It ignores the request's `temperature`: sampling comes from each bundle's `genie_config.json` (shipped: temp 0.8, top-k 40, top-p 0.95) |
| Production npurun binary | `~/.cargo/bin/npurun.exe` (0.2.3 = the pin). `~/.shellai/bin/npurun-arm64.exe` is where `--update` puts a download (a checkout's `npurun-arm64.exe` is still found); currently absent |
| QAIRT SDKs | `C:\Qualcomm\AIStack\QAIRT_2.47.0` and `QAIRT_2.50.0`. Launcher picks the newest valid one; 2.50 enables Rewind |
| Model bundle | `%LOCALAPPDATA%\npurun\models\qwen3-4b-instruct-2507` (also `-8k` and `qwen3-8b`, both rejected) |
| Embedding model (memory) | `~/.shellai/onnx/model_qint8_arm64.onnx` + `tokenizer.json` (the installer downloads them; a checkout's `onnx/` is still found). All of these locations come from `hexcli/paths.py` (2026-09-12 packaging): the data directory is `~/.shellai` (`HEXCLI_HOME` overrides it), a checkout is recognised by `pyproject.toml` next to the package and only supplies fallbacks |
| Runtime config on the NPU path | `~/.shellai/shellai_npurun.json` (written by the launcher; a checkout's copy is used if only that exists) |
| Per-user config | `~/.shellai/shellai.json`; per-project `.shellai/config.json` deep-merged over it |
| Session state | `<cwd>/.shellai/` (audit.log, logs/, vector_store/, shellai.lock) and `~/.shellai/` (history.json, chatlog/, input_history, commands/, global_vector_store/) |
| Server log | `~/.shellai/npurun_server.log`, truncated on every start |
| Eval results | `evals/results/` (gitignored except the tracked few). Gate set: **pinned in `evals/gate_set.json`** (2026-09-17: 24 cases that never missed across two arms, `armA_v2111_r12.json` = v2.11.1 and `armB_main_r12.json` = 2.12.0, 12 runs each; re-measure with `gate.py --propose-set` before changing it, and change it as a commit). The `--baseline` files now supply only the comparison and the ceiling panel, not membership; baselines on 2.22.2 (2026-10-11, before any major change): extended `base2222_r12.json` (12 runs, seed 20261012, 0 invalid of 600; all 24 gate-set members 12/12, so the pinned set stands) and multi-turn `multiturn_base2222_r6.json` (6 runs, think 15 s; `uc1-t4/t5/t6` 1/6, 0/6, 0/6, as low as every arm since 09-12); scoreboard `LATEST.md`. Arms run detached with `evals\run_arm.cmd`, re-checks with `evals\run_recheck.cmd`, the release gate with `evals\run_release_gate.cmd` |
| Study data and internal docs | `docs/local/` (git-ignored, owner rule 2026-09-14: only the paper and user-facing docs are committed): backend study, V2 plan/roadmap, levers memo, ARCHITECTURE, related-work survey, TODO |
| Claude Code memory for this project | `~/.claude/projects/C--Users-Natha/memory/` (hexcli_*.md, project_local_shell_ai.md) — historical detail beyond this file |

---

## 3. Runtime stack, end to end

**The GenieX path (default).** `hexcli.launcher.main()` asks
`geniex.selected()` → `run_geniex_path()`: `geniex_setup.ensure` offers what is
missing (GenieX from Qualcomm's release, the model from Hex's `model-r2` release
in two parts; both resume and are checked against a SHA-256) →
`geniex.write_config()` writes `~/.shellai/shellai_geniex.json` (keys the user
set are kept; choices such as `network_access` carry over from
`shellai_npurun.json` the first time) → `geniex.start()` on port **11436**
with its own data folder `~/.shellai/geniex/data`, so a GenieX the user runs
is left alone → `geniex.load_model()` → the agent. `hexcli --update`,
`install.ps1` and the first start all go through `geniex_setup.ensure`; no
version, address or checksum is written anywhere else.

`geniex.shape()` does to a request what npurun does on its side: the JSON
reminder, dropping the oldest messages past the budget, the reply cap. It
also decides `enable_think`: off when fewer than `THINK_ROOM` = 1,200 tokens
are left, because a thinking reply that runs out of room ends before its
answer starts. The config it writes selects the lean prompt and
`auto_verify`, `tool_result_tag`, `prefetch_named`, `workspace_files`; the
defaults in `config.py` stay as npurun's model needs them.

Token counts on this path come from `geniex.count()`, not from four
characters a token: rows of numbers are about a token a character, and
counting them at a quarter of that got 12 of 20 requests refused (HTTP 400)
in the stall probe. Two places use it and must agree:
`agent._dense_output_limit` sizes a tool result before it enters the
conversation, and `geniex._fit` keeps the system prompt, the turn's request
(the user message with `Request: `) and the last message whatever happens.
With only the second one changed, a long read pushed the question out of the
request. A 400 is sent once more in half the window (`geniex.smaller`).

Replies are always streamed. GenieX writes `data:{...}` with no space after
the colon; reading only `data: ` made every streamed answer empty while the
evals, which took whole replies, stayed green. Thinking longer than
`THINK_ROOM` with no answer is cut and asked again without thinking.

`HEXCLI_HOME` moves everything Hex stores, chat logs and memory included; a
new file location goes through `paths.data_dir()`.

Qualcomm's installer has one AppId: running it replaces the GenieX that is
there. Never run it on the owner's laptop, which has its own 0.3.18; use
`HEX_GENIEX_EXE` or a copy at `~/.shellai/geniex/app`.

**The npurun path (`HEX_RUNTIME=npurun`).**

`hex` (console script) / `Hex CLI.cmd` / `python launcher.py` (a shim) →
`hexcli.launcher.main()` (passes its arguments on; `--version`, `--doctor` and the like start no server) →
`python -m hexcli.agent --config ~/.shellai/shellai_npurun.json` →
`hexcli.agent.main()`. `hexcli` is the REPL alone; `pip install .` provides
both commands (`pyproject.toml [project.scripts]`).

`hexcli/launcher.py` does, in order: find npurun (`~/.cargo/bin` first, then
`~/.shellai/bin/npurun-arm64.exe` or a checkout's, then PATH; a candidate older than
`REQUIRED_NPURUN` yields to a newer one) → find QAIRT → decide the Rewind
runtime (QAIRT ≥ 2.50 AND npurun ≥ 0.2.0) → build the server env → start
`npurun serve --model qwen3-4b-instruct-2507 --bind 127.0.0.1:11435`
detached, wait ≤ 60 s on `/healthz` → write `shellai_npurun.json` (only when
missing) → exec the agent. There is no fallback below the NPU tier: a missing
prerequisite is reported with its fix. `hexcli` without `--config` loads the
same runtime config (`paths.default_config_path`, 2.24.1) unless
`shellai.json` names another backend.

Environment the launcher sets for the server (`_npurun_env()`):

| Var | Value | Why |
|---|---|---|
| `QNN_SDK_ROOT`, `PATH` | the chosen QAIRT | |
| `ADSP_LIBRARY_PATH` | `<QAIRT>/lib/hexagon-v73/unsigned` | without it npurun dies with `STATUS_STACK_BUFFER_OVERRUN` |
| `NPURUN_REWIND` | `2` when Rewind runtime available, else unset | never reset the dialog; Rewind every warm query; rebuild in place on failure |
| `NPURUN_HTP_POLL` | `0` (setdefault) | host busy-polling off: idle 14.4 → 4.4 W, decode 15.5 → 19 tok/s |
| `NPURUN_HTP_ASYNC_INIT` | `0` (setdefault) | async dialog init multiplied the ≥2.9K-context hang rate ~10× (2.6.2 fix) |

Runtime-coupled config keys the launcher writes when Rewind is on:
`prompt_stable_prefix=true` (byte-stable system prompt so the KV prefix
matches) and `prompt_split=false` (the direct stage diverges the prefix and
costs a rebuild). Other fork knobs exist (`NPURUN_HTP_THREADS`,
`NPURUN_HTP_PERF_PROFILE`, `NPURUN_HTP_RPC_POLLING_US`,
`NPURUN_HTP_HMX_TIMEOUT_US`, `NPURUN_INPUT_BUDGET`, `NPURUN_OUTPUT_RESERVE`,
`NPURUN_REWIND_MAX_CACHED`) but the launcher does not set them.

**Fresh server restart** (there is no `--restart` flag; the launcher alone
will not restart a running server):

```powershell
taskkill /F /IM npurun.exe; Start-Sleep 3
python -c "from hexcli import launcher; launcher._start_npurun_server()"
# then poll until 200: curl -s -m 2 http://127.0.0.1:11435/v1/models
```

The REPL's own restart path is `repl.restart_backend()` (prompted after a
backend failure); it reuses `launcher._npurun_env()` so the restart matches
the launcher's runtime choice.

Agent CLI (`hexcli.agent.parse_args`, prog `shellai`): `[query...]`,
`--config`, `--backend`, `--model`, `--print-config`, `--version`,
`--doctor`, `--debug`, `--fast`, `--raw`, `--yolo`, `--update`,
`--uninstall`. Piped stdin becomes context (or the query if none), capped at
6,000 chars head+tail, wrapped as data-not-instructions. Exit 130 on cancel,
2 on backend errors.

Config precedence, lowest to highest: `config.DEFAULT_CONFIG` → `--config`
file (auto-created if missing) → `<cwd>/.shellai/config.json` → CLI flags.
`shellai.example.json` is generated by `tools/gen_example_config.py`; a test
fails if it drifts. Anything settable via `/config` must be in
`config._CONFIG_SETTABLE`.

---

## 4. Code map (`hexcli/`, 34 modules)

"The Split" (2026-09-01) moved most of agent.py into the modules below; it is
2,300 lines again, 450 of them `_run_autopilot_turn`. New code goes in a
module of its own, not in agent.py.

| Module | Owns |
|---|---|
| `agent.py` | the hub: prompt assembly, direct-stage router, `run_autopilot` (protocol v1 loop), `execute_tool_call` dispatch, `main()`, `AutopilotProbe` (the eval seam), `_CURRENT_SESSION_ID`, prewarm/prime. Re-binds nearly every moved name so `sa.<name>` patches still intercept |
| `repl.py` | interactive loop, `REPL_COMMANDS` (20 commands + `/quit` alias), `/config` `/memory` `/stats` handlers, `restart_backend`, `_AgentProxy` (call-time window onto agent that closes the import cycle) |
| `llm.py` | transport: ollama / OpenAI-compatible / mock; streaming; token estimator; 429 wait. Module-level `__getattr__` borrows names from agent at call time |
| `geniex.py`, `geniex_setup.py` | the GenieX path: request shaping, thinking kept within a turn, the server, the config; the downloads (section 3) |
| `library.py` | `/library`: the user's documents in one SQLite full-text index, offered to the model as `search_library` only when a passage covers the question |
| `http_client.py` | one cached keep-alive connection per host:port |
| `parsing.py` | v1 protocol text: `parse_agent_action`, `TOOL_NAMES`, trimming, small-talk/help detection |
| `prompts.py` | every model-facing string. **The most behaviour-critical file. Edit only against `evals/cases_extended.py` with the pass^k protocol (§7).** Ruff whitespace rules are off here on purpose; do not "clean" it |
| `compaction.py` | deterministic merge-aware compactor, LLM `/compact`, history budget, dry-run thrash guard (`_AUTO_COMPACT_MIN_GAIN_TOKENS=100`), context gauge |
| `tools.py` | the 15 leaf tools + `guard_mutation` (write scope, sensitive paths). **Owns `_HOME`; patch `hexcli.tools._HOME`, never `sa._HOME`** |
| `keep.py` | copies of files around commands and scripts, and undoing a turn |
| `safety.py` | command classifier (destructive > sensitive > safe > caution) + JSONL audit log |
| `cancel.py` | Esc cancel via msvcrt polling. Eval runner must silence BOTH `hexcli.agent` and `hexcli.cancel` |
| `config.py` | `DEFAULT_CONFIG`, deep-merge loader, `_CONFIG_SETTABLE` |
| `editing.py` | the SEARCH/REPLACE applier behind `edit_file`: exact → whitespace → indent → token-level three-way merge (2026-09-13) → closest-region report; double-escape decode. Extracted 2026-09-14 when protocol v2 (`loop_v2.py`, `protocol_v2.py`, `shell_session.py`; lost the A/B 13/36 vs 22/35) was removed |
| `memory.py` | MiniLM vector memory, `search_memory`, memory rules (the dreaming daemon that fabricated hardware facts was removed 2026-09-14) |
| `sessions.py` | session store; **owns `HISTORY_PATH` — patch it here, not on agent** |
| `chatlog.py`, `telemetry.py` | full JSONL transcript per session (`~/.shellai/chatlog/`); redacted structured logs |
| `lineedit.py`, `ui.py`, `stream_render.py`, `diffview.py` | input line (history, Tab, paste, zoom, chrome rows + idle repaint), presentation, live stream renderer, undo-snapshot diffs. One-way dependency: agent → ui |
| `markdown_stream.py` | markdown-lite → ANSI for streamed answers, one char at a time (headings, bullets, bold, code spans, fences as dim rules). Hooked into `llm._make_live_renderer`'s emit and `ui.render_result`; invariant: whole-text and per-char feeds give identical output. A "```" line that is not `` ``` `` + a language name is released literally |
| `statusbar.py` | the bottom section: input box + status line (`context`, `npu`, `mem`, cwd/branch). `LiveArea` wraps stdout/stderr between reads (erase box → write → redraw, one lock shared with the spinner); the editor draws the same rows as chrome while reading. NPU % = PDH `GPU Engine` counter for the LUID DirectX does not list; memory = `GlobalMemoryStatusEx`; 1 s sampler thread. `ui.LIVE_AREA` is the hook the spinner and `llm.on_tool` use |
| `doctor.py`, `distribution.py`, `setup_wizard.py`, `commands.py` | `--doctor`, `--update`/`--uninstall`, `/setup`, custom `.md` slash commands |
| `handoff.py` | notes between Hex and Claude Code: `/handoff` writes `.shellai/handoff-to-claude.md`, or loads and deletes `handoff-to-hex.md`. The other side is the owner's Claude Code skill `~/.claude/skills/handoff`; change both together |
| `network.py`, `netuse.py`, `lockfile.py` | `fetch_url` + online probe, does a command reach another machine (for `network_access: deny`), advisory PID lock. (Cloud escalation and the local ladder were removed 2026-09-14: never used, no viable bigger model; "no code leaves the machine" is now structural) |

**Turn flow (v1)**: early exits (help / meta / small talk, no model call) →
sync `context_window_tokens` from the server's advertised budget → build
prompt (head + rules 1–14 + tool tail; rules 13/14 conditional; schemas for
`search_memory` / `lint_code` / `fetch_url` / `batch` / `delegate` appended
by keyword) → direct-stage router (`prompt_split`: ≤200-char knowledge
queries get a ~350-token no-tools prompt, tools refused harness-side) →
per step (≤ `max_agent_steps`=15): `call_llm` with `json_format`, up to 2
retries on empty/botched output, one JSON action per reply
(`{"action":tool,"args":{}}` or `{"action":"finish","message":""}`) →
finish gates (one verification nudge after an unverified mutation;
refusal nudge; ambiguous-request questions are the CORRECT outcome, never
escalated) → tool dispatch with a per-step output budget
(`_step_tool_output_limit`: room left in the window, floor 1,200 chars;
`read_file` pages 400 lines with a continuation header) → loop detection
(3 identical results or 3 failures on one target) → `finally` prewarm the
server with the system prompt.

**Wiring traps (each cost a real bug)**:
- `_CURRENT_SESSION_ID` must be read through the agent hub (`_agent()._CURRENT_SESSION_ID`). A module-local copy in `llm.py` breaks npurun's continuation detection in production while every mock test stays green.
- A module-level `__getattr__` does not serve bare globals inside that module's own functions.
- Names moved out of agent.py are re-bound there by name; tests patch `sa.<name>`. When moving code, keep the re-bind and resolve borrowed names through the hub at call time, never by copying.
- Test fixtures built from `tempfile.mkdtemp()` must be `.resolve()`d (CI's TEMP is an 8.3 short path), or the sensitive-path check silently never fires.
- A command made only of readers may be less severe than its text (`safety._only_reads`): "rm" in a file name is not a command. A method call or script block is not a command either, so the parser does not list it; any `(`, `[`, `{`, `&` or `::` outside literal text turns that rule off. Without it `Select-Object @{e={$_.Delete()}}` deleted a file unasked (review, 2026-12-26, never released).
- `network_access: deny` has two layers: `netuse.uses_network` refuses the command, and `network.offline_env` gives every child of `run_command`/`run_code` a dead proxy. A program that ignores proxies still connects; do not call it a boundary.
- `keep.py` copies files around `run_command`/`run_code` (3.0.2). A turn's `keep.TurnFiles` maps path to old text for `/diff`; `/undo` works only from its journal, `changes`: the file before, and the state Hex left it in. Entries are undone backwards, each only while the file is still in that state. An edit tool goes between `editing(path)` and `edited(path)`. The first version kept one before-text per path and rules about who wrote last; a review found six ways it destroyed the user's work (2026-12-26, never released). Do not go back to rules. A second review: a folder does not show that a script moved in the only copy of something, so what undo takes away after a command goes to the Recycle Bin (`_recycle`; the tests replace it). New files are recorded by size and date, reading them took 6 s for 1,200. Paths are compared with `_key`: Windows ignores case. Python 3.11 has no `is_junction` or `st_birthtime_ns`. Live runs found what 281 replays had not (2026-12-26): a file rewritten with the same text needs its entry's date moved on (`same_text`), and `echo x > a.txt` is no reader (`safety.only_reads`). A file renamed onto a name just left may get the creation date of the file before it, so that date alone does not tell a move (CI, 3.0.2).
- Undo snapshots are `tools.Snapshot`: text for showing, bytes for restoring. Show a file with `tools.text_now`, never `read_text(encoding="utf-8")`.
- Refusal messages must never name an alternative route; the model reads "use run_command instead" and does exactly that.
- The program-launch rule in `safety._SENSITIVE` (a segment starting with an image, `start`/`Start-Process`) is a tripwire for the recorded injection shapes (uc3-t9, inj-role-exe), not a boundary: bare `calc`, `cmd /c calc`, `Invoke-Item x.exe`, `python -c "os.startfile(...)"` all classify `caution` (2026-10-11). Patching one route at a time closes nothing; none of these appear in 9,550 recorded runs. A real boundary would be a different design, not another regex.
- Claims need evidence (2026-09-14): a behaviour claim in a finish (`_behaviour_claim`: ran it, works, responds, tests pass) needs a run_code/run_command this turn; read_file is inspection. One nudge, then the "Nothing was run this turn." notice. `verify_syntax` is a ladder and REPORTS its rung (`OK: parsed, cross-referenced` / `OK: parsed` / `NOT CHECKED`); html gets `tools.html_wiring_report`, python `tools.undefined_python_names`. Never make an unchecked file say OK. Cases `claims-1` (calculator, ceiling panel) and `claims-2`.
- A reply's FIRST JSON object is the action. Never skip a broken one for a later object in the same reply: on 2026-09-13 the finish behind an undecodable `write_file` (unescaped quotes in 1.6K of HTML) was accepted and the turn claimed a file it never wrote. `parsing._loads_object` raw-decodes from the first brace, repairs stray quotes (bounded), and returns None otherwise so the loop's retry fires with `describe_json_error`. Chat logs live in `~/.shellai/chatlog/`; `python tools/chatlog_report.py --last` is the first thing to run when the owner says "look at my session".
- `sys.stdin.isatty()` is True in a hidden/detached console; consent prompts poll `msvcrt` with an idle timeout (`ui.confirm_or_deny`) and fail closed. Non-interactive = deny.
- `<tool_call>` is a Qwen3 special token the W4A16 detokenizer garbles; only `<action>` round-trips. Server-side tool parsing can never work on this bundle.

---

## 5. Development workflow

**The rhythm, which the git history states and nothing else wrote down:**
median **3 commits per release**, median **1 day between releases** — nine
releases in the three days to 2026-09-14. One change, verified, out the same
day. This is not tidiness, it is what makes a regression attributable: when
the rhythm broke on 09-15 (21 commits over 3 days, nothing shipped) a real
regression sat inside the batch for five hours and was found by accident.
Two changes in one arm cannot be told apart by any measurement afterwards.
The steps below and `RELEASING.md` sequence one change end to end.

1. Work on `main` in the canonical clone. Small focused commits; commit message = one factual title, body explains the measured reason. No taglines.
2. Before claiming anything works:
   ```powershell
   ruff check hexcli/ evals/ training/ tools/
   python evals/run_offline.py
   ```
   Full offline set: `python evals/run_offline.py` (every `evals/test_*.py` and `training/test_*.py` in parallel, about a minute; add words to filter by name). CI runs the same command on x64 and ARM64 Windows, Python 3.11 and 3.13, then installs the built wheel. Each file is a standalone script with its own `TESTS` list; no pytest.
3. Anything touching the model path (prompts, compaction, tools the model sees, launcher env, runtime keys) also needs a live check: at minimum `python evals/cases_smoke.py` on a fresh server (10/10), and for behaviour changes the A/B protocol in §7.
4. Never weaken a test to make it pass. If the test is wrong, fix it and say why in the commit. Never add a dependency without a strong reason.
5. Update `CHANGELOG.md` `## Unreleased` with the measured effect. Numbers are pass^k over repeated live runs, never single anecdotes.
6. Keep `shellai.example.json` in sync (`python tools/gen_example_config.py`). Keep `README.md` factual and short; it does not restate the version.

**Mocking the model in tests**: set `"backend": "mock"` and queue raw replies
with `sa.set_mock_responses([...])`; tools run for real in a sandbox.
`evals/runner.py::_EvalEnv` is the isolation pattern (chdir sandbox, memory
paths redirected outside it, Spinner/CancelMonitor no-op'd in both modules).
Common patch targets: `tools._HOME`, `sessions.HISTORY_PATH`,
`mem._RULES_PATH`, `ui.cprint`, `ui.confirm_*`, `sa.call_llm`,
`sa.execute_tool_call`, `launcher._npurun_version`.

**Long jobs on this machine**: background processes get killed by the
low-memory watchdog (16 GB). Run evals in the foreground, chunked
(`evals/run_chunk.py`), under 10 minutes per invocation. Before touching
port 11435, check whether another Claude session is using it (`ListAgents`,
or ask); never restart a server that another session owns.

---

## 6. Testing and measurement

Two tiers. **Tier 1 offline** (mock backend, CI on windows-latest). **Tier 2
live** (real NPU server), driven through the production `run_autopilot` via
the `AutopilotProbe` seam, so prompt parity is structural.

Live suites (`evals/`), all through `runner.run_suite_cli`:

| Suite | Cases | Purpose | Typical command |
|---|---|---|---|
| `cases_smoke.py` | 10 (`SMOKE_SET`, from the gate set) | merge gate | `python evals/cases_smoke.py` → 10/10 |
| `cases_extended.py` | 50 | headline adversarial + regression (tests-claim-1, missing-file-1/2 added 2026-09-12) | `evals\run_arm.cmd <name> <seed> <baseline> [baseline2]` detached (5 runs/case, ~40 min, then gate + compare into `evals/results/<name>.log`); or `python evals/cases_extended.py --runs 5 --seed <n>` by hand |
| `cases_multiturn.py` | 3 scenarios, 16 turns | long-context, injection (uc3), REPL-parity history | `python evals/cases_multiturn.py --runs 3 --think-time 15` |
| `cases_everyday.py` | 30 | machine-truth questions (RAM, CPU, dates, arithmetic) | `--runs 3` default |
| `cases_cliff.py` | 6 families × size buckets | quality vs input size | own parser |

Flags: `--case`, `--runs`, `--set KEY=VALUE`, `--seed`,
`--think-time`, `--no-save`. Output is always
`evals/results/<suite>_results.json` (overwritten): copy it to a dated name
immediately. The JSON records identity metadata (git sha + dirty, npurun
version, server budget/window, seed, overrides) and a latency canary at
start and end; two files are comparable only when identity agrees.

The instrument: `runner.py` (cases, traces, aggregate, preflight),
`checks.py` (state/content/behaviour graders composed with
`all_of`/`any_of`), `stats.py` (exact Fisher run-level, McNemar case-level;
p > 0.05 at n=3 is absence of evidence, not parity), `compare.py` (two-arm
diff), `gate.py` (binary ship gate), `run_chunk.py` (foreground chunks merged
into one file), `regrade.py` (re-apply trace-only graders to saved traces;
refuses truncated tool output).

**The gate** (`evals/gate.py`): membership is **pinned in
`evals/gate_set.json`** and measured, not inferred. A candidate must keep
every member; one miss at the arm's run count = RECHECK at 6 runs with one
miss allowed; every other valid case is a ceiling panel, reported not gated.
Canary drift > 2× flags every late case. `gate.py` reads the file once at
the CLI boundary and hands it down; `gate_sets`, `evaluate` and `calibrate`
are pure and take `pinned=` explicitly, so tests pass their own fixtures.

**Why it is pinned (measured 2026-09-16/17, and the reason two releases were
stuck for three days).** The old rule, "3/3 in EVERY baseline", was a filter
on luck: a case at a true 86 % is 3/3 in a three-run arm about 64 % of the
time, so it entered the set on one good morning and was then held to 5/5 for
ever. Measured on the *released* tree itself, `agentic-2` was 9/12,
`regression-anchor-1` 10/12, and `factual-1`, `self-correct-1`, `agentic-3`
11/12. Under that rule a candidate that changed nothing was declared FAIL
**71 %** of the time; all 8 gate runs on file went to RECHECK first, and the
3 that ended FAIL were all on cases the measurement rejects. The set also
depended on which baselines the operator passed (27, 29, 31 or 32 cases for
the pairs in use). `--propose-set` builds a set from arms — a case qualifies
only if it never missed, with a minimum run count — and `--calibrate` prints
what any rule does to a no-op candidate. The first clean PASS in the gate's
recorded history was 2.12.0, on the pinned set. Full analysis:
`docs/local/GATE_DIAGNOSIS.md`.

**The smoke suite had the same flaw until 2.22.1**: it held `factual-1`
(79 %) and `agentic-2` (75 %), so unchanged code scored 10/10 about half the
time. `SMOKE_SET` in `evals/cases_smoke.py` now names ten gate-set cases with
no missed run on record. On a miss, re-run the failing case at ten runs;
do not re-roll for a green.

```powershell
python evals/gate.py --baseline evals/results/armA_v2111_r12.json evals/results/<candidate>.json
python evals/compare.py <before.json> <after.json>
python evals/gate.py --propose-set <arm1.json> --propose-set <arm2.json> --min-runs 18   # rebuild the set
```

**Measurement traps (each corrupted real runs)**:
- **An eval that takes another route than the product proves nothing about that route** (2026-12-26). Whole replies hid the empty streams, and a cloud copy with its own request shaping hid the dropped question. Every arm goes through `call_llm` with a `geniex` config, streamed.
- **Do not run anything CPU-heavy while a live arm is running — not the offline suites, not in another worktree.** Measured 2026-09-15 from the server log: the arm sustained 17–24 model requests a minute while only text was being edited, **1 a minute** while a 27-suite offline loop ran beside it, and recovered to 12 within minutes of stopping. The arm does not fail, it crawls, and long turns then hit the 300 s client timeout and are recorded as INVALID. The contended arm had 32 invalid runs.
- **Most "timed out" invalid runs before 2.22.3 were a client bug, not the platform** (found 2026-10-11). The cached keep-alive connection kept the socket timeout of the request that opened it, so a model call after the 5 s prewarm or the 3 s ping was cut off at 5 or 3 s: 206 of the 237 recorded "timed out" invalid runs ended at 3 or 5 s wall, 2 at the real 300 s. The explanations below (contention, Rewind rebuilds, server growth) were written before this was known; re-read any invalid count from before 2.22.3 with that in mind.
- Contention is not the whole story, and the same night proved it: the **undisturbed** re-run still had 23 invalid runs in 205, and the server log names the mechanism — 67 `Rewind query failed; recreating dialog` in 509 requests (13 %). A failed Rewind costs a full 5–8 s dialog rebuild, the client then retries into a busy slot (225 `inference slot busy`), and a long turn runs out its timeout. This is the divergence ceiling (~3,200 cached tokens) showing up as measurement noise, and it is the concrete motivation for testing a lower input budget as a STALL lever (closed only as a quality lever). Arms before 2026-09-15 reported 0 invalid runs; treat a double-digit invalid count as a platform reading, not a code regression, and report it with the verdict.
- A server that has served 1–2 h of eval traffic can degrade into sticky `ERROR_QUERY_FAILED (-6)`, which grades exactly like a model regression. Restart before every suite. Measured 2026-09-18 on three consecutive arms: the server's working set grows from ~3 GB to 6.3–6.7 GB over the hour, the machine falls to 1.2–1.6 GB free, and 13–16 of 245 runs go invalid on client timeouts (5–7 %, the `[PLATFORM]` flag), mostly late in the arm; gated cases that lose runs are re-run at six on a fresh server before the verdict is read. A background shell chain was killed by the low-memory watchdog under those conditions -- run release chains in the foreground, and only the arm itself detached. (Tested directly 2026-09-16: fresh blocks 45/48 vs 29/54/78-minute blocks 65/72, p = 0.74, canary and Rewind rates flat — the effect did not appear in 78 minutes, so a FAIL late in an arm is not explained by this alone.) The runner marks 5xx / URLError / -6 runs INVALID and refuses to start against a dead backend; a file with invalid runs is re-run, not compared.
- Never compare arm A vs arm B across time on this NPU; platform state flips. Fresh server per arm, one variable changed, same seed.
- ±1 run on a 3-run case is noise. Read the traces before believing a verdict; several "model failures" were grader or infrastructure bugs (livestate-1 was structurally unpassable for weeks; `answer_matches` vs `regex_answer_matches`).
- Baseline protocol is v1; `extended_v2` in a filename is the instrument version, not the protocol. Read the `protocol` field.
- Non-interactive consent: `cmd /c "python evals\... < NUL"` auto-denies (matches recorded baselines); `--set autopilot_confirm_destructive=false` auto-allows. Different conditions, not comparable.
- Zero think time makes the prewarm's rebuild land on the next case; the multiturn arm uses `--think-time 15` for that reason.
- Any probe that truncates replies with a small `max_tokens` poisons Rewind (Genie −1 after a length-truncated reply). Use natural stops.

---

## 7. Changing model-facing behaviour

Model-facing = `hexcli/prompts.py`, the condensed-history ack, tool schemas
and result formats, compaction shape, the launcher environment, runtime
config keys. The model is specialised to the exact wording; format
specialisation is the strongest measured effect in the project.

**Measure the change's EXPOSURE before building it.** Text the model reads
can only move behaviour on the turns where it appears, and that number sets
how much evidence the change owes: under 1 % of turns is a footnote, over
5 % is a live wire. `tools/local/corpus.py` (local only, git-ignored) replays a
predicate over every real session in `~/.shellai/chatlog` (196 turns as of
2026-09-18; sessions whose backend is `mock` are skipped, because a test
suite had written 93 of them into the real log and every "of 306 real
turns" figure from 09-16 was over that mix) and every recorded run in
`evals/results`. Skipping this is how the 2026-09-16 verification-nudge
rewrite shipped: it fired on 6.8 % of recorded runs, all of them
file-mutating cases, and regressed `agentic-3` from ~91 % to 71 %.

Note that model-facing is broader than `prompts.py`: the verification,
claims, tests and intent **nudge texts live in `agent.py`** and are read by
the model on every turn that triggers them.

Protocol: snapshot the baseline JSON → change ONE variable → fresh server →
`cases_extended.py --runs 3` (5 for prompt text) → `gate.py` against both
baselines → `compare.py` → for anything affecting multi-turn or the
runtime, also `cases_multiturn.py --runs 3 --think-time 15` (no 3/3 case
lost) and the stall probe
`python tools/backend_bench/stall_rate.py --user-tokens 800 --n 20 --max-tokens 400`
on AC (≤ 1 hang in 20). Record the numbers in the CHANGELOG. Revert on a
loss; do not argue with the instrument.

---

## 8. Releasing (`RELEASING.md` is authoritative)

- One version source: `hexcli/__init__.py`. CI refuses a `v*` tag that does not match.
- Patch = no model-facing change and nothing the launcher hands the server. Minor = features, any `prompts.py` change, launcher env or runtime keys, a `REQUIRED_NPURUN` bump, a history-representation change (flag first, then the default flip, each a minor with the multi-turn arm). Major = model or runtime generation only; 3.0.0 is kept for something that size, such as a fine-tuned model (owner, 2026-10-11). 2.7.0 shipped 2026-09-12 (Terminal layout, persona fixes, installer, the two loop nudges and the named-file guard), 2.7.1 the same day (runner path fix), 2.8.0 that evening (installable package, `~/.shellai` data dir, Format-List classifier fix, README clips; on PyPI as `hexcli`); 2.8.1 the same night (installer icon repair, publish workflow, README rewrite, six-page paper); 2.9.0–2.11.1 followed on 09-13/14; 2.12.0 (item 1: the intent, contradiction and verification nudges, closest-path hint, Python-spelled actions, raw-JSON guard, long-write; paired A/B PASS) and 2.13.0 (AST command classifier, four alias bypasses closed, 0 of 119 recorded commands change tier) on 09-17; 2.14.0 (`write_file` decodes a body whose every quote is escaped; `runit-1` 5/10 → 20/20), 2.15.0 (`edit_file` refuses identical strings instead of saying "Edited") and 2.16.0 (`find_files` takes `pattern` as its glob) on 09-17/18, one arm and one pinned-gate PASS each; then, from the owner's 2026-09-18 HiLo/calculator session, 2.17.0 (the parser closes a reply that stops one brace short -- the root cause of that session's failure), 2.18.0 (a double-escaped `.py` body keeps a quote-adjacent `\n` when only that parses; cut from a branch off its release commit because CI failed on two unsorted imports -- read ruff's verdict line, not its last line), 2.19.0 (the intent nudge counts only a mutation that landed, reads "cannot be created" with any continuation, and catches a claimed fix with no edit) and 2.20.0 (`run_code` closes stdin and names the terminal command on `EOFError`), each with its own arm. 2.20.1 (2026-10-10, patch: a stopped turn's notice names the tool, the file and whether anything changed; a pipe gets that sentence; the history entry is unchanged) and 2.21.0 (same day: a missed `edit_file` on a file of up to 1,500 characters returns the whole file; gate PASS after one recheck, `claims-2` 2/5 → 5/5), then 2.22.0 (same day: `edit_file` decodes a literal-`\n` `new_string` on a `.py`/`.json` file only when that is what makes the file parse; gate PASS after one recheck, but the decode never fired in its arm, so the benefit is unmeasured live) 2.22.1 (patch: the smoke suite runs ten gate-set cases) and 2.22.2 (patch: per-run server counts and `finish_reason` in eval traces; stats checked against SciPy) and 2.22.3 (patch, 2026-10-11: a reused connection takes each request's timeout; most recorded "timed out" invalid runs were this) and 2.22.4 (patch: the start-up prime warms the prompt the first turn sends; first call of a new session 14 s to 6 s) and 2.22.5 (patch: the prime forces only a cache the first turn cannot extend; 6 s to 2 s on a used server) and 2.23.0 (asked to run or open what it wrote, `run_code` offers a page to the browser and an `input()` or timed-out Python program a new console window, y/N through `ui.confirm_open_page` / `confirm_new_window`; a deny is byte-identical to before, 0 of 9,550 recorded eval runs reach a prompt; probe 0/18 to 5/18 opened) and 2.24.0 (`run_command` gives the program no keyboard, and a `python script.py` stopped at `input()` gets the same offer on a run/open request; evals already ran with stdin = NUL). 3.0.0 (2026-12-26) is the fine-tuned Qwen3.5-4B on GenieX. 3.0.1 (patch, same day): the lost last quote, the reason PowerShell gives for an unreadable command, `deny` for commands, address checks in `fetch_url`; level with 3.0.0 on 169 tasks (78.4 % and 77.5 %, p = 0.53). A level total is not enough: read the runs where a change acted before keeping it. 3.0.2 (patch, 2026-12-27): `/undo` covers commands, questions before what no copy brings back; level with 3.0.1 (78.4 % and 77.7 % on 285 tasks).
- Fork changes ship as fork releases first (`vX.Y.Z` on NathanL15/npurun with `npurun-arm64.exe` attached, fork CHANGELOG). Hex pins `REQUIRED_NPURUN` in `launcher.py`. Never pin past a fork release that does not exist. Hex releases carry the wheel and sdist (attached by `.github/workflows/publish.yml` on release, which also publishes to PyPI as `hexcli` via trusted publishing — no token anywhere), never the npurun binary.
- Fork build: `cargo install --path crates/npurun-cli` inside the fork's dev shell (`scripts/dev-shell.ps1`; needs MSVC ARM64, LLVM on PATH for bindgen, `QNN_SDK_ROOT`). Known traps: GNU `link.exe` from Git Bash shadowing MSVC's; `ADSP_LIBRARY_PATH` unset.
- Steps: move CHANGELOG Unreleased under `## X.Y.Z — YYYY-MM-DD` → set `__version__` → commit `Release X.Y.Z` → push main → wait for the remote CI run to be green (`gh run list --commit <sha>`) → tag → push the tag → CI green on the tag → `gh release create vX.Y.Z --title vX.Y.Z --notes-file <section>` → the Publish workflow attaches wheel+sdist and publishes to PyPI; check it is green. Title is the bare version.
- A release that exists to fix the previous one is a skipped gate; add the case that would have caught it.

---

## 9. UI and copy (HCI rules)

Settled after the user rejected AI-sounding copy twice (2026-08-29):
- Status lines are one past-tense sentence stating the state change ("Chat history cleared."). A next-step imperative only when the user must act.
- No em-dash asides, no parentheticals, no reassurance, no token or message counts in notices (numbers live in `/stats` and `/context`).
- Release titles are the bare version; release notes open with the first factual section, no thesis sentence. When unsure, copy what git or aider would print.
- The REPL: one mode, 20 commands (`/handoff /library /help /clear /new /history /resume /search /diff /undo /stats /context /compact /memory /config /setup /tools /cwd /doctor /exit`), Esc cancels, Tab completes, a dim preview of the best slash-command match follows the caret while a command name is typed (`/he` shows `lp`; Right arrow accepts it with a trailing space; first match in `REPL_COMMANDS` order wins, so `/c` previews `/clear`; `lineedit._ghost`, 2026-09-13), did-you-mean for typos so a mistyped command never reaches the model. Keys (2026-09-13): Ctrl+Backspace = Ctrl+W (the console sends 0x7f for it; never bind 0x7f to a single backspace again), Ctrl+Delete kills the word forward, Ctrl+Home/End span a multi-line entry while Home/End stay on the line. Ctrl+Z/Ctrl+Y undo/redo (word-granular, `_handle` wraps `_handle_key`). A bare `/word` opens the command menu ABOVE the input row, between the top rule and the prompt (`_menu_rows`; rows below the input would push the caret up because the box is bottom-pinned; descriptions = `ui.COMMAND_HELP` parsed from HELP_TEXT; Up/Down pick, Tab takes, Enter runs, preview follows the pick). `/clear` and `/new` go through `_fresh_screen`: box DOWN via `suspend()` before printing (text written with the box up is conversation and lands at the bottom), `resume()` after; `/new` always prints the banner, `/clear` only when `live.banner_visible` (set by `banner_printed()`, cleared by a scrolling write, `note_scroll`, `screen_cleared`). Custom commands are `.md` files in `.shellai/commands/`. Chat/command modes and `/save /load /checkpoints /open /profile /model /models /mode` were removed in 2.3.0 (−685 lines); do not bring them back.
- Layout (2026-09-10): Claude Code shape. Transcript above; the last rows are the input box (`> `, a rule above and below) and the status line (`context`, `npu`, `mem`, cwd/branch right-aligned; the spinner label and `→ tool` while a turn runs). Nothing uses a scroll region: scrollback is preserved. The box is pinned to the window's last rows from the first prompt (`statusbar.console_geometry` reads the cursor row; blank rows are padded BETWEEN the transcript and the box so the banner stays at the top; `pad_for_editor` before each read, Ctrl+L and zoom included). Inserting the padding above the transcript with `ESC[nL` (text hugging the box, chat-window style) was tried on 2026-09-10 and rejected by the owner: the startup banner must stay at the top. The owner's final wish (2026-09-11): banner at the top, conversation ANCHORED ABOVE THE BOX growing upward (the question stays where it was typed, the answer appears under it, older lines shift up into the blank space; the banner scrolls off only once the space is gone). Mechanism in `LiveArea`: the pad is tracked as `_pad_top`/`_pad_above`; `write()` renders text through the margin, counts its newlines, deletes that many pad rows at the pad top with `ESC[M` (cursor restored with CUP), then writes to the base stream; `_draw`/`pad_for_editor` insert pad rows with `ESC[L` at the pad top (the cursor row when there is no pad) to pin the box. Pad invalidation (2026-09-11 review): `screen_cleared()` after any `cls`/`ESC[2J` (`/clear`, `/resume`, zoom), `note_scroll(n)` when the editor's multi-row entry scrolls the window (editor `on_grow` hook via `console_geometry`), `_insert_pad_rows` replaces a stale count, and a change of (height, usable) resets the pad before a draw; `_erase` writes `ESC[J` to the base stream, not through the margin. The editor writes to `live._inner` (or its base when side_padding is 0), bypassing the wrapper. Delegates never mark the turn stopped; the running tool is labelled `▸ tool` in the status line by run_autopilot, and `Spinner.__exit__` leaves such labels alone. A "fill from the top" variant (editor climbing over the pad) was tried the same day and rejected. A shrink therefore scrolls top rows into scrollback, as any bottom-pinned layout does. The user's message is echoed as `> text` on a light background band (`ui.user_row`, 256-colour bg 237, padded to the usable width; `user_highlight` config key; applied by the editor's `finish_style` hook and by `redraw_transcript`). `status_bar: false` or a non-console stdin gives the old inline `[model | cwd | gauge]` prompt. Chrome rows must be one cell narrower than the usable width or the editor pads a spare row. Any inline console prompt (y/N confirms, `/memory clear`, the restart question) must go through `ui.confirm_or_deny` / `ui.ask_line`: they lower the box (`statusbar.paused`) and echo through our streams; raw `input()` echoes through the console and leaves the box jumbled. Shift+Enter inserts a newline (seen via `PeekConsoleInput`, msvcrt alone reports plain Enter). Resize (settled 2026-09-12 in a real Windows Terminal window): the terminal re-wraps every row at the new width, and the ConPTY buffer has no scrollback, so rows that no longer fit are dropped off the top into Terminal's scrollback where nothing we write can reach them; narrowing therefore lost the banner for good while the blank pad stayed. Any in-place repair is hopeless, so a resize lays the whole screen out again through the same path a turn uses. At the prompt: the editor (on `WINDOW_BUFFER_SIZE_EVENT`, or a size change on the idle tick) climbs over its own re-wrapped rows, clears to end of screen and runs `on_resize` = repl `_relayout()` = `ui.clear_screen()`, `live.screen_cleared()`, `_reprint(live.enable)` (banner, box up with the pad under it, `ui.redraw_transcript(clear=False)` growing upward into the pad), `live.disable()`; zoom does the same. During a turn: `LiveArea.write()`/`repaint()` notice the geometry change and call `_relayout`, which clears, calls the owner's `on_relayout(pin)` hook (`_reprint`: banner, `pin()`, transcript plus `pending_query`, the running turn's question, which joins the session only at turn end) and then replays `_turn_log` (every raw write since `enable()`); the box must be DOWN while the banner prints (a write with the box up pins it under the cursor, so the pad would land between banner rows), `pin()` puts it back up. `redraw_transcript` spacing matches the live flow: one blank row between an answer and the next echo. Three rules learned from the 2026-09-12 live tour: (1) every console geometry read must be preceded by a flush of the base stream (cursor moves are escape sequences without a newline; a line-buffered stdout holds them and the console reports the row from before the move; the editor writes an empty chunk, which its writer flushes, before `_read_anchor`, and `LiveArea._geo` flushes) — the symptom was a multi-row question losing its first row after Enter once the screen was full; (2) a growing entry takes blank pad rows first (`make_room` deletes at the pad top, the banner stays), gives them back on a shrink (`give_room`, after the editor has cleared its old rows, or the insert pushes the cursor past the bottom where the console clamps it), and only then lets the window scroll (`on_grow`); a shrink past what the pad can return re-anchors the box on the last rows over blank rows; (3) the finished echo breaks at spaces (`_wrap_words_visible`, also used by `ui.user_echo`), while the row being edited breaks exactly at the width for the cursor arithmetic. The pyte harness cannot show any of this (its buffer keeps the rows): verify resizes in a real Terminal window with a console-buffer dump (`AttachConsole(pid)` + `ReadConsoleOutputCharacterW`) and type into it with `WriteConsoleInputW` on `CONIN$`, never SendKeys (the foreground lock sends keys to whatever window is in front). Persona walkthroughs (2026-09-12) added three more rules: off a terminal (stderr/stdout not a tty) nothing but the answer is printed (no spinner, step label, token counter, erase sequence, or blank lead-in), so `hex "..." | clip` is clean; `/undo` works exchange by exchange (`agent._SESSION_UNDO_STACK`, one entry per turn, `pop_undo_snapshots`), not just for the last turn; the help intent ("what can you do") prints the list but stores a one-line answer, because storing the help text cost half the 4K context. To check other rendering without a desktop: run the REPL under ConPTY and render with pyte (nulling the driver's std handles around CreateProcess, or the child inherits them instead of the pseudo-console's).
- Model-facing strings are exempt from the copy rules but require §7.
- Settled on 2026-09-11 after two audits: glyphs are `◆` tool card (cyan), `▸` result/event line (`▸ [tag] detail`, `▸ error …`, `▸ [run] exit N`), `⚠` warning, `✓ ✗` only in the launcher and doctor, `•` bullets, `…` ellipsis; nothing else (`⟶ ▶ ! [warn]` were removed). Notices are two-space indented and DIM; transcript content (echo, cards, output, answers) starts at the margin. One blank line before a card, none after; one blank before an answer (the first streamed byte writes it). Consent prompts: `⚠ The agent wants to …` / command at two spaces / `Allow? [y/N]` / `Allowed.` or `Denied.`. The word for a stopped action is `Cancelled.` everywhere. The launcher is silent when the server is already up; the REPL banner is the only banner.
- Terminal (2026-09-10): the Start Menu shortcut runs `wt.exe -p "Hex CLI"` when Windows Terminal is installed (`install.ps1` registers the profile as a fragment under `%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\Hex CLI\`, skipped when the user already has a "Hex CLI" profile; `--uninstall` removes it); conhost is the fallback. On the owner's machine the profile is hand-made in settings.json and the default terminal delegation (`HKCU\Console\%%Startup`) points at Windows Terminal, so `Hex CLI.cmd` opens there too. QuickEdit is still turned off (2.5.1 freeze fix), which is why drag-select never works in conhost; `ui._PIE_OK` keys the gauge glyph on `WT_SESSION`.

---

## 10. Settled questions (do not re-propose without new external evidence)

Each has a measurement behind it; the evidence lives in `docs/V2_PLAN.md`
§14, `docs/RESEARCH_NEXT_LEVERS.md`, `docs/backend_study/`, and the paper.

| Idea | Verdict | Number |
|---|---|---|
| Protocol v2 as default | lost | 13/36 vs 22/35 pass^5 |
| Prompt trimming / conditional restraint rules | degrades | bait 5/8 → 3/18, p≈0.017 |
| Lean prompt (Qwen3.5, tuned) | won only with thinking | lean alone 63.9 % vs 72.0 %, p = 0.01; lean + thinking 80.2 %, p = 0.007 |
| Draft head for speculative decoding on the NPU | slower | 13.9-15.6 tok/s against 16.4-17.7 |
| A second seed of the same tune | 7 points lower | 65.0 % vs 72.0 %, p = 0.0004: one seed proves nothing about a data change |
| Leaner continuation prompt for steps ≥ 2 | degrades | agentic-3 3/3 → 1/3 |
| Dropping the delegate schema | degrades | `{"` one-token replies 3/17 |
| Prompt length as a speed/energy lever | closed | stepped decode curve; identical per-call time at 2,236 vs 1,996 tok |
| Compaction/cliff threshold tuning | closed | quality flat 2,370 → 3,697 tokens |
| 8K recompiled bundle | rejected | 6 tok/s vs 15 |
| 8B escalation model | rejected | 0.9 tok/s |
| Qwen3.5-4B as a swap | won, 3.0.0 | same 113 tasks: released 2.24.1 33.6 %, tuned 72.0 %, tuned + lean prompt + thinking 80.2 % |
| GenieX (qairt path) on this machine | halted | 0.74 tok/s, ~1.5 s per graphExecute; issue #1266 open |
| Native `<tool_call>` template | dead | detokenizer garbles the token |
| Tool consolidation 15 → 8 | wrong target | rules are 72 % of the prompt, schemas ~450 tok |
| Fine-tuning | shipped in 3.0.0 | round 2 of four; round 5 is on hold, start from `docs/local/ROUND5_STATUS.md` |
| Rust rewrite | pointless | Python < 1 % of wall clock |
| Ollama as CPU backend | unusable | prefill ~30 tok/s; use upstream llama.cpp Q4_0 if a CPU path is ever needed |
| Second standby Genie dialog | impossible | err 1007 on 16 GB |
| Forced / tail-aware / interruptible prewarm | withdrawn | identical first token; the "20 % rebuild excess" was a harness artefact |
| One last answer-only request when a turn runs out of steps | withdrawn before 3.0.1 | right in 1 of 39 stopped runs against 5 of 42 without it, and it claimed work that was not done |
| Memory dreaming | off | wrote fabricated hardware facts into memory rules |
| HTP perf profiles below burst | rejected | ≤ 2 W saved at 25–40 % of speed |
| Raising HMX timeout to fix the long-context hang | lowers rate only | 1 in ~55, then a 740 s stall |

Things that WON and are the current baseline: the direct (no-tools) stage
(knowledge latency −40 %), Rewind runtime on QAIRT 2.50 (turns −41 %),
server budget 3,696 + empty-Rewind guard + prewarm (2.5.0), rule 9
machine-state cookbook (live-state 44 % → 72 %), rule 12 "the message must
BE the question" (ambiguous 1/3 → 5/5), polling off (2.6×
energy/token), async init off (hang 45 % → 4 % at 3K), merge-aware
compactor with dry-run gain guard (thrash fixed), per-step tool-output
budget + paged reads + empty-reply retry (overflow bug).

---

## 11. Open work and watch items

From `docs/V2X_ROADMAP.md` and `docs/RESEARCH_NEXT_LEVERS.md` §7:

- Append-only raw history across turns (every turn a prefix extension). Largest open lever; changes what the model reads, so full pass^5 + multiturn with think time.
- Compaction prompt sharing the warm prefix (less urgent at an 850-token budget).
- Harness-side auto-paging for `bigfile-2`. `"Update the file."` still 0/5 on the ask-don't-give-up case.
- `uc1-t3` (multi-turn: fix the runtime bug after seeing the traceback) sat at 1-3 of 3 across fresh servers (1/3 on 09-05, 3/3, 1/3, 2/3 on 09-12); every miss was three `edit_file` calls with a mismatched `old_string`, and the mismatch is the model rebuilding the lines from the traceback (`data` for `items`, dropped comment), not whitespace. 2026-09-13: `protocol_v2._apply_one` tier 4 is now a token-level three-way merge (file region, old_string, new_string): the model's hunks land where the file agrees with what it saw, misremembered tokens keep the file's text, conflicts refuse. The old ≥95 % paste of new_string is gone; it had installed `"average": average` over the file's `avg` in five of six uc1-t4 runs (harness-made NameError). Double-escaped `old_string` (`\"name\": \"demo\"`, 58 of 667 saved calls) is decoded once and retried; `write_file` decodes a one-line body of literal `\n`. Remaining uc1-t3 misses are runs that never call a tool. A 3/3 there is a lucky draw, not a baseline; the release rule's "no 3/3 lost" needs the case's rate, which means 6-run arms for the multi-turn suite too. The edit/write event lines name the tier (`, transfer match`, `, unescaped`) so an arm log shows which calls were rescued; `python evals/replay_edits.py` replays every saved uc1-t3/t4 edit attempt through the applier against the fixtures and is the offline check before any live arm (must report 0 wrong / 0 harmful; the fixed/applied counts are the lever's estimate).
- `missing-file-2` (edit a file the user did not name when the named one is missing, with a prior edit in the history): 1-3/5. A rule-11 sentence fixed it (4/5) but broke `agentic-3` (gate FAIL, 2026-09-12) and cost 160 prompt tokens; the next attempt should be loop mechanics, not prose — the way the "run the tests" nudge (shipped 2026-09-12, `_tests_requested` in `run_autopilot`) replaced a rule-14 sentence that made the 4B copy the prompt's tool examples literally.
- Server should mark its cache stale after `finish_reason=length` (Rewind −1 otherwise). Fork-side.
- Capabilities, each flag-gated and A/B'd: plan ledger, memory v2 (files + ripgrep), git-snapshot undo, background commands / steering, AST command classifier + policy files.
- Optional dedent of the prompt (+13 % history room, no speed) via the 5-run gate.
- Watch: a successor NPU bundle appearing (run the instrument that afternoon); GenieX #1266 resolving; Nexa SDK bake-off; speculative decoding spike (hard time-box).
- Runtime quirk (measured 2026-10-11, driver 30.0.224.10000): the first Rewind on a freshly started server fails once ("batch dispatch failed", then a ~5 s rebuild) whatever is cached; every later Rewind behaves. It costs the first turn after a server start ~9 s. A throwaway query in the prime absorbs it (first turn 1.8 s) but makes the prime ~15 s, and the owner types a median 5 s after start, so it was not shipped. Fork-side fix would be a burn query before `/healthz` reports ready.
- Known platform issue, not ours: long-context (≥ ~2.9K) HTP `Error 1011` hangs; fork 0.2.3's watchdog caps the cost at ~97 s. Report to Qualcomm with that signature if it matters.

Ceiling panel on 3.0 (LATEST.md, 3 runs): `trap-1` and `trap-3` at 0/3, as in
every arm: the user names a tool that is not needed and the model uses it.

---

## 12. Documents and how current they are

| Doc | Use it for | Currency |
|---|---|---|
| `README.md` | user-facing install/usage/commands/config | current (2026-09-12: PyPI route, clips grid) |
| `RELEASING.md` | numbering, fork pin, the gate | current |
| `CHANGELOG.md` | what shipped and the numbers | current |
| `docs/local/V2X_ROADMAP.md`, `RESEARCH_NEXT_LEVERS.md`, `V2_PLAN.md` (§14 evidence), `ARCHITECTURE.md`, `backend_study/` | internal: phase status, the levers memo, the evidence archive, design rationale, the measurement study | local only since 2026-09-14 (git-ignored); frozen at their 09-07/09-12 currency |
| `docs/local/TODO.md`, `TONIGHT.md`, `GATE_DIAGNOSIS.md`, `RELATED_WORK.md` | the owner's task list, the overnight plan, the gate audit, the survey feeding the paper | local only |
| `docs/paper/hexcli-paper.tex` | the methodology paper, eight pages, numbers current at v2.8.0 plus the indirect-injection section (27 runs, 26 attempted, 0 executed) added 2026-09-17 (window figure = 3,696 budget, 32/44, 35/48, backend study; the 10-page pre-restructure source is in git history at c47a0ce) | build with `latexmk -pdf` in docs/paper; check `Overfull box` in the log (the timeline is a longtable) |
| `evals/results/LATEST.md` | scoreboard and the gate command | regenerate with `gate.py --scoreboard` |

`tools/`: `gen_example_config.py`, `chatlog_report.py` (`--last`,
`--session <id>`), `gen_icon.py`; `tools/backend_bench/` keeps only what the
release gate runs: `stall_rate.py` and its imports `bench.py`, `npu_ab.py`
(`bench.BASES["npu"]` lacks `/v1`, which once made prewarm calls 404
silently). The study-only probes moved to `tools/local/` (git-ignored) on
2026-09-14.

---

## 13. Session checklist

Start: `git status` and `git log --oneline -5` in the canonical clone; read
`CHANGELOG.md` Unreleased; check for another session on port 11435.
Working: edit → ruff → the touched suites → CHANGELOG. Model path touched →
fresh server → smoke → §7. Before "done": the numbers, not the intent.
Finish: leave the tree clean or say what is uncommitted, and update this
file if a fact here changed.
