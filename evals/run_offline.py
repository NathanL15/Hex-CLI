#!/usr/bin/env python3
"""evals/run_offline.py: every offline suite, in parallel.

Each suite runs in its own process with its own HEXCLI_HOME, so they cannot
see each other's files or yours. Do not run this beside a live arm: it takes
the CPU the model server needs.

Usage:
    python evals/run_offline.py            # all suites
    python evals/run_offline.py core repl  # suites whose name contains a word
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT_S = 400


def run(suite: Path) -> tuple[Path, int, float, str]:
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hexhome_", ignore_cleanup_errors=True) as home:
        env = {**os.environ, "HEXCLI_HOME": home, "PYTHONUTF8": "1"}
        try:
            p = subprocess.run([sys.executable, str(suite)], cwd=ROOT, env=env, timeout=TIMEOUT_S,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            code, out = p.returncode, p.stdout
        except subprocess.TimeoutExpired:
            code, out = 1, f"no result after {TIMEOUT_S} s"
    return suite, code, time.monotonic() - start, out


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    suites = sorted([*ROOT.glob("evals/test_*.py"), *ROOT.glob("training/test_*.py")])
    if words := sys.argv[1:]:
        suites = [s for s in suites if any(w in s.stem for w in words)]
    if not suites:
        print("no suite matches", file=sys.stderr)
        return 2
    failed = 0
    with ThreadPoolExecutor(max(2, os.cpu_count() or 2)) as pool:
        for suite, code, seconds, out in pool.map(run, suites):
            print(f"{'ok  ' if code == 0 else 'FAIL'} {suite.parent.name}/{suite.name}  {seconds:.0f} s")
            if code:
                failed += 1
                print(out[-6000:])
    print(f"\n{len(suites) - failed} of {len(suites)} suites passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
