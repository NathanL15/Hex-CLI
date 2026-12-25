#!/usr/bin/env python3
"""training/baseline.py: run a training task set against the live NPU model.

The same tasks the teacher is graded on, run on the stock 4B through the
evals runner: its pass rate per task is the before-number, and its answers
to the concept questions are what the "does it already know this" filter
reads. Results land in evals/results/<suite>_results.json like any arm.

    python training/baseline.py --tasks pilot --suite pilot4b --runs 3 --seed 20261012
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals.runner import run_suite_cli  # noqa: E402
from training.tasks import task_set  # noqa: E402

if __name__ == "__main__":
    picked = {"--suite": "pilot4b", "--tasks": "pilot"}
    for flag in picked:
        if flag in sys.argv:
            i = sys.argv.index(flag)
            picked[flag] = sys.argv[i + 1]
            del sys.argv[i:i + 2]
    raise SystemExit(run_suite_cli(picked["--suite"], cases=task_set(picked["--tasks"]), default_runs=3))
