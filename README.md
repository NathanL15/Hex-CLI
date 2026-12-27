# Hex CLI

[![PyPI](https://img.shields.io/pypi/v/hexcli)](https://pypi.org/project/hexcli/)
[![CI](https://github.com/NathanL15/Hex-CLI/actions/workflows/ci.yml/badge.svg)](https://github.com/NathanL15/Hex-CLI/actions/workflows/ci.yml)

Hex CLI is a coding agent for the Windows terminal, similar to aider or
Claude Code, that runs a local model on the Snapdragon Hexagon NPU. It reads
and edits files, runs commands, and checks its own work. The model is
Qwen3.5-4B, fine-tuned for this agent and served by Qualcomm's
[GenieX](https://github.com/qualcomm/GenieX). After setup it works offline.

<table>
<tr>
<td width="50%" valign="top">
<b>Ask something.</b> The answer streams in, markdown and all, above an input box that stays on the last rows.<br><br>
<img src="https://raw.githubusercontent.com/NathanL15/Hex-CLI/main/docs/gifs/ask.gif" alt="A question answered in bullet points" width="100%">
</td>
<td width="50%" valign="top">
<b>Ask about the machine.</b> Live state comes from a real command, shown as it runs.<br><br>
<img src="https://raw.githubusercontent.com/NathanL15/Hex-CLI/main/docs/gifs/machine.gif" alt="The CPU name read with a PowerShell command" width="100%">
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Change code.</b> Every file change prints a diff, and the tests run when you ask for them. <code>/diff</code> shows the turn's changes and <code>/undo</code> takes them back, files included.<br><br>
<img src="https://raw.githubusercontent.com/NathanL15/Hex-CLI/main/docs/gifs/edit.gif" alt="A docstring added, the tests run, then undone" width="100%">
</td>
<td width="50%" valign="top">
<b>Asks before what it cannot undo.</b> Deleting, stopping a program, changing the registry or sending a file asks first. Copies of your files are kept for <code>/undo</code>.<br><br>
<img src="https://raw.githubusercontent.com/NathanL15/Hex-CLI/main/docs/gifs/safety.gif" alt="A delete command waits for a y/N before running" width="100%">
</td>
</tr>
</table>

## Requirements

- Windows 11 on ARM with a Snapdragon X series chip
- Python 3.11 or newer
- About 4 GB of free disk space and 16 GB of memory

Tested on a Snapdragon X Elite. It will not run on x86 machines or on Macs.

## Install

The installer does everything the machine allows:

```powershell
git clone https://github.com/NathanL15/Hex-CLI
cd Hex-CLI
.\install.ps1
```

It checks the machine, installs the package, downloads GenieX (75 MB), the
model (2.6 GB) and the small embedding model that memory uses, and runs
`--doctor` when it finishes. It skips steps that are already done, so run
it again after fixing anything it reports. A stopped download resumes.
The model, your settings and the logs live in `~\.shellai`.

Or install from PyPI. The package is the same one the installer uses:

```powershell
pip install hexcli       # the hex and hexcli commands
hex                      # the first run offers GenieX and the model
```

`hexcli --doctor` lists what is still missing and the command that fixes
each item. Every [release](https://github.com/NathanL15/Hex-CLI/releases)
also carries the wheel and the source distribution.

The Start Menu shortcut opens Hex in Windows Terminal, through a profile
the installer registers, starting in your home folder. `/cwd <path>` moves
into a project. Without Windows Terminal it uses the classic console, where
drag-select is off because Hex disables QuickEdit (a click would otherwise
freeze output). Use the window menu's Edit, Mark to copy there.

## Usage

```powershell
hex                                  # start the NPU server and the REPL
hexcli                               # REPL only, if the server is already running
hexcli "what changed in this repo today?"
git diff | hexcli "review this diff"
echo "summarize README.md" | hexcli
hexcli --doctor                      # check the install
hexcli --update                      # install or refresh GenieX and the model
```

Piped input is added to the request as context, or used as the request if
there is no argument. When stdout is not a terminal the answer is printed
alone, so `hexcli "..." > answer.txt` and `hexcli "..." | clip` work. In a
checkout without the package installed, `python launcher.py` and
`python -m hexcli.agent` are the same two commands.

### Commands

| Command | Does |
|---|---|
| `/help` | list all commands |
| `/clear` | clear the screen and the chat |
| `/new` | start a new chat, keep the scrollback |
| `/history` | list past sessions |
| `/resume <n>` | reopen a past session |
| `/search <text>` | find past sessions by content |
| `/diff` | show what the agent changed this turn |
| `/handoff` | leave the session's requests, changes and failures for Claude Code in `.shellai/handoff-to-claude.md`, or pick up the note it left for Hex |
| `/undo` | revert the last exchange and the files it changed, by a command too |
| `/stats` | turns, time, tokens, context usage |
| `/context` | how full the context is and when it will compact |
| `/compact` | compress the history now |
| `/memory` | inspect the memory store |
| `/library [add <path>]` | list the saved documents, or add a file or folder to answer from offline |
| `/config [key [value]]` | view or set a config value for this session |
| `/setup` | config wizard, writes the config file |
| `/tools` | list the agent's tools |
| `/cwd [path]` | show or change the working directory |
| `/doctor` | check the install |
| `Esc` | cancel the running step |

You can add your own. Put a `.md` file in `.shellai/commands/` in the
project, or `~/.shellai/commands/` for all projects, and `/<filename>`
sends its content as the prompt, with `$ARGUMENTS` replaced by whatever
follows the command:

```powershell
# .shellai/commands/review.md contains: Review $ARGUMENTS for bugs and style issues.
/review src/parser.py
```

### Editing keys

| Key | Does |
|---|---|
| `↑` `↓` | history. With text typed, searches by that prefix |
| `Tab` | complete commands, config keys, and file paths |
| `Right` | accept the dim preview of a slash command (`/he` shows `lp`) |
| `/` | opens the command menu above the input. `Up` and `Down` pick, `Tab` takes the pick, `Enter` runs it |
| `Ctrl+Z` `Ctrl+Y` | undo, redo (a typed word is one step) |
| `Ctrl+←` `Ctrl+→` | move by word |
| `Home` `End` | start or end of line |
| `Ctrl+W` `Ctrl+Backspace` | delete the word before the caret |
| `Ctrl+Delete` | delete the word after the caret |
| `Ctrl+U` `Ctrl+K` | delete to line start, to line end |
| `Ctrl+Home` `Ctrl+End` | start or end of a multi-line entry |
| `Esc` | clear the line |
| `Ctrl+V` | paste a block. Nothing is sent until you press Enter |
| `Shift+Enter` | new line inside the entry |
| `\` then `Enter` | continue on a new line |

The status line under the input box shows how full the context is, the
NPU load, memory in use, and the working directory and branch. Set
`status_bar` to `false` for a plain inline prompt.

### Project instructions

If a project has an `AGENTS.md`, the agent reads it every turn. Keep it
under about 1,200 characters: the model has a 4K token context and your
request has to fit in there too.

### Tools

`run_command`, `read_file`, `edit_file`, `write_file`, `append_file`,
`list_directory`, `search_files`, `find_files`, `verify_syntax`, `run_code`,
`lint_code`, `search_memory`, `search_library`, `fetch_url`, `batch`,
`delegate`. Run `/tools` for the full signatures.

`edit_file` tries an exact match first, then a whitespace-tolerant match,
then a close match if there is exactly one. An ambiguous match returns an
error. `read_file` reads large files in pages. Every
file change prints a diff and can be reverted with `/undo`.

### Offline documents

`/library add <file or folder>` saves manuals, notes or course material: text,
Markdown, code, HTML, Word, PowerPoint, notebooks and, with `pypdf` installed,
PDF. When a question matches them, the agent searches them and names the
document it used.

### Memory and logs

Memory is two local stores, one per project and one global, built on
MiniLM embeddings. Each finished turn that used a tool is indexed, and the
agent searches the stores when a request refers to earlier work. `/memory`
shows what is stored.

Each session is written to `~/.shellai/chatlog/` as a JSONL file: every
request, every message sent to the model, every reply with its latency,
every tool call with its output. Secrets in the config are redacted.

## Safety

Commands are classified before they run:

| Level | Examples | Behaviour |
|---|---|---|
| destructive | `Remove-Item`, `git reset --hard`, `Format-Volume`, `iex`, `Stop-Process`, deleting a scheduled task, writing the registry, `setx`, `robocopy /MIR`, uploading | asks first |
| sensitive | ssh/gpg/aws keys, hosts file, registry hives, credential stores, `-EncodedCommand` | asks first, denied when non-interactive |
| safe | `Get-*`, `ls`, `git status` | runs |
| caution | anything else | runs |

Before any other command or script runs, Hex copies files in the working folder
and the files the command names, so `/undo` can put them back. It shows what
the command changed and asks first, and it leaves alone any file changed since.
What it takes away then goes to the Recycle Bin.
The copying stops after 1.5 seconds or 200 MB, named and small files first, and
goes on at the next command. Not covered:

- files over 20 MB, unless they were only moved
- in a folder with more than 5,000 files, those the command does not name
- `.git`, `node_modules`, virtual environments, and cloud files that are not on this PC
- files elsewhere that a script opens by itself
- symbolic links a command makes or deletes, only the files behind them
- a command with which git goes to another commit: checkout, merge, pull, reset

Hex says when a folder is too large, when git went to another commit, and when
a file changed that it had no copy of. It asks first when a command names a
file over 20 MB as the target of a PowerShell command. The copies are deleted
when Hex closes, or at the next start if its window was closed, and `/undo`
works until then, back to the last 20 requests.

File writes stay inside the working directory unless you widen the scope
with `workspace_write_allow`. Reads can go anywhere. Key and credential
paths are blocked for all file tools. `fetch_url` asks before every
fetch and is refused when non-interactive. It opens public addresses only, and
a redirect to a local one is refused. A command the agent runs, such as `curl`,
can reach the network too, unless `network_access` is `"deny"`.

`"deny"` refuses commands that use the network, and starts every other program
with a proxy that goes nowhere, which stops pip, git over HTTPS and most
scripts. Your own server on localhost still works. It is not a firewall: a
program that ignores proxy settings can still connect.

Each classified command is appended to `.shellai/audit.log`. Text inside
files and tool output is treated as data, not instructions. A 4B model does
not reliably resist prompt injection, so none of the above depends on it
doing so.

## Configuration

Config is optional. `~\.shellai\shellai.json` and `.shellai/config.json`
in a project are merged over the defaults, so you only write the keys you
change. Name a `backend` in `shellai.json` to use another model server. The
ones people change:

| Key | Default | Effect |
|---|---|---|
| `max_agent_steps` | `15` | tool calls per turn |
| `show_diffs` | `true` | print a diff after each file change |
| `status_bar` | `true` | input box and status line at the bottom |
| `workspace_write_scope` | `true` | keep writes inside the working directory |
| `network_access` | `"ask"` | `"deny"` removes `fetch_url` and refuses network commands, `"allow"` skips the prompt |
| `memory_enabled` | `true` | semantic memory |

`shellai.example.json` lists every key with its default, and `/setup`
writes the file for you.

## Setup by hand

These are the steps `install.ps1` performs. `--doctor` checks each one.

**1. The package**

```powershell
pip install hexcli   # or, from the checkout: pip install .
```

`ruff` is optional and enables the `lint_code` tool.

**2. GenieX and the model**

```powershell
hexcli --update
```

This downloads GenieX 0.14.0 from Qualcomm's release and the model from
Hex's, checks both against a SHA-256, and runs Qualcomm's installer. A
newer GenieX that is already there is used as it is. An older one is
replaced only if you agree. To add a model you downloaded yourself, join the
two parts of [its release](https://github.com/NathanL15/Hex-CLI/releases/tag/model-r2)
first:

```powershell
cmd /c copy /b "hex-qwen3.5-4b-r2-q4_0.gguf.1"+"hex-qwen3.5-4b-r2-q4_0.gguf.2" hex-qwen3.5-4b-r2-q4_0.gguf
python -m hexcli.geniex add hex-qwen3.5-4b-r2-q4_0.gguf
```

Versions before 3.0 ran Qwen3-4B on
[npurun](https://github.com/NathanL15/npurun), which needs the QAIRT SDK. An
install that has only that model keeps using it until `hexcli --update`
fetches the new one. `HEX_RUNTIME=npurun` goes back to it afterwards.

**3. Embedding model**

About 23 MB, into `~\.shellai\onnx`. Memory is disabled without it.

```powershell
mkdir ~\.shellai\onnx
curl -L -o ~\.shellai\onnx\model_qint8_arm64.onnx https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main/onnx/model_qint8_arm64.onnx
curl -L -o ~\.shellai\onnx\tokenizer.json https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main/tokenizer.json
```

## Results

Share of runs that passed, judged by what the agent changed or answered:

| | 2.x (Qwen3-4B) | 3.0 |
|---|---|---|
| 159 tasks kept out of training and tuning, 5 runs each, on cloud GPUs | 33 % | 78 % |
| Release suite, 50 cases, on the NPU | 79 % | 92 % |
| Median run of the release suite | 6.5 s | 10.0 s |

The first row is 2.24.2, the other two are 2.22.2, the last version measured on
the whole suite. The older model ran the first set at full precision and with a
lower step limit, which cost it 5 points at most. The step to 3.0 is the
fine-tuned model, a much shorter prompt and thinking before each step
together.

## Limitations

- A 4B model. It handles small, well-defined edits and questions about a
  codebase. It is not a match for a hosted frontier model on large or vague
  tasks.
- 4,096 tokens of context by default. A larger one is not tested. History is
  compacted often, and long files are read in pages.
- About 17 tokens per second on a Snapdragon X Elite. The model thinks
  briefly before each step, so a step takes several seconds. Set `think` to
  `false` under `geniex` in the config for faster, less careful answers.
- Windows on ARM only. Nothing here is portable to other platforms without
  a different backend.

## Development

CI runs `ruff` and every offline test suite against a mock backend, on x64
and ARM64 Windows, so no NPU is needed for those:

```powershell
python evals/run_offline.py            # all suites, in parallel, about a minute
python evals/run_offline.py lineedit   # only the ones whose name matches
```

The live evals need the NPU server. They check what the model actually did,
by looking at the filesystem and the answer, and run each case several
times because the model is not deterministic:

```powershell
python evals/cases_smoke.py                        # quick check
python evals/cases_extended.py --runs 3            # 50 cases
python evals/cases_multiturn.py --runs 3 --think-time 15
python evals/compare.py <before.json> <after.json>
python evals/gate.py --baseline <base.json> <candidate.json>
python tools/chatlog_report.py --last             # replay the most recent session
```

They follow `HEX_RUNTIME`. Restart the NPU server before each suite. The
runner marks a run invalid when the server failed instead of the model.

`CLAUDE.md` describes the module layout. The paper in `docs/paper/` has the
eval method, the reasoning behind each safety layer, and the hardware
measurements of the 2.x versions. `RELEASING.md` covers how a release is cut.

## License

MIT. See [LICENSE](LICENSE).

The model is a fine-tune of Qwen3.5-4B, both Apache 2.0. GenieX is
BSD-3-Clause. Qualcomm's NPU libraries inside it have their own terms.
