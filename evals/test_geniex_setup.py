"""The downloads and the choice of runtime, against a local web server. No GenieX, no model."""
from __future__ import annotations

import contextlib
import hashlib
import json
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


def test_yes_does_not_replace_a_geniex_of_the_users_own() -> None:
    assert geniex_setup._yes("Install GenieX 0.14.0 from Qualcomm (75 MB)?") and geniex_setup._yes("Download the Hex model (2.6 GB)?")
    assert not geniex_setup._yes("GenieX 0.3.18 is installed. Replace it with 0.14.0 (75 MB)?")


def test_setup_asks_and_a_no_changes_nothing() -> None:
    asked: list[str] = []
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "LOCALAPPDATA": d, "HEX_GENIEX_EXE": "", "HEX_GENIEX_DATA": ""}), \
            mock.patch.object(geniex_setup, "install_runtime", side_effect=AssertionError("installed")), \
            mock.patch.object(geniex_setup, "on_arm", lambda: True):
        assert geniex_setup.ensure(lambda t: asked.append(t) or False) is False
        assert asked == ["Install GenieX 0.14.0 from Qualcomm (75 MB)?"]
        with mock.patch.object(geniex, "version", lambda *_: (0, 3, 18)):
            geniex_setup.ensure(lambda t: asked.append(t) or False)
        assert asked[1].startswith("GenieX 0.3.18 is installed. Replace it")
        with mock.patch.object(geniex_setup, "on_arm", lambda: False):
            assert geniex_setup.ensure(lambda t: asked.append(t) or True) is False and len(asked) == 2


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

def test_another_page_at_the_address_writes_nothing() -> None:
    """A hotel's sign-in page answers 200 for any address."""
    with tempfile.TemporaryDirectory() as d, _Server() as urls:
        (Path(d) / "x.gguf.part").write_bytes(DATA[:100])
        for wrong in (urls[:1], (urls[0], urls[0])):
            try:
                geniex_setup.download(wrong, Path(d) / "x.gguf", len(DATA), SHA, "Model")
                raise AssertionError("accepted")
            except OSError as exc:
                assert "was not found at its address" in str(exc)
        assert (Path(d) / "x.gguf.part").read_bytes() == DATA[:100] and _Files.asked == []


def test_two_windows_do_not_share_a_download() -> None:
    import msvcrt
    with tempfile.TemporaryDirectory() as d, _Server() as urls:
        with (Path(d) / "x.gguf.lock").open("a") as other:
            msvcrt.locking(other.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                geniex_setup.download(urls, Path(d) / "x.gguf", len(DATA), SHA, "Model")
                raise AssertionError("both wrote")
            except OSError as exc:
                assert "another window" in str(exc)
        geniex_setup.download(urls, Path(d) / "x.gguf", len(DATA), SHA, "Model")
        _Files.asked.clear()
        geniex_setup.download(urls, Path(d) / "x.gguf", len(DATA), SHA, "Model")
        assert _Files.asked == [], "a complete file is not fetched again"


def test_a_model_the_server_still_holds_is_replaced_and_listed() -> None:
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "HEX_GENIEX_DATA": ""}):
        for name in ("old.gguf", geniex_setup.MODEL_FILE):
            (Path(d) / name).write_bytes(b"GGUF" + name.encode())
        old = geniex.add_model(Path(d) / "old.gguf")
        with old.open("rb"):
            assert not geniex_setup.model_current()
            geniex.add_model(Path(d) / geniex_setup.MODEL_FILE)
            assert geniex_setup.model_current() and geniex.listed_file() == geniex_setup.MODEL_FILE


def test_choices_outlive_the_move_to_the_new_model() -> None:
    from hexcli import config
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"HEXCLI_HOME": d, "HEX_RUNTIME": "geniex"}), mock.patch.object(paths, "CHECKOUT_DIR", None):
        home = Path(d)
        (home / "shellai_npurun.json").write_text(
            '\ufeff{"history_retention_days": 3650, "chat_log_enabled": false, "temperature": 0.7, "prompt_split": true,'
            ' "max_agent_steps": 30, "tool_output_limit": 12000}', encoding="utf-8")
        got = config.load_config(geniex.write_config())
        assert got["history_retention_days"] == 3650 and got["chat_log_enabled"] is False
        assert got["temperature"] == 0.1 and got["prompt_split"] is False and got["max_agent_steps"] == 30
        # a short shellai.json holds choices, not a server
        (home / "shellai.json").write_text('{"network_access": "deny", "show_diffs": false}', encoding="utf-8")
        assert paths.default_config_path() == geniex.config_path()
        got = config.load_config(paths.default_config_path())
        assert got["network_access"] == "deny" and got["show_diffs"] is False and got["prompt_shape"] == "lean"
        assert config.setup_path(geniex.config_path()) == home / "shellai.json"      # /setup changes the file that wins
        # one written whole by a first run was never read: it can only tighten
        (home / "shellai.json").write_text(json.dumps({**config.DEFAULT_CONFIG, "network_access": "deny", "show_diffs": False}), encoding="utf-8")
        got = config.load_config(paths.default_config_path())
        assert got["network_access"] == "deny" and got["show_diffs"] is True and got["prompt_shape"] == "lean"
        assert config.setup_path(geniex.config_path()) == geniex.config_path()
        (home / "shellai.json").write_text(json.dumps({**config.DEFAULT_CONFIG, "network_access": "allow"}), encoding="utf-8")
        assert config.load_config(paths.default_config_path())["network_access"] == "ask"
        (home / "shellai.json").write_text("[]", encoding="utf-8")
        assert config.load_config(geniex.config_path())["network_access"] == "ask"
        # the same folder by another name
        (home / "shellai.json").write_text('{"network_access": "deny"}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"HEXCLI_HOME": os.path.relpath(d, Path.home())}), contextlib.chdir(Path.home()):
            assert config.load_config(geniex.config_path().resolve())["network_access"] == "deny"
        # another backend is another backend
        (home / "shellai.json").write_text('{"backend": "ollama", "model": "x", "network_access": "deny"}', encoding="utf-8")
        assert paths.default_config_path().name == "shellai.json"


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
