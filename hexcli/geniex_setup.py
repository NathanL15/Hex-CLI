"""hexcli.geniex_setup: fetch what the NPU path needs, the GenieX runtime and Hex's model.

Both downloads resume where they stopped and count only once their SHA-256
matches. GenieX comes from Qualcomm's own release and its own installer; the
model comes from Hex's release, in two parts because GitHub caps a file at 2 GB.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import msvcrt
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import winreg
from collections.abc import Callable
from pathlib import Path

from . import geniex, paths, ui

_NO_WINDOW = 0x08000000
REQUIRED = ".".join(map(str, geniex.REQUIRED_GENIEX))
RUNTIME_URL = ("https://github.com/qualcomm/GenieX/releases/download/v0.14.0/"
               "geniex-cli-setup-windows-arm64-v0.14.0.exe")
RUNTIME_SHA256 = "922268ce4521cf4b860e56af65558a6c11b91c1f8b7bd918457f4485dc8d3a49"
RUNTIME_SIZE = 74_533_654
MODEL_FILE = "hex-qwen3.5-4b-r2-q4_0.gguf"
MODEL_URLS = tuple(f"https://github.com/NathanL15/Hex-CLI/releases/download/model-r2/{MODEL_FILE}.{n}" for n in (1, 2))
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
    if dest.exists() and dest.stat().st_size == size and _sha256(dest) == sha256:
        return
    lock = dest.with_name(dest.name + ".lock")
    with lock.open("a") as f:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise OSError("another window is downloading it") from None
        try:
            _fetch(urls, dest, size, sha256, label)
        finally:
            f.close()                # closing releases the lock
            with contextlib.suppress(OSError):
                lock.unlink(missing_ok=True)


def _length(url: str) -> int:
    with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
        return int(r.headers["Content-Length"] or 0)


def _fetch(urls: tuple[str, ...], dest: Path, size: int, sha256: str, label: str) -> None:
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if have > size:
        part.unlink()
        have = 0
    if shutil.disk_usage(dest.parent).free < size - have + 500_000_000:
        raise OSError(f"{label} needs {(size - have) / 1e9:.1f} GB of free disk space")
    lengths = [_length(url) for url in urls]
    if sum(lengths) != size:         # a sign-in page of the network, not the file
        raise OSError(f"{label} was not found at its address")
    start, shown = 0, 0.0
    with part.open("ab") as out:
        for url, length in zip(urls, lengths, strict=True):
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


def on_arm() -> bool:
    """The machine, not this Python: an x64 one runs emulated on ARM."""
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment") as key:
        return winreg.QueryValueEx(key, "PROCESSOR_ARCHITECTURE")[0] == "ARM64"


def runtime_ready() -> bool:
    exe = geniex.find_exe()
    return exe.exists() and geniex.version(exe) >= geniex.REQUIRED_GENIEX


def model_current() -> bool:
    return geniex.model_ok() and geniex.listed_file() == MODEL_FILE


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
    geniex.stop()                    # Hex's own server would keep the old model open
    geniex.add_model(target)


def ensure(ask: Callable[[str], bool]) -> bool:
    """Install what is missing. Everything is asked first, so nobody has to
    wait for a second question. False: something is still missing."""
    override = os.environ.get("HEX_GENIEX_EXE", "").strip()
    need_runtime, need_model = not runtime_ready(), not model_current()
    if need_runtime and override:
        _say(f"HEX_GENIEX_EXE names {override}, which is not GenieX {REQUIRED} or newer.")
        return False
    if need_runtime and not on_arm():
        _say("The model needs Windows on ARM with a Snapdragon X chip.")
        return False
    if need_runtime:
        old = geniex.version(geniex.installed_exe())
        if not ask(f"GenieX {'.'.join(map(str, old))} is installed. Replace it with {REQUIRED} (75 MB)?" if old
                   else f"Install GenieX {REQUIRED} from Qualcomm (75 MB)?"):
            return False
    if need_model and not ask("Download the Hex model (2.6 GB)?"):
        if not geniex.model_ok():
            return False
        need_model = False
    try:
        if need_runtime:
            install_runtime()
            _say("GenieX was installed.")
        if need_model:
            install_model()
            _say("The model was downloaded.")
        geniex.write_config()        # `hexcli` finds the new server from now on
    except KeyboardInterrupt:
        _say("Setup was stopped. Run  hexcli --update  to continue.")
        return False
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        _say(f"Setup did not finish: {exc}. Run  hexcli --update  to continue.")
        return False
    return True


def ask_on_console(text: str) -> bool:
    return ui.confirm_or_deny(f"  {text} [y/N] ")


def _yes(text: str) -> bool:
    """--yes agrees to downloads, not to replacing a GenieX of the user's own."""
    return "Replace it" not in text


def main(argv: list[str]) -> int:
    if argv not in ([], ["--yes"]):
        print("usage: python -m hexcli.geniex_setup [--yes]")
        return 2
    os.environ.setdefault("PYTHONUTF8", "1")
    return 0 if ensure(_yes if argv else ask_on_console) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
