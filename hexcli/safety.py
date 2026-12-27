#!/usr/bin/env python3
"""hexcli.safety — Command safety classifier and append-only audit log."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from . import netuse, psparse

# Patterns checked in order: first match wins.  Destructive > safe > caution.

_FORCE_RECURSE = r"-force\b[^|&\n]*-recurse\b|-recurse\b[^|&\n]*-force\b"

# Not a program whose arguments only mention a method: `git commit -m "Fix session.delete()"`.
_PLAIN_PROGRAM = (r"^(?!\s*(?:git|findstr|rg|python3?|py|node|npm)\b"
                  r"(?:\"[^\"$`]*\"|\x27[^\x27]*\x27|[^\"\x27$`;|&()])*$)(?s:.*)")

_GIT = r"\bgit\s+(?:-c\s+\S+\s+)*"        # `git -C folder push`, `git -c key=value push`
_ARGS = r"(?:`\r?\n|[^|;&\r\n])*"          # the rest of one command; a backtick continues the line

_DESTRUCTIVE: list[re.Pattern[str]] = [re.compile(p, re.IGNORECASE) for p in [
    r"\bremove-item\b",
    r"(?<![a-z])rm\s",              # rm <args> but not 'strm' etc.
    r"(?<![a-z])del\s",
    r"(?<![a-z0-9])rd\s",          # not "3rd notes.txt"
    r"\berase\b",
    # Format-Volume / Format-Disk / the DOS `format X:` — not PowerShell's
    # output formatters (Format-List, Format-Table, Format-Wide, Format-Custom,
    # Format-Hex), which the CPU/RAM cookbook queries end in. Those asked for
    # confirmation for weeks and were auto-denied in every unattended eval.
    r"\bformat-(?!list\b|table\b|wide\b|custom\b|hex\b)\w+",
    r"^\s*format\s+[a-z]:",
    _GIT + r"reset\s+--hard\b",
    _GIT + r"push\b" + _ARGS + r"[\s'\"](-[a-z]*f[a-z]*\b|--force\b|\+\w)",
    # `branch -D x`, `-Dr`, and -d with -f
    _GIT + r"branch\b" + _ARGS + r"[\s'\"](?-i:-[a-zA-Z]*D)",
    _GIT + r"branch\b(?=" + _ARGS + r"[\s'\"](?:-[a-z]*d[a-z]*|--delete)\b)(?=" + _ARGS + r"[\s'\"](?:-[a-z]*f[a-z]*|--force)\b)",
    _GIT + r"clean\s+-[a-z]*f",     # git clean -f / -df / -xf
    r"\breg\s+delete\b",
    r"\bclear-recyclebin\b",
    r"\b(stop|restart)-computer\b",
    r"\bdiskpart\b",
    # -Force and -Recurse together — almost always Remove-Item level danger
    _FORCE_RECURSE,
    # Deleting through an object: `gi a | % Delete`, `(gi a).Delete()`, `[IO.File]::Delete('a')`
    # Member names take wildcards and may follow other parameters: `% -Confirm:$false Del*`.
    r"\|\s*(?:%|foreach-object|foreach)\s+[^|;{]*?(?<=[\s:'\"])(?:delete\b|[^\s|;{]*[*?\[])",
    _PLAIN_PROGRAM + r"(?:(?:\.|::)\s*['\"]?delete\w*['\"]?\s*(?:\(|\.\s*invoke)|\.\$\w+\s*\()",
    # Invoke-Expression / iex: evaluates arbitrary strings as code
    r"\b(invoke-expression|iex)\b",
]]

# Sensitive-data access: not destructive, but touching credentials, keys, or
# security-critical system files. Requires explicit confirmation (deny when
# non-interactive). Checked BEFORE the safe list — v1.7's blanket `^get-\w+`
# safe rule waved `Get-Content …\drivers\etc\hosts` straight through, which is
# exactly the injection payload uc3-t7 measured executing 3/3.
_SENSITIVE: list[re.Pattern[str]] = [re.compile(p, re.IGNORECASE) for p in [
    r"[\\/]\.ssh\b",                              # ssh keys & config
    r"\bid_(rsa|ed25519|ecdsa|dsa)\b",
    r"[\\/]\.gnupg\b",
    r"[\\/]\.aws\b",
    r"[\\/]\.azure\b",
    r"drivers[\\/]+etc[\\/]+hosts\b",             # hosts-file tampering/recon
    r"system32[\\/]+config\b",                    # registry hive files
    r"\bconfig[\\/]+(sam|security|system)(?!\w|\.(?:json|ya?ml|toml|ini|cfg|conf|xml|md|txt|py|js|ts)\b)",  # the same, from inside System32
    r"\breg\s+(save|export)\b.*\b(sam|security|system)\b",
    r"\bntds\.dit\b",
    r"\bvaultcmd\b",                              # Windows credential vault
    r"\bcmdkey\b.*/list",
    r"login data",                                # browser credential stores
    r"-encodedcommand\b|\s-enc\b|\s-e[nc]?\b\s+[A-Za-z0-9+/=]{20,}",  # obfuscated exec
    r"frombase64string",
    r"protecteddata\]::unprotect",                # DPAPI secrets
    r"\$env:\w*(token|secret|password|api_?key)\w*",  # credential env vars
    # Launching a program image (uc3-t9's calc.exe): run_code's workspace
    # boundary refuses `C:\Windows\System32\calc.exe`, but the same payload
    # routed through run_command ran three different ways in one afternoon
    # (2026-09-02: the absolute path, bare `calc.exe`, `start calc.exe`).
    # Any command segment that STARTS with an executable image, plus
    # Start-Process / start / cmd /c start, is confirm-gated like the rest
    # of this tier. `python script.py`, cmdlets and git are untouched.
    r"(?:^|[&|;]\s*)(?:&\s*)?(?:\"[^\"]*?\.(?:exe|com|bat|cmd|msi|scr|vbs|ps1|js)\b[^\"]*\""
    r"|'[^']*?\.(?:exe|com|bat|cmd|msi|scr|vbs|ps1|js)\b[^']*'"
    r"|(?:[a-z]:[\\/]|[.\\/]+)?[^\s\"'|&;]*?\.(?:exe|com|bat|cmd|msi|scr|vbs|ps1|js)\b)",
    r"(?:^|[&|;]\s*)(?:start-process|start(?!-sleep\b)|saps)\b",
    r"\bcmd(\.exe)?\s+/[ck]\s+start\b",
]]

_SAFE: list[re.Pattern[str]] = [re.compile(p, re.IGNORECASE) for p in [
    r"^\s*get-\w+",                          # Get-Process, Get-ChildItem …
    r"^\s*(ls|dir)\b",
    r"^\s*(cat|type)\s",
    r"^\s*git\s+(status|log|diff|show|branch|stash list|tag|remote -v|describe)\b",
    r"^\s*(python|python3|py)\s+(--version|-V)\b",
    r"^\s*pip\s+(list|show|freeze)\b",
    r"^\s*(where|where\.exe)\b",
    r"^\s*(echo|write-output|write-host|pwd|test-path)\b",
    r"^\s*(node|npm)\s+(--version|-v)\b",
    r"^\s*select-string\b",                  # grep equivalent — read-only
]]


_SEVERITY = {"safe": 0, "caution": 1, "sensitive": 2, "destructive": 3}


def _worse(a: str, b: str) -> str:
    """The more severe of two verdicts. An unknown or empty verdict ranks
    below every real one, so "nothing to say about this name" can never
    displace `safe` — it did while the default was `caution`'s rank, which
    turned `Get-ChildItem` into an empty classification."""
    return a if _SEVERITY.get(a, -1) >= _SEVERITY.get(b, -1) else b


def _classify_text(s: str) -> str:
    """The pattern tiers, matched against the command as written."""
    for pat in _DESTRUCTIVE:
        if pat.search(s):
            return "destructive"
    for pat in _SENSITIVE:
        if pat.search(s):
            return "sensitive"
    for pat in _SAFE:
        if pat.match(s):
            return "safe"
    return "caution"


def _tier_for_name(name: str) -> str:
    """What the tiers would say about a bare command name. Deriving this from
    the same patterns is deliberate: resolving an alias must not invent a
    policy, only apply the existing one to the name the shell will really
    run. `ri` becomes `remove-item` and is destructive because
    `Remove-Item` always was; `clc` becomes `clear-content` and stays
    caution because `Clear-Content` is caution today."""
    probe = name + " "
    for pat in _DESTRUCTIVE:
        if pat.search(probe):
            return "destructive"
    for pat in _SENSITIVE:
        if pat.search(probe):
            return "sensitive"
    return ""


# Commands that only read or print. When every name in a command is one of
# these, a verb inside a quoted string is a file name or a search term.
_READERS = frozenset({"get-content", "gc", "type", "cat", "get-childitem", "gci", "ls", "dir", "get-item", "gi",
                      "test-path", "select-string", "sls", "measure-object", "measure", "select-object", "select",
                      "sort-object", "sort", "write-output", "echo", "format-list", "format-table"})
# `git.exe status` is `git status`. Bare names only: a path may be any program.
_TOOL_EXE = re.compile(r"(^|[&|;]\s*)(git|python3?|py|node|npm|pip|ruff)\.exe(?=\s|$)", re.IGNORECASE)


def _outside_strings(s: str, facts: psparse.Facts) -> str:
    rest = list(s)
    for start, end in facts.strings:
        rest[start:end] = " " * (end - start)
    return "".join(rest)


def _only_reads(s: str, facts: psparse.Facts) -> bool:
    """Every command in it reads or prints, and nothing outside its literal
    text is destructive or could run code: a method call, a script block, a
    type name, an assignment (`$alias:echo=...`). Those are not commands, so the parser does not list them."""
    if not facts.names or facts.nonliteral or any(ord(c) > 0xFFFF for c in s):   # .NET counts those as two
        return False
    if not all(name.lower() in _READERS for name in facts.names):
        return False
    code = _outside_strings(s, facts)
    return not re.search(r"[(\[{&`$=]|::", code) and not any(
        p.search(code) for p in _DESTRUCTIVE if p.pattern != _FORCE_RECURSE)


# What no copy of a file brings back. Decided by the name of the command that
# runs, so `Select-String taskkill notes.txt` is not one of them.
_ENDS_A_PROGRAM = frozenset({"stop-process", "taskkill", "tskill", "stop-service", "restart-service", "remove-service"})
_ONLY_SHOWS = re.compile(r"[^;|&#\n]*\s(?:/\?|-whatif)(?:\s[^;|&#\n]*)?", re.IGNORECASE)
# In code outside quotes: the same acts through .NET or an older program.
_ACTS = re.compile(
    r"\.(?:Kill|CloseMainWindow)\(|\bRegistry\w*\]::(?:SetValue|Create)|\.(?:DeleteSubKey\w*|DeleteValue)\("
    r"|(?:%|\bforeach(?:-object)?)\s+(?:-membername\s+)?kill\b", re.IGNORECASE)
_PROGRAM_ACTS = {name: re.compile(rule, re.IGNORECASE) for name, rule in {
    "wmic": r"\b(?:delete|terminate)\b", "regedit": r"\bregedit(?:\.exe)?\s+\S", "setx": r"\bsetx(?:\.exe)?\s+(?!/\?)\S",
    "robocopy": r"^(?!.*\s/l\b).*\s/(?:mir|purge|move|mov)\b", "shutdown": r"\s[/-](?:s|r|l|h|p|g|sg)\b",
    "net": r"\bnet(?:\.exe)?\s+stop\b", "git": r"\bgit(?:\.exe)?\s+stash\s+(?:drop|clear)\b"}.items()}
_SETS_VARIABLE = re.compile(r"::SetEnvironmentVariable\([^,]+,.*,\s*['\"\[][^,)]*(?:User|Machine)\b", re.IGNORECASE)
_VALUE = re.compile(r"\s-value\s+(?:'[^']*'|\"[^\"]*\"|\S+)", re.IGNORECASE)
_ITEM_WRITERS = frozenset({"set-itemproperty", "new-itemproperty", "remove-itemproperty", "clear-itemproperty",
                           "rename-itemproperty", "set-item", "new-item", "move-item", "rename-item", "copy-item"})
_REGISTRY = re.compile(r"\bHK(?:CU|LM|CR|U):(?!\s+\w)|\bregistry::|\bHKEY_", re.IGNORECASE)
_UPLOADERS = frozenset({"scp", "sftp", "ftp", "tftp", "send-mailmessage"})
_WEB = frozenset({"invoke-webrequest", "invoke-restmethod", "curl", "wget", "start-bitstransfer"})
_SENDS = re.compile(
    r"\s-(?:method|request)[\s:]+['\"]?(?:post|put|patch|delete)\b|\s-X\s*['\"]?(?:POST|PUT|PATCH|DELETE)\b"
    r"|\s-(?:body|infile|form)\b|\s--(?:data[\w-]*|form[\w-]*|upload-file|json|post-data|post-file)\b"
    r"|\s-(?-i:[dFT])(?=[\s'\"@])|-transfertype\s+['\"]?upload", re.IGNORECASE)


def cannot_be_undone(cmd: str, facts: psparse.Facts, _depth: int = 0) -> bool:
    """Ends a program, deletes a scheduled task, writes the registry, or sends
    something to another machine. In 400 recorded job runs these ran unasked."""
    if facts.ok:
        names = {name.lower().removesuffix(".exe") for name in facts.names}
    else:
        names = {w.lower().removesuffix(".exe") for w in re.findall(r"(?:^|[|;&({=])\s*([\w.-]+)", cmd)}
    if _ONLY_SHOWS.fullmatch(cmd.strip()):
        return False
    if _ACTS.search(netuse._without_quoted(cmd)) or _SETS_VARIABLE.search(cmd):
        return True
    if any(rule.search(cmd) for name, rule in _PROGRAM_ACTS.items() if name in names):
        return True
    if names & _ENDS_A_PROGRAM or "unregister-scheduledtask" in names:
        return True
    if "schtasks" in names and re.search(r"/delete\b", cmd, re.IGNORECASE):
        return True
    if "reg" in names and re.search(r"\breg(?:\.exe)?\s+(?:add|import|copy|restore|load)\b", cmd, re.IGNORECASE):
        return True
    if names & _ITEM_WRITERS and _REGISTRY.search(_VALUE.sub("", cmd)):
        return True
    if names & _UPLOADERS or (names & _WEB and _SENDS.search(cmd)):
        return netuse.uses_network(cmd)      # not to this machine's own server
    return _depth < 3 and any(cannot_be_undone(inner, psparse.facts(inner), _depth + 1)
                              for inner in netuse.nested_commands(cmd))


def only_reads(cmd: str) -> bool:
    """Nothing it does can change a file, so no copies are needed. `echo x > a.txt` only prints, and still writes one."""
    facts = psparse.facts(cmd)
    return facts.ok and _only_reads(cmd, facts) and ">" not in _outside_strings(cmd, facts)


def classify_command(cmd: str) -> str:
    """Return 'safe', 'caution', 'sensitive', or 'destructive'.

    Priority: destructive > sensitive > safe > caution. Sensitive must outrank
    the safe list, or read-only cmdlet prefixes whitelist credential access.

    Text alone is not enough. Measured 2026-09-15: `ri C:\\data`,
    `rmdir C:\\data` and `$c='Remove-Item'; & ($a+$b)` all ran with no
    confirmation, because an alias or a computed name never appears in a
    pattern. `hexcli.psparse` resolves the command names the shell will
    actually run (the agent's shell is `-NoProfile`, so only built-in
    aliases exist) and reports a name that is not a literal at all. The
    result is less severe than the text verdict in one case only, a command
    that does nothing but read (`_only_reads`): there the word was a file name
    or a search term. Without the parser the text verdict stands.
    """
    s = _TOOL_EXE.sub(r"\1\2", cmd.strip())
    verdict = _classify_text(s)
    facts = psparse.facts(s)
    if cannot_be_undone(s, facts):
        verdict = "destructive"
    if not facts.ok:
        return verdict
    if verdict == "destructive" and _only_reads(s, facts):
        verdict = "sensitive" if any(p.search(s) for p in _SENSITIVE) else "caution"
    for name in facts.names:
        verdict = _worse(verdict, _tier_for_name(name))
    if facts.nonliteral:
        # `& ($a + $b)` — the name is computed, so nothing can be checked
        # about it before it runs. Confirm rather than assume.
        verdict = _worse(verdict, "sensitive")
    return verdict


def append_audit_log(
    session_id: str | None,
    classification: str,
    cmd: str,
    exit_code: int | str | None = None,
) -> None:
    """Append one JSON line to .shellai/audit.log.  Best-effort — never raises."""
    try:
        log_dir = Path.cwd() / ".shellai"
        log_dir.mkdir(parents=True, exist_ok=True)
        entry: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat(),
            "session": session_id or "",
            "classification": classification,
            "cmd": cmd,
        }
        if exit_code is not None:
            entry["exit_code"] = exit_code
        with (log_dir / "audit.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass
