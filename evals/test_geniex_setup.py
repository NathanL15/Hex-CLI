"""The downloads and the choice of runtime, against a local web server. No GenieX, no model."""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hexcli import geniex, geniex_setup, paths  # noqa: E402

DATA = b"GGUF" + bytes(range(256)) * 12_000
CUT = 2_000_000
SHA = hashlib.sha256(DATA).hexdigest()


class _Files(BaseHTTPRequestHandler):
    parts = {"/1": DATA[:CUT], "/2": DATA[CUT:]}
    asked: list[str] = []
    drop_after = 0

    def _send(self, body: bool) -> None:
        data = self.parts[self.path]
        start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        if body:
            self.asked.append(f"{self.path}@{start}")
            stop = self.drop_after or len(data)
            self.wfile.write(data[start:start + stop])

    def do_HEAD(self) -> None:
        self._send(False)

    def do_GET(self) -> None:
        self._send(True)

    def log_message(self, *_a: object) -> None:
        pass


class _Server:
    def __enter__(self) -> tuple[str, str]:
        _Files.asked, _Files.drop_after = [], 0
        self.s = ThreadingHTTPServer(("127.0.0.1", 0), _Files)
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.s.server_port}"
        return f"{base}/1", f"{base}/2"

    def __exit__(self, *_a: object) -> None:
        self.s.shutdown()
        self.s.server_close()


def test_two_parts_become_one_checked_file() -> None:
    with tempfile.TemporaryDirectory() as d, _Server() as urls:
        geniex_setup.download(urls, Path(d) / "m" / "x.gguf", len(DATA), SHA, "Model")
        assert (Path(d) / "m" / "x.gguf").read_bytes() == DATA
        assert [p.name for p in (Path(d) / "m").iterdir()] == ["x.gguf"]


def test_a_dropped_download_goes_on_where_it_stopped() -> None:
    for already in (0, 1_500_000, CUT, CUT + 10):
        with tempfile.TemporaryDirectory() as d, _Server() as urls:
            dest = Path(d) / "x.gguf"
            (Path(d) / "x.gguf.part").write_bytes(DATA[:already])
            geniex_setup.download(urls, dest, len(DATA), SHA, "Model")
            assert dest.read_bytes() == DATA
            first = "/1@" + str(already) if already < CUT else "/2@" + str(already - CUT)
            assert _Files.asked[0] == first


def test_a_cut_connection_keeps_what_arrived() -> None:
    with tempfile.TemporaryDirectory() as d, _Server() as urls:
        _Files.drop_after = 700_000
        dest = Path(d) / "x.gguf"
        for _ in range(8):
            try:
                geniex_setup.download(urls, dest, len(DATA), SHA, "Model")
                break
            except Exception as exc:
                assert not dest.exists(), exc
        assert dest.read_bytes() == DATA


def test_wrong_bytes_are_never_installed() -> None:
    with tempfile.TemporaryDirectory() as d, _Server() as urls:
        try:
            geniex_setup.download(urls, Path(d) / "x.gguf", len(DATA), "0" * 64, "Model")
            raise AssertionError("accepted")
        except OSError as exc:
            assert "did not download completely" in str(exc)
        assert not list(Path(d).iterdir())


def test_setup_asks_and_a_no_changes_nothing() -> None:
    asked: list[str] = []
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "LOCALAPPDATA": d, "HEX_GENIEX_EXE": "", "HEX_GENIEX_DATA": ""}), \
            mock.patch.object(geniex_setup, "install_runtime", side_effect=AssertionError("installed")):
        assert geniex_setup.ensure(lambda t: asked.append(t) or False) is False
        assert asked == ["Install GenieX 0.14.0 from Qualcomm (75 MB)?"]
        with mock.patch.object(geniex, "version", lambda *_: (0, 3, 18)):
            geniex_setup.ensure(lambda t: asked.append(t) or False)
        assert asked[1].startswith("GenieX 0.3.18 is installed. Replace it")


def test_setup_registers_the_downloaded_model() -> None:
    with tempfile.TemporaryDirectory() as d, _Server() as urls, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "HEX_GENIEX_DATA": "", "HEX_GENIEX_MODEL": ""}), \
            mock.patch.multiple(geniex_setup, MODEL_URLS=urls, MODEL_SIZE=len(DATA), MODEL_SHA256=SHA,
                                runtime_ready=lambda: True):
        assert geniex_setup.ensure(lambda _t: True) and geniex_setup.model_current()
        assert (geniex.model_dir() / geniex_setup.MODEL_FILE).read_bytes() == DATA
        assert geniex_setup.ensure(lambda _t: (_ for _ in ()).throw(AssertionError("asked again")))


def test_an_existing_npurun_install_keeps_working() -> None:
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "LOCALAPPDATA": d, "HEX_RUNTIME": "", "HEX_GENIEX_DATA": ""}):
        assert geniex.selected()                       # nothing installed: the new model
        paths.npurun_model_dir().mkdir(parents=True)
        assert not geniex.selected()                   # only the older one: keep it
        (Path(d) / "m.gguf").write_bytes(b"GGUF")
        geniex.add_model(Path(d) / "m.gguf")
        assert geniex.selected()                       # both: the new one
        with mock.patch.dict(os.environ, {"HEX_RUNTIME": "npurun"}):
            assert not geniex.selected()


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


def main() -> int:
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception:
            failed += 1
            print(f"  FAIL  {fn.__name__}")
            traceback.print_exc()
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed{' ✓' if not failed else ''}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
