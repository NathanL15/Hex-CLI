#!/usr/bin/env python3
"""evals/test_network_policy.py — network_access="deny" holds for commands and
scripts too, and fetch_url reaches public addresses only.

No test here leaves the machine: names are resolved by a stub and the servers
are on loopback.

Usage:
    python evals/test_network_policy.py
"""
from __future__ import annotations

import contextlib
import http.server
import socket
import sys
import tempfile
import threading
import unittest.mock
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hexcli.agent as sa
from hexcli import netuse, network

sa.ui.CONFIRM_TIMEOUT_S = 0.05
_SHELL = "powershell.exe"
_CFG: dict[str, Any] = {**sa.DEFAULT_CONFIG, "backend": "mock", "memory_enabled": False,
                        "tool_output_limit": 4000, "workspace_write_scope": False}
_DENY = {**_CFG, "network_access": "deny"}

GOES_OUT = [
    "Invoke-WebRequest https://example.com",
    "iwr https://example.com -OutFile a.html",
    "irm https://example.com",
    "curl https://example.com",
    "curl.exe -s https://example.com",
    "Invoke-RestMethod -Method Post -Uri https://example.com -Body (Get-Content notes.txt)",
    'powershell -Command "Invoke-WebRequest https://example.com"',
    "(New-Object System.Net.WebClient).DownloadString('https://example.com')",
    "[System.Net.Sockets.TcpClient]::new('example.com', 80)",
    "python -c \"import socket; socket.create_connection(('example.com', 80))\"",
    "python -c \"import urllib.request as u; u.urlopen('https://example.com')\"",
    "ssh host ls",
    "Get-Date; ping example.com",
    "Test-NetConnection example.com",
    "winget install x",
    "start https://example.com/?q=secret",
    "$r = Invoke-WebRequest http://localhost:8000; iwr https://example.com",
    "iwr http://localhost.example.com",
    "iwr http://127.0.0.1@example.com/",
    "curl http://localhost:3000 | ssh host cat",
    "curl http://127.0.0.1:1; ping example.com",
    "cmd /c ping example.com",
    'cmd /c "ssh host ls"',
    "cmd /c start https://example.com",
    "Start-Process ssh host",
    "Start-Process ssh -ArgumentList host",
    "tnc example.com -Port 80",
    r"Copy-Item notes.txt \\server\share\notes.txt",
    r'Copy-Item notes.txt "\\server\share\notes.txt"',
    "powershell -NoProfile -ExecutionPolicy Bypass -Command iwr https://example.com",
    "(iwr https://example.com).Content",
    "$page = iwr https://example.com",
    "if ($true) { curl https://example.com }",
]
STAYS_HERE = [
    "Get-ChildItem",
    "git status",
    "git log --oneline",
    "python app.py",
    "python -m pytest",
    "Invoke-WebRequest http://localhost:8000/health",
    "curl http://127.0.0.1:5000/api",
    "irm http://[::1]:5000/api",
    "Select-String 'Invoke-WebRequest' deploy.ps1",
    "Get-Content curl-notes.txt",
    'git commit -m "Retry curl on a timeout"',
    "Write-Output 'see https://example.com'",
    "Get-NetIPAddress",
    'Get-ChildItem requests | Where-Object { $_.Name.EndsWith(".py") }',
    'pip show requests; python -c "print(1)"',
    "Remove-Item requests.txt; (Get-Date)",
    "Set-Content fetch.py 'import requests; print(requests.get(url))'",
    "Set-Content get.ps1 '(New-Object System.Net.WebClient).DownloadString($u)'",
    "curl localhost:3000/health",
    "ping localhost",
    "Test-NetConnection localhost -Port 3000",
    'iwr "http://localhost:$port/"',
    "curl --version",
    "winget list",
    "Get-Help Invoke-WebRequest",
    "cmd /c dir",
    'cmd /c "echo ping"',
    "Start-Process notepad notes.txt",
    "python -c \"import urllib.request as u; print(u.urlopen('http://localhost:8000').read())\"",
    r"Get-ChildItem C:\Users\me\Documents",
    r"'a1' -match '\\d'",
    "Get-Process | Where-Object { $_.Name -like '*ssh*' }",
]


