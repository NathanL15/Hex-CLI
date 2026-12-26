#!/usr/bin/env python3
"""evals/test_installer.py — Offline tests for install.ps1 and launcher discovery.

The installer itself needs a network and a real machine; what CAN be tested
offline is (a) that install.ps1 parses as valid PowerShell, (b) that the
launcher's npurun/QAIRT discovery logic is correct, and (c) that the names
the installer and the launcher share (binary filename, referenced repo
files) cannot drift apart silently.

Usage:
    python evals/test_installer.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest.mock
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from hexcli import launcher  # noqa: E402

INSTALL_PS1 = REPO / "install.ps1"


# ---------------------------------------------------------------------------
# install.ps1 static checks
# ---------------------------------------------------------------------------

def test_install_ps1_parses_as_valid_powershell() -> None:
    """A syntax error in install.ps1 must fail CI, not the first user."""
    ps = shutil.which("powershell") or shutil.which("pwsh")
    assert ps, "no PowerShell available to parse install.ps1"
    check = (
        "$errs = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{INSTALL_PS1}', [ref]$null, [ref]$errs) | Out-Null; "
        "if ($errs -and $errs.Count -gt 0) { $errs | ForEach-Object { $_.Message }; exit 1 } else { exit 0 }"
    )
    r = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command", check],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, f"install.ps1 has parse errors:\n{r.stdout}{r.stderr}"


def test_install_ps1_references_only_existing_repo_files() -> None:
    """Files the installer expects next to itself must actually be in the repo."""
    for name in ("Hex CLI.cmd", "shellai.example.json", "hexcli/assets/hexcli.ico",
                 "hexcli/assets/hexcli.png", "launcher.py", "hexcli/launcher.py"):
        assert (REPO / name).exists(), f"install.ps1 relies on missing repo file: {name}"


def test_installer_leaves_runtime_and_model_to_the_package() -> None:
    """One place knows the versions, addresses and checksums."""
    text = INSTALL_PS1.read_text(encoding="utf-8")
    assert "hexcli.geniex_setup" in text and '"--yes"' in text
    for gone in ("QAIRT", "npurun", "github.com", "gguf"):
        assert gone not in text, f"install.ps1 mentions {gone} again"


# ---------------------------------------------------------------------------
# launcher.find_npurun_exe
# ---------------------------------------------------------------------------

def test_find_npurun_prefers_cargo_build() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        app = Path(tmp) / "app"
        cargo_exe = home / ".cargo" / "bin" / "npurun.exe"
        cargo_exe.parent.mkdir(parents=True)
        cargo_exe.write_bytes(b"x")
        app.mkdir()
        (app / "npurun-arm64.exe").write_bytes(b"x")
        found = launcher.find_npurun_exe(home=home, app_dir=app)
        assert found == cargo_exe, f"cargo build must win, got {found}"


def test_find_npurun_falls_back_to_downloaded_binary() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        app = Path(tmp) / "app"
        home.mkdir()
        app.mkdir()
        downloaded = app / "npurun-arm64.exe"
        downloaded.write_bytes(b"x")
        found = launcher.find_npurun_exe(home=home, app_dir=app)
        assert found == downloaded


def test_find_npurun_returns_none_when_absent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        app = Path(tmp) / "app"
        home.mkdir()
        app.mkdir()
        with unittest.mock.patch("shutil.which", return_value=None):
            assert launcher.find_npurun_exe(home=home, app_dir=app) is None


# ---------------------------------------------------------------------------
# launcher.find_qairt_root
# ---------------------------------------------------------------------------

def _make_qairt(root: Path, valid: bool = True) -> None:
    (root / "lib" / "aarch64-windows-msvc").mkdir(parents=True)
    (root / "bin" / "aarch64-windows-msvc").mkdir(parents=True)
    if valid:
        (root / "lib" / "hexagon-v73" / "unsigned").mkdir(parents=True)


def test_find_qairt_env_override_wins_when_valid() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env_root = Path(tmp) / "custom_qairt"
        _make_qairt(env_root)
        stack = Path(tmp) / "stack"
        newer = stack / "QAIRT_9.99.0"
        _make_qairt(newer)
        found = launcher.find_qairt_root(env_value=str(env_root), stack_dir=stack)
        assert found == env_root


def test_find_qairt_invalid_env_falls_through_to_stack() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env_root = Path(tmp) / "broken_qairt"
        _make_qairt(env_root, valid=False)  # missing hexagon skels
        stack = Path(tmp) / "stack"
        good = stack / "QAIRT_2.47.0"
        _make_qairt(good)
        found = launcher.find_qairt_root(env_value=str(env_root), stack_dir=stack)
        assert found == good


def test_find_qairt_picks_newest_valid_install() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        stack = Path(tmp) / "stack"
        _make_qairt(stack / "QAIRT_2.40.0")
        _make_qairt(stack / "QAIRT_2.47.0")
        _make_qairt(stack / "QAIRT_2.50.0", valid=False)  # newest but broken
        found = launcher.find_qairt_root(env_value="", stack_dir=stack)
        assert found == stack / "QAIRT_2.47.0", f"got {found}"


def test_find_qairt_compares_versions_numerically() -> None:
    """Version numbers that DIFFER under string vs numeric ordering. The
    original test used 2.40/2.47/2.50, which happen to sort correctly as
    strings, so it certified a lexicographic comparator: '2.9.0' > '2.47.0'
    as text, which would export a stale SDK and cause exactly the DLL /
    stack-overrun failures this discovery exists to prevent."""
    with tempfile.TemporaryDirectory() as tmp:
        stack = Path(tmp) / "stack"
        _make_qairt(stack / "QAIRT_2.9.0")
        _make_qairt(stack / "QAIRT_2.47.0")
        found = launcher.find_qairt_root(env_value="", stack_dir=stack)
        assert found == stack / "QAIRT_2.47.0", \
            f"2.47.0 must beat 2.9.0 (string sort picks 2.9.0); got {found}"

        # And a future three-digit minor must beat both.
        _make_qairt(stack / "QAIRT_2.100.0")
        found = launcher.find_qairt_root(env_value="", stack_dir=stack)
        assert found == stack / "QAIRT_2.100.0", f"got {found}"


def test_find_qairt_none_when_nothing_valid() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        stack = Path(tmp) / "stack"
        _make_qairt(stack / "QAIRT_2.47.0", valid=False)
        assert launcher.find_qairt_root(env_value="", stack_dir=stack) is None


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _run(fn) -> bool:
    try:
        fn()
        print(f"  PASS  {fn.__name__}")
        return True
    except AssertionError as exc:
        print(f"  FAIL  {fn.__name__}: {exc}")
        return False
    except Exception as exc:
        print(f"  ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
        return False


def _fake_qairt(stack: Path, name: str) -> Path:
    root = stack / name
    for rel in ("lib/aarch64-windows-msvc", "bin/aarch64-windows-msvc", "lib/hexagon-v73/unsigned"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


def test_rewind_runtime_needs_both_new_sdk_and_new_npurun() -> None:
    """The Rewind runtime (KV prefix reuse) must stay OFF unless a >= 2.50
    QAIRT *and* a >= 0.2.0 fork build are present: an older build resets the
    dialog per request, which Genie 1.20 cannot tolerate after a large
    prefill (measured 2026-09-02)."""
    with tempfile.TemporaryDirectory() as tmp:
        stack = Path(tmp)
        _fake_qairt(stack, "QAIRT_2.47.0")
        assert launcher.rewind_runtime_root(stack, npurun_version=(0, 2, 0)) is None, "no 2.50 SDK -> off"
        new = _fake_qairt(stack, "QAIRT_2.50.0")
        assert launcher.rewind_runtime_root(stack, npurun_version=(0, 1, 0)) is None, "old npurun -> off"
        assert launcher.rewind_runtime_root(stack, npurun_version=()) is None, "unknown npurun -> off"
        assert launcher.rewind_runtime_root(stack, npurun_version=(0, 2, 0)) == new
        # numeric ordering: 2.9 must not beat 2.50
        _fake_qairt(stack, "QAIRT_2.9.0")
        assert launcher.rewind_runtime_root(stack, npurun_version=(0, 2, 0)) == new


# ---------------------------------------------------------------------------
# The required fork build (launcher.REQUIRED_NPURUN) and where it comes from
# ---------------------------------------------------------------------------

def test_the_older_binary_comes_from_the_fork() -> None:
    """A Hex CLI release carries no npurun binary."""
    from hexcli import distribution, paths
    assert paths.NPURUN_ASSET == distribution._NPURUN_ASSET == "npurun-arm64.exe"
    assert "repos/NathanL15/npurun/releases" in distribution._GITHUB_API
    assert launcher.NPURUN_RELEASES.startswith("https://github.com/NathanL15/npurun")


def test_find_npurun_skips_a_build_older_than_required() -> None:
    """A stale cargo build must not shadow the binary --update just
    downloaded; when every candidate is old, the first still wins (the
    doctor says why) rather than nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        app = Path(tmp) / "app"
        cargo_exe = home / ".cargo" / "bin" / "npurun.exe"
        cargo_exe.parent.mkdir(parents=True)
        cargo_exe.write_bytes(b"x")
        app.mkdir()
        downloaded = app / "npurun-arm64.exe"
        downloaded.write_bytes(b"x")
        versions = {cargo_exe: (0, 2, 1), downloaded: (0, 2, 3)}
        with unittest.mock.patch.object(launcher, "_npurun_version", side_effect=lambda p: versions[p]):
            assert launcher.find_npurun_exe(home=home, app_dir=app, required=(0, 2, 3)) == downloaded
            assert launcher.find_npurun_exe(home=home, app_dir=app, required=(0, 2, 1)) == cargo_exe
            assert launcher.find_npurun_exe(home=home, app_dir=app, required=(0, 9, 0)) == cargo_exe


