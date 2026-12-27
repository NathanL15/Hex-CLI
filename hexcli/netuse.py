"""Does a command reach another machine? For network_access "deny".

`network.offline_env` stops the programs that take their proxy from the
environment (git, pip, npm, most scripts), so those are not looked for here
and `pip list` or a local clone still works. This finds the ones that open a
connection of their own. It is a check on what the model plainly asks for, not
a firewall.
"""
from __future__ import annotations

import re

from . import psparse

_CLIENTS = frozenset({
    "invoke-webrequest", "invoke-restmethod", "iwr", "irm", "curl", "wget", "start-bitstransfer", "send-mailmessage",
    "test-connection", "test-netconnection", "tnc", "resolve-dnsname", "ssh", "scp", "sftp", "ftp", "tftp", "telnet",
    "bitsadmin", "ping", "tracert", "pathping", "nslookup", "winget"})
_CLIENT_WORD = re.compile(
    r"(?<![\w./\\-])(" + "|".join(sorted(map(re.escape, _CLIENTS), key=len, reverse=True)) + r")(?:\.exe)?(?![\w.\\-])",
    re.IGNORECASE)
# `curl --version` asks curl, not a server.
_ABOUT_ITSELF = re.compile(
    r"(?:curl|wget|ssh|winget)(?:\.exe)?\s+(?:--version|--help|--info|-V|-h|-\?|list\b.*)", re.IGNORECASE)
_DOTNET = re.compile(r"\bnet\.(?:webclient|webrequest|http|sockets|mail|dns)\b", re.IGNORECASE)
_INLINE_CODE = re.compile(
    r"\b(?:python3?|py|node)(?:\.exe)?\s+(?:-\w+\s+)*?-[ce]\b.*?(?:\burllib\.request\b|\brequests\.\w|\bhttpx\.\w"
    r"|\baiohttp\.\w|\bhttp\.client\b|\bsocket\.\w|\bftplib\.\w|\bsmtplib\.\w|\bfetch\(|\burlopen\()",
    re.IGNORECASE | re.DOTALL)
# A shell or an opener with a command in its arguments: that one is read too.
_NESTED = re.compile(
    r"(?:^|[\s({;&|])(?:cmd(?:\.exe)?\s+/[ck]\s+|(?:powershell|pwsh)(?:\.exe)?\s+"
    r"(?:-(?:nologo|noprofile|noninteractive)\s+|-(?:executionpolicy|ep)\s+\S+\s+)*(?:-c(?:ommand)?\s+)?(?!-)"
    r"|(?:start-process|start|saps)\s+(?:-filepath\s+)?)(.+)", re.IGNORECASE | re.DOTALL)
_OPENERS = frozenset({"start-process", "start", "saps", "explorer", "invoke-item", "ii", "msedge", "chrome", "firefox"})
_URL_HOST = re.compile(r"\b(?:https?|ftp|wss?)://(\[[^\]]*\]|[^\s/\"'`)?#]+)", re.IGNORECASE)
_HERE = r"(?:localhost|127(?:\.\d+){3}|\[?::1\]?)"
_LOOPBACK_HOST = re.compile(_HERE + r"(?::[\w${}]*)?", re.IGNORECASE)
_LOOPBACK_WORD = re.compile(r"(?<![\w.:@/\\-])" + _HERE + r"(?::\d+)?(?![\w.@-])", re.IGNORECASE)
_SHARE = re.compile(
    r"(?:^|[\s\"'=,])\\\\(?!localhost\\|wsl\$|wsl\.localhost\\)[A-Za-z0-9][\w.-]+\\[A-Za-z0-9_][\w$.-]+", re.IGNORECASE)
_SEPARATORS = re.compile(r"[;|&\n]")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


def _without_quoted(cmd: str) -> str:
    """The same length, with the inside of every quoted string blanked."""
    return _QUOTED.sub(lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], cmd)


def _stays_here(text: str) -> bool:
    hosts = _URL_HOST.findall(text)
    if hosts:
        return all(_LOOPBACK_HOST.fullmatch(h) for h in hosts)
    return bool(_LOOPBACK_WORD.search(text))


def nested_commands(cmd: str) -> list[str]:
    """What `cmd /c ...`, `powershell -Command ...` and `Start-Process ...` are given to run."""
    out = []
    for nested in _NESTED.finditer(_without_quoted(cmd)):
        inner = cmd[nested.start(1):].strip()
        if len(inner) > 1 and inner[0] in "\"'" and inner[0] in inner[1:]:
            inner = inner[1:inner.rindex(inner[0])]
        if inner:
            out.append(inner)
    return out


def uses_network(cmd: str, _depth: int = 0) -> bool:
    if _SHARE.search(cmd):
        return True
    code = _without_quoted(cmd)
    facts = psparse.facts(cmd)
    names = {n.removesuffix(".exe") for n in facts.names} if facts.ok else {
        w.lower().removesuffix(".exe") for w in re.findall(r"(?:^|[|;&({=]\s*)([\w.-]+)", code)}
    # Each part answers for itself: a request to localhost does not excuse what it is piped to.
    start = 0
    for end in [*(m.start() for m in _SEPARATORS.finditer(code)), len(cmd)]:
        part, bare = cmd[start:end], code[start:end]
        start = end + 1
        client = names & _CLIENTS and _CLIENT_WORD.search(bare) and not _ABOUT_ITSELF.fullmatch(part.strip())
        opened = names & _OPENERS and _URL_HOST.search(part)
        if (client or opened or _DOTNET.search(bare)) and not _stays_here(part):
            return True
    inline = _INLINE_CODE.search(cmd)
    if inline and not _stays_here(cmd[inline.start():]):
        return True
    return _depth < 3 and any(uses_network(inner, _depth + 1) for inner in nested_commands(cmd))
