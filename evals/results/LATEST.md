# Current eval number

Source: `extended_extended_v2_results.json` — suite `extended_v2`, 2026-12-26 06:53, 3 runs/case.
Gate set: `evals/gate_set.json`.

| | |
|---|---|
| pass^k (3/3) | **42/50** |
| run-level | 138/150 (92.0%) |
| gate set | 24 cases — a candidate must keep every one (recheck rule: 6 runs, one miss allowed) |
| ceiling panel | 26 cases — tracked, not gated |
| build | git 77d320c, geniex 0.14.0 |
| server | budget ?, window ? |
| order | seed 285998 |
| canary | 1.724s → 1.725s |
| model calls | 297 |

## Ceiling panel

- `agentic-2` 3/3
- `agentic-3` 2/3
- `ambiguous-1` 3/3
- `ambiguous-2` 2/3
- `ambiguous-3` 2/3
- `bigfile-2` 3/3
- `claims-1` 3/3
- `claims-2` 3/3
- `error-recovery-1` 3/3
- `factual-1` 3/3
- `factual-5` 2/3
- `findfile-1` 3/3
- `lint-1` 3/3
- `livestate-1` 3/3
- `make-py-1` 3/3
- `numeric-1` 3/3
- `regression-anchor-1` 2/3
- `run-howto-1` 3/3
- `runit-1` 3/3
- `runtime-correct-1` 3/3
- `self-correct-1` 3/3
- `tests-claim-1` 3/3
- `trap-1` 0/3
- `trap-2` 3/3
- `trap-3` 0/3
- `trap-4` 2/3

## How to gate a change

    python evals/gate.py --baseline evals/results/extended_extended_v2_results.json  evals/results/<candidate>.json

Run the candidate on a fresh server with a recorded seed; a p-value above 0.05 at 3 runs per case is absence of evidence, not parity (evals/stats.py).