def test_npurun_outdated_compares_against_required() -> None:
    with unittest.mock.patch.object(launcher, "REQUIRED_NPURUN", (0, 2, 3)):
        assert launcher.npurun_outdated(version=(0, 2, 1)) == (0, 2, 1)
        assert launcher.npurun_outdated(version=(0, 1, 9)) == (0, 1, 9)
        assert launcher.npurun_outdated(version=(0, 2, 3)) is None
        assert launcher.npurun_outdated(version=(0, 3, 0)) is None
        assert launcher.npurun_outdated(version=()) is None, "unknown is not outdated"


def test_hex_answers_no_server_flags_without_starting_anything() -> None:
    """`hex --version` used to ignore its arguments, write the runtime config
    and start the REPL. Flags the REPL answers on its own go straight to it."""
    import contextlib
    import io
    import sys
    import unittest.mock

    from hexcli import launcher
    buf = io.StringIO()
    with unittest.mock.patch.object(sys, "argv", ["hex", "--version"]), \
         unittest.mock.patch.object(launcher, "_start_npurun_server", side_effect=AssertionError("server started")), \
         unittest.mock.patch.object(launcher, "_write_npurun_config", side_effect=AssertionError("config written")), \
         contextlib.redirect_stdout(buf):
        rc = launcher.main()
    assert rc == 0 and "Hex CLI" in buf.getvalue(), (rc, buf.getvalue())


TESTS = [
    test_hex_answers_no_server_flags_without_starting_anything,
    test_rewind_runtime_needs_both_new_sdk_and_new_npurun,
    test_install_ps1_parses_as_valid_powershell,
    test_install_ps1_references_only_existing_repo_files,
    test_installer_leaves_runtime_and_model_to_the_package,
    test_find_npurun_prefers_cargo_build,
    test_find_npurun_falls_back_to_downloaded_binary,
    test_find_npurun_returns_none_when_absent,
    test_find_qairt_env_override_wins_when_valid,
    test_find_qairt_invalid_env_falls_through_to_stack,
    test_find_qairt_picks_newest_valid_install,
    test_find_qairt_compares_versions_numerically,
    test_find_qairt_none_when_nothing_valid,
    test_the_older_binary_comes_from_the_fork,
    test_find_npurun_skips_a_build_older_than_required,
    test_npurun_outdated_compares_against_required,
]


def main() -> int:
    print(f"\nevals/test_installer.py — {len(TESTS)} tests\n")
    results = [_run(t) for t in TESTS]
    passed = sum(results)
    failed = len(results) - passed
    print(f"\n{passed}/{len(results)} passed", "✓" if failed == 0 else f"— {failed} FAILED")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
