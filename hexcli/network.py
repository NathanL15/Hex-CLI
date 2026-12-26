#!/usr/bin/env python3
"""hexcli.network — Online detection and URL fetching for the fetch_url tool."""
from __future__ import annotations

import html.parser
import http.client
import ipaddress
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# Online probe — cached 30 s
# ---------------------------------------------------------------------------

_online_result: bool | None = None
_online_ts: float = 0.0
_ONLINE_TTL = 30.0
_PROBE_HOST = "8.8.8.8"
_PROBE_PORT = 53
_PROBE_TIMEOUT = 0.2  # 200 ms


def is_online() -> bool:
    """Return True if the internet appears reachable. Result is cached for 30 s."""
    global _online_result, _online_ts
    now = time.monotonic()
    if _online_result is not None and now - _online_ts < _ONLINE_TTL:
        return _online_result
    try:
        sock = socket.create_connection((_PROBE_HOST, _PROBE_PORT), timeout=_PROBE_TIMEOUT)
        sock.close()
        result = True
    except OSError:
        result = False
    _online_result = result
    _online_ts = now
    return result


# ---------------------------------------------------------------------------
# URL security check
# ---------------------------------------------------------------------------

def _is_blocked_url(url: str) -> str | None:
    """Return an error string if the URL should be blocked, None if safe to fetch."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return "fetch_url: invalid URL."

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return f"fetch_url: only http/https URLs are allowed (got scheme {scheme!r})."

    host = (parsed.hostname or "").lower()
    if not host:
        return "fetch_url: URL has no host."
    name = host.rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return "fetch_url: private/local addresses are blocked."

    # 2130706433 and 0x7f.1 are 127.0.0.1 to some clients and proxies.
    try:
        if not _is_public(socket.inet_ntoa(socket.inet_aton(name))):
            return f"fetch_url: private address {host!r} is blocked."
    except (OSError, UnicodeError):
        pass    # a name, or IPv6
    # Where a public-looking name points is only known by asking.
    try:
        found = {str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return None     # no such name here: the request reports that itself
    if not all(_is_public(a) for a in found):
        return f"fetch_url: private address {host!r} is blocked."
    return None


# Where some VPN clients put every public name.
_VPN_NAMES = ipaddress.ip_network("198.18.0.0/15")


def _is_public(address: str) -> bool:
    addr = ipaddress.ip_address(address.split("%")[0])
    mapped = getattr(addr, "ipv4_mapped", None)
    addr = mapped or addr
    return (addr.is_global or addr in _VPN_NAMES) and not addr.is_multicast


class _Blocked(OSError):
    pass


def _public_connection(address: tuple[str, int], *args: object, **kwargs: object) -> socket.socket:
    """A name may answer the check above with one address and the connection
    with another, so the address reached is checked before anything is sent."""
    sock = socket.create_connection(address, *args, **kwargs)  # type: ignore[arg-type]
    if not _is_public(str(sock.getpeername()[0])):
        sock.close()
        raise _Blocked(f"private address {address[0]!r} is blocked.")
    return sock


class _HTTP(http.client.HTTPConnection):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._create_connection = _public_connection


class _HTTPS(http.client.HTTPSConnection):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._create_connection = _public_connection


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPS, req)


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        block = _is_blocked_url(newurl)
        if block:
            raise _Blocked(block.removeprefix("fetch_url: "))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    """Behind a proxy the connection goes to the proxy, which is often on a
    private address, so there only the names are checked."""
    proxies = urllib.request.getproxies()      # {'no': ...} alone is not a proxy
    checked = [h for scheme, h in (("http", _HTTPHandler), ("https", _HTTPSHandler)) if scheme not in proxies]
    return urllib.request.build_opener(_Redirects, *checked)


_NOWHERE = "http://127.0.0.1:9"      # the discard port: nothing listens, a connection is refused at once


def offline_env() -> dict[str, str]:
    """The environment of a program started under network_access "deny". Most
    programs take their proxy from it, and git its allowed protocols. This
    machine stays reachable. A program that ignores both can still connect."""
    env = {k: v for k, v in os.environ.items() if k.lower() not in (
        "http_proxy", "https_proxy", "all_proxy", "ftp_proxy", "no_proxy")}
    env.update(HTTP_PROXY=_NOWHERE, HTTPS_PROXY=_NOWHERE, ALL_PROXY=_NOWHERE, FTP_PROXY=_NOWHERE,
               NO_PROXY="localhost,.localhost,127.0.0.1,::1,[::1]", GIT_ALLOW_PROTOCOL="file")
    return env


# ---------------------------------------------------------------------------
# HTML stripping
# ---------------------------------------------------------------------------

class _StripHTML(html.parser.HTMLParser):
    _SKIP = frozenset({"script", "style", "nav", "header", "footer", "aside"})
    _BLOCK = frozenset({"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "section", "article"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK and not self._skip_depth:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]+", " ", text)
        return text.strip()


# ---------------------------------------------------------------------------
# fetch_url
# ---------------------------------------------------------------------------

def fetch_url(url: str, max_chars: int = 2500) -> str:
    """Fetch a URL and return plain text. Blocks private IPs and non-HTTP/HTTPS schemes."""
    block = _is_blocked_url(url)
    if block:
        return block

    if not is_online():
        return "fetch_url: no network connection available."

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "hexcli/1.7 (local agent; +https://github.com/NathanL15/Hex-CLI)"},
        )
        with _opener().open(req, timeout=10) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw = resp.read(max_chars * 8)
    except urllib.error.HTTPError as exc:
        return f"fetch_url: HTTP {exc.code} {exc.reason} — {url}"
    except _Blocked as exc:
        return f"fetch_url: {exc}"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, _Blocked):
            return f"fetch_url: {exc.reason}"
        return f"fetch_url: could not reach {url!r}: {exc.reason}"
    except Exception as exc:
        return f"fetch_url: error — {exc}"

    try:
        text_raw = raw.decode("utf-8", errors="replace")
    except Exception:
        text_raw = raw.decode("latin-1", errors="replace")

    if "html" in content_type.lower() or text_raw.strip().lower().startswith("<!"):
        parser = _StripHTML()
        try:
            parser.feed(text_raw)
            text = parser.get_text()
        except Exception:
            text = text_raw
    else:
        text = text_raw

    if len(text) > max_chars:
        text = text[:max_chars] + f"\n...[truncated to {max_chars} chars]"

    return text or f"(empty response from {url})"