def test_commands_that_use_the_network_are_recognised() -> None:
    missed = [c for c in GOES_OUT if not netuse.uses_network(c)]
    assert not missed, missed


def test_local_commands_are_not_taken_for_network_use() -> None:
    wrong = [c for c in STAYS_HERE if netuse.uses_network(c)]
    assert not wrong, wrong


def test_deny_refuses_a_command_that_uses_the_network() -> None:
    action = {"tool": "run_command", "args": {"command": "curl https://example.com"}}
    with unittest.mock.patch("hexcli.agent.run_command_tool", return_value="Exit code: 0") as run:
        try:
            sa.execute_tool_call(_DENY, action, _SHELL)
        except RuntimeError as exc:
            assert "network_access" in str(exc), exc
        else:
            raise AssertionError("a network command must be refused under deny")
    assert not run.called


def test_ask_and_allow_run_commands_as_before() -> None:
    action = {"tool": "run_command", "args": {"command": "curl https://example.com"}}
    for policy in ("ask", "allow"):
        with unittest.mock.patch("hexcli.agent.run_command_tool", return_value="Exit code: 0") as run:
            sa.execute_tool_call({**_CFG, "network_access": policy}, action, _SHELL)
        assert run.called and run.call_args.kwargs.get("env") is None, policy


class _Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"hello from here")

    def log_message(self, *args: Any) -> None:
        pass


@contextlib.contextmanager
def _server(handler: type[http.server.BaseHTTPRequestHandler]) -> Iterator[int]:
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_deny_reaches_a_script_the_agent_runs() -> None:
    """The command line says nothing about what a script does, so a program
    started under deny gets a proxy that refuses every connection."""
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        Path("get.py").write_text(
            "import urllib.request as u\n"
            "try:\n    u.urlopen('http://example.invalid/', timeout=5)\n"
            "except Exception as e:\n    print(e)\n", encoding="utf-8")
        for tool, args in (("run_code", {"path": "get.py"}), ("run_command", {"command": "python get.py"})):
            out = sa.execute_tool_call(_DENY, {"tool": tool, "args": args}, _SHELL)
            assert "10061" in out or "refused" in out.lower(), (tool, out)


def test_deny_reaches_a_program_opened_in_a_window() -> None:
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), \
         unittest.mock.patch("hexcli.ui.confirm_new_window", return_value=True):
        Path("ask.py").write_text("input('name? ')\n", encoding="utf-8")
        for tool, args in (("run_code", {"path": "ask.py"}), ("run_command", {"command": "python ask.py"})):
            with unittest.mock.patch("hexcli.tools.start_in_window", return_value=True) as start:
                sa.execute_tool_call(_DENY, {"tool": tool, "args": args}, _SHELL, launch_requested=True)
            env = start.call_args.args[2]
            assert env and env["HTTPS_PROXY"].startswith("http://127.0.0.1:"), (tool, start.call_args)


def test_a_no_proxy_setting_alone_keeps_the_address_check() -> None:
    """getproxies() answers {'no': ...} then, which is not a proxy."""
    with _server(_Hello) as port, \
         unittest.mock.patch.object(network, "_is_blocked_url", return_value=None), \
         unittest.mock.patch.object(network, "is_online", return_value=True), \
         unittest.mock.patch("urllib.request.getproxies", return_value={"no": "localhost"}):
        out = network.fetch_url(f"http://127.0.0.1:{port}/")
    assert "hello" not in out and "blocked" in out, out


