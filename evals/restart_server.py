#!/usr/bin/env python3
"""evals/restart_server.py: a fresh model server for a live suite.

Restarts the runtime the product uses here: GenieX, or npurun when HEX_RUNTIME
or the installed model selects it. Until 3.0.2 the arm and gate scripts always
restarted npurun, which left a GenieX server running from the last arm.

Usage:
    python evals/restart_server.py        # exit 1 when the server does not answer
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hexcli import geniex, launcher


def restart() -> bool:
    if geniex.selected():
        up = geniex.restart(json.loads(geniex.write_config().read_text(encoding="utf-8")))
        print("geniex up:", up)
        return bool(up)
    subprocess.run(["taskkill", "/F", "/IM", "npurun.exe"], capture_output=True)
    time.sleep(3)
    launcher._start_npurun_server()
    up = launcher._wait_npurun(120)
    print("npurun up:", up)
    return bool(up)


if __name__ == "__main__":
    sys.exit(0 if restart() else 1)
