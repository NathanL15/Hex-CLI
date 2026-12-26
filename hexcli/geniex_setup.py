"""hexcli.geniex_setup: fetch what the NPU path needs, the GenieX runtime and Hex's model.

Both downloads resume where they stopped and count only once their SHA-256
matches. GenieX comes from Qualcomm's own release and its own installer; the
model comes from Hex's release, in two parts because GitHub caps a file at 2 GB.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import geniex, paths, ui

_NO_WINDOW = 0x08000000
RUNTIME_URL = ("https://github.com/qualcomm/GenieX/releases/download/v0.14.0/"
               "geniex-cli-setup-windows-arm64-v0.14.0.exe")
RUNTIME_SHA256 = "922268ce4521cf4b860e56af65558a6c11b91c1f8b7bd918457f4485dc8d3a49"
RUNTIME_SIZE = 74_533_654
MODEL_FILE = "hex-qwen3.5-4b-r2-q4_0.gguf"
MODEL_URLS = tuple(f"https://github.com/NathanL15/Hex-CLI/releases/download/v3.0.0/{MODEL_FILE}.{n}" for n in (1, 2))
MODEL_SHA256 = "b3aebe1765239ff6556e32b3bb17bf87cae4c7741379f526b1d2e75fded56379"
MODEL_SIZE = 2_611_788_384


def _say(text: str) -> None:
    print(f"  {text}", flush=True)


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def download(urls: tuple[str, ...], dest: Path, size: int, sha256: str, label: str) -> None:
    """The parts at `urls`, joined, at `dest`. A stopped download goes on
    where it was; a file with the wrong checksum is deleted."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if have > size:
        part.unlink()
        have = 0
    if shutil.disk_usage(dest.parent).free < size - have + 500_000_000:
        raise OSError(f"{label} needs {(size - have) / 1e9:.1f} GB of free disk space")
    start, shown = 0, 0.0
    with part.open("ab") as out:
        for url in urls:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
                length = int(r.headers["Content-Length"])
            offset, start = have - start, start + length
            if offset >= length:
                continue
            req = urllib.request.Request(url, headers={"Range": f"bytes={offset}-"} if offset else {})
            with urllib.request.urlopen(req, timeout=60) as r:
                if offset and r.status != 206:
                    raise OSError("the server cannot resume a download")
                while block := r.read(1 << 20):
                    out.write(block)
                    have += len(block)
                    if sys.stdout.isatty() and time.time() - shown > 0.5:
                        shown = time.time()
                        print(f"\r  {label}  {have / 1e6:,.0f} of {size / 1e6:,.0f} MB ", end="", flush=True)
            if have < start:    # urllib ends a dropped connection like a finished one
                raise OSError(f"the connection was lost after {have / 1e6:,.0f} MB")
    if sys.stdout.isatty():
        print("\r" + " " * 60 + "\r", end="", flush=True)
    if have != size or _sha256(part) != sha256:
        if have >= size:
            part.unlink()
        raise OSError(f"{label} did not download completely")
    part.replace(dest)


def runtime_ready() -> bool:
    exe = geniex.find_exe()
    return exe.exists() and geniex.version(exe) >= geniex.REQUIRED_GENIEX


def model_current() -> bool:
    return geniex.model_ok() and (geniex.model_dir() / MODEL_FILE).exists()


def install_runtime() -> None:
    setup = paths.data_dir() / "geniex" / "setup.exe"
    download((RUNTIME_URL,), setup, RUNTIME_SIZE, RUNTIME_SHA256, "GenieX")
    try:
        subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/TASKS="],
                       check=True, timeout=600, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    finally:
        setup.unlink(missing_ok=True)
    if not runtime_ready():
        raise OSError("GenieX was installed but does not start")


def install_model() -> None:
    target = geniex.model_dir() / MODEL_FILE
    download(MODEL_URLS, target, MODEL_SIZE, MODEL_SHA256, "Model")
    geniex.add_model(target)


def ensure(ask: Callable[[str], bool]) -> bool:
    """Install what is missing, after asking. False: something still is."""
    try:
        if not runtime_ready():
            old = geniex.version(geniex.installed_exe())
            text = "Install GenieX 0.14.0 from Qualcomm (75 MB)?"
            if old:
                text = f"GenieX {'.'.join(map(str, old))} is installed. Replace it with 0.14.0 (75 MB)?"
            if not ask(text):
                return False
            install_runtime()
            _say("GenieX was installed.")
        if not model_current():
            if not ask("Download the Hex model (2.6 GB)?"):
                return geniex.model_ok()
            install_model()
            _say("The model was downloaded.")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _say(f"Setup did not finish: {exc}. Run  hexcli --update  to continue.")
        return False
    return True


def ask_on_console(text: str) -> bool:
    return ui.confirm_or_deny(f"  {text} [y/N] ")


def main(argv: list[str]) -> int:
    if argv not in ([], ["--yes"]):
        print("usage: python -m hexcli.geniex_setup [--yes]")
        return 2
    os.environ.setdefault("PYTHONUTF8", "1")
    return 0 if ensure((lambda _text: True) if argv else ask_on_console) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