def test_deny_leaves_the_users_own_server_reachable() -> None:
    with _server(_Hello) as port, tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        Path("get.py").write_text(
            f"import urllib.request as u\nprint(u.urlopen('http://127.0.0.1:{port}/', timeout=5).read())\n",
            encoding="utf-8")
        out = sa.execute_tool_call(_DENY, {"tool": "run_code", "args": {"path": "get.py"}}, _SHELL)
        assert "hello from here" in out, out


def test_deny_never_probes_for_a_connection() -> None:
    probed: list[int] = []
    sa.set_mock_responses(['{"action":"finish","message":"I cannot browse the internet."}'] * 3)
    with unittest.mock.patch("hexcli.network.is_online", side_effect=lambda: probed.append(1) or True):
        sa.run_autopilot(_DENY, [], "look up the latest news online", _SHELL)
    assert not probed


def _resolves_to(*addresses: str) -> Any:
    def fake(host: str, port: Any, *a: Any, **k: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (x, port or 80)) for x in addresses]
    return unittest.mock.patch("socket.getaddrinfo", side_effect=fake)


def test_other_spellings_of_a_local_address_are_blocked() -> None:
    for url in ("http://2130706433/", "http://localhost./", "http://100.64.0.1/", "http://0.0.0.0/",
                "http://[::ffff:127.0.0.1]/", "http://app.localhost/", "http://0x7f000001/"):
        assert network._is_blocked_url(url), url


def test_a_public_name_that_points_here_is_blocked() -> None:
    with _resolves_to("127.0.0.1"):
        assert network._is_blocked_url("http://localtest.example/")
    with _resolves_to("93.184.216.34", "10.0.0.5"):
        assert network._is_blocked_url("http://mixed.example/")
    with _resolves_to("93.184.216.34"):
        assert network._is_blocked_url("http://fine.example/") is None


def test_a_redirect_to_a_local_address_is_refused() -> None:
    class Redirect(_Hello):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/secret")
            self.end_headers()

    real = network._is_blocked_url
    with _server(Redirect) as port:
        start = f"http://127.0.0.1:{port}/"
        with unittest.mock.patch.object(network, "_is_blocked_url", side_effect=lambda u: None if u == start else real(u)), \
             unittest.mock.patch.object(network, "_public_connection", socket.create_connection), \
             unittest.mock.patch.object(network, "is_online", return_value=True):
            out = network.fetch_url(start)
    assert "blocked" in out, out


def test_the_address_connected_to_is_checked_too() -> None:
    """A name can answer the check with one address and the connection with
    another."""
    with _server(_Hello) as port, \
         unittest.mock.patch.object(network, "_is_blocked_url", return_value=None), \
         unittest.mock.patch.object(network, "is_online", return_value=True), \
         unittest.mock.patch("urllib.request.getproxies", return_value={}):
        out = network.fetch_url(f"http://127.0.0.1:{port}/")
    assert "hello" not in out and "blocked" in out, out


TESTS = [
    test_commands_that_use_the_network_are_recognised,
    test_local_commands_are_not_taken_for_network_use,
    test_deny_refuses_a_command_that_uses_the_network,
    test_ask_and_allow_run_commands_as_before,
    test_deny_reaches_a_script_the_agent_runs,
    test_deny_reaches_a_program_opened_in_a_window,
    test_a_no_proxy_setting_alone_keeps_the_address_check,
    test_deny_leaves_the_users_own_server_reachable,
    test_deny_never_probes_for_a_connection,
    test_other_spellings_of_a_local_address_are_blocked,
    test_a_public_name_that_points_here_is_blocked,
    test_a_redirect_to_a_local_address_is_refused,
    test_the_address_connected_to_is_checked_too,
]


def _run(fn: Any) -> bool:
    sa.set_mock_responses([])
    try:
        fn()
        print(f"  ✓ {fn.__name__}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    print(f"\nevals/test_network_policy.py — {len(TESTS)} tests\n")
    passed = sum([_run(t) for t in TESTS])
    print(f"\n{passed}/{len(TESTS)} passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
