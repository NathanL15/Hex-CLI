# Releasing Hex CLI

Written 2026-09-08 after ten releases in 38 days, of which the last five
were set by the npurun fork's binary and by same-day fixes (CHANGELOG,
"Releases, re-organised"). The rules below are what would have prevented
that.

## One version, one place

`hexcli/__init__.py` holds `__version__`. `pyproject.toml` reads it
(`[tool.hatch.version]`), `agent.VERSION` re-exports it, the chat log and
`--version` print it, and the README does not restate it. CI runs on `v*`
tag pushes and fails when the tag does not equal `v<__version__>`.

## Numbering

- **Patch**: fixes with no model-facing change and no change to what the
  launcher hands the server. Console, grader, docs, installer.
- **Minor**: features; any change to `hexcli/prompts.py`; any change to the
  launcher's environment or to the runtime config keys it writes
  (`prompt_stable_prefix`, `prompt_split`, `NPURUN_*`); a bump of
  `REQUIRED_NPURUN`; a change to how history is represented (behind a
  config flag first, with the multi-turn arm, then the default flipped in
  its own minor release).
- **Major**: a model or runtime-generation change. Nothing else. 3.0.0 is
  kept for something on that scale, such as a fine-tuned model (owner,
  2026-10-11).

2.5.1 shipped a prompt change and a rewritten eval gate as a patch while
2.6.1 shipped 24 lines as a patch; under this rule 2.5.1 would have been
2.6.0.

## The model and GenieX

`hexcli/geniex_setup.py` names both downloads: GenieX's setup from
Qualcomm's release and the model from a release of its own (`model-r2`), each with its size and SHA-256.

- A new model is a major release. Publish the GGUF first, as a prerelease
  `model-<name>` with the parts under 2 GB (`<file>.1`, `<file>.2`) and
  `MODEL-LICENSE.txt`. Give the file a new name: an install compares names to
  know it is out of date. publish.yml skips tags that do not start with `v`.
- Run the Install check workflow on the branch, which installs from those public
  files on a clean machine, before the `v` tag exists.
- A new GenieX version needs the gate below on the NPU. Bump
  `geniex.REQUIRED_GENIEX`, the address, the size and the checksum together.
- Never move or replace a published model file. Older installs point at it.

## The fork binary (the npurun path)

npurun lives in its own repository, [NathanL15/npurun](https://github.com/NathanL15/npurun)
(branch `hexcli-fork`), with its own tags and releases and the prebuilt
`npurun-arm64.exe` attached there. Hex CLI releases carry the wheel, the source distribution and no binary.

- A fork change ships as a fork release first (`vX.Y.Z` on the fork, binary
  attached, fork CHANGELOG section). It needs no Hex release unless Hex has
  to change to use it.
- Hex pins the build it is written for in `launcher.py`
  (`REQUIRED_NPURUN`). Bump it in the Hex release that needs the new build;
  `--doctor`, the launcher and `hexcli --update` enforce it.
- Never bump `REQUIRED_NPURUN` past a fork release that does not exist yet.

## The gate

Always, before the tag:

1. `ruff check hexcli/ evals/ training/ tools/` clean, `python evals/run_offline.py` green (CI).
2. `python evals/cases_smoke.py` on a fresh server: 10/10.

**The smoke set is ten gate-set cases (2.22.1).** Until then it held
`factual-1` and `agentic-2`, at 79 % and 75 % over 24 runs on two trees, plus
`agentic-3` and `lint-1`, so unchanged code scored 10/10 about half the time.
`SMOKE_SET` in `evals/cases_smoke.py` now names ten cases from
`evals/gate_set.json` with no missed run in the two pinning arms or the 16
arms since. A miss there is worth reading. Re-run the failing case alone at
ten runs before deciding anything, and do not re-roll for a green.
2.12.0 shipped after exactly that check — smoke 8/10, both failures
re-measured at 8/10 and 8/10 against recorded 79 % and 75 %, p = 0.57 and
p = 1.00. The durable fix is to hold the smoke suite to the same standard
as the gate set: only cases that never miss belong in a pass/fail bar.

The live suites follow `HEX_RUNTIME`; without it they use the runtime the
launcher would.

When the release changes the binary, the model, GenieX, `REQUIRED_NPURUN`, the launcher's
environment, the runtime config keys, compaction, or the prompt — also:

3. `python evals/cases_extended.py --runs 3` (5 when the prompt text changed) on a fresh server, then
   `python evals/gate.py --baseline <b1> --baseline <b2> <candidate>`: PASS,
   rechecks included.
4. `python evals/cases_multiturn.py --runs 3 --think-time 15` on a fresh
   server, compared with `evals/compare.py` against the last arm: no case
   at 3/3 lost.
5. `python tools/backend_bench/stall_rate.py --user-tokens 800 --n 20
   --max-tokens 400` on AC power under the launcher's environment: at most
   one hang in twenty. On GenieX, the same count over the server on port 11436.

Steps 4 and 5 exist because 2.4.0 (silent empty replies, a multi-turn
effect) and 2.6.0 (hangs at 3K context) both passed the extended suite.
Restart the server before each suite; a server that has run for hours
degrades and looks like a regression.

## Steps

1. Move the CHANGELOG `Unreleased` section under `## X.Y.Z — YYYY-MM-DD`.
2. Set `__version__` in `hexcli/__init__.py`.
3. Commit `Release X.Y.Z` and push the branch. Wait for the remote CI run
   on `main` to be green before tagging: the runner is not the development
   machine (its temp folder is an 8.3 short name, `C:\Users\RUNNER~1\...`,
   which is how 2.7.0 shipped a path bug that 797 green local tests never
   saw). Then tag `vX.Y.Z` and push the tag. CI must be green on the tag.
4. `gh release create vX.Y.Z --title vX.Y.Z --notes-file <the changelog
   section>`. Publishing the release runs `.github/workflows/publish.yml`,
   which builds the wheel and the source distribution, attaches both to
   the release and publishes them to PyPI (`pip install hexcli`) through
   trusted publishing: the `hexcli` project on PyPI names this repository,
   that workflow file and the `pypi` environment as its publisher, so no
   token exists anywhere. The npurun binary is not attached; it lives on
   the fork's releases. Check the Publish run is green; `workflow_dispatch`
   with the tag re-runs it for a release that was published without it.

A release that exists to fix the previous release is a gate that was
skipped. If the fix is needed, ship it, then add the case that would have
caught it to the gate.
