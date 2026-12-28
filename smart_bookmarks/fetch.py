"""Small public-URL-only fetcher. DNS is validated and the connection is pinned.

Only direct HTTP(S) connections are made. No proxy environment, cookies, browser,
JavaScript or active page resources are used.
"""
from __future__ import annotations

import codecs
import http.client
import ipaddress
import json
import os
import subprocess
import sys
import re
import socket
import ssl
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_URL = 2048
MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 100_000
MAX_REDIRECTS = 4
TOTAL_TIMEOUT = 15
PUBLIC_PORTS = {"http": 80, "https": 443}


class FetchError(Exception):
    """Safe, user-facing ingestion failure."""


@dataclass(frozen=True)
class Page:
    url: str
    title: str
    text: str


def normalize_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_URL or not value:
        raise FetchError("URL is missing or too long")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in value) or "\\" in value:
        raise FetchError("URL contains unsafe characters")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise FetchError("Invalid URL") from exc
    if scheme not in PUBLIC_PORTS or not host or parts.username is not None or parts.password is not None:
        raise FetchError("Only public HTTP(S) URLs without credentials are supported")
    if port is not None and port != PUBLIC_PORTS[scheme]:
        raise FetchError("Only standard HTTP(S) ports are supported")
    if "%" in host:
        raise FetchError("Invalid hostname")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError as exc:
            raise FetchError("Invalid hostname") from exc
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host) or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in host.split(".")
        ):
            raise FetchError("Invalid hostname")
        if "." not in host or host.endswith((".localhost", ".local", ".internal", ".home", ".lan")):
            raise FetchError("Only public hostnames are supported")
    else:
        _check_ip(ip)
        host = f"[{ip}]" if ip.version == 6 else str(ip)
    # urllib's HTTP client accepts ASCII request-targets; percent-encode non-ASCII.
    from urllib.parse import quote
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
    return urlunsplit((scheme, host, path, query, ""))


def fetchable_url(value: str) -> str:
    """Save query-bearing URLs, but never transmit their query to a website.

    There is no reliable way to distinguish innocuous parameters from bearer
    credentials, one-time links or side-effecting actions.
    """
    url = normalize_url(value)
    if urlsplit(url).query:
        raise FetchError("URL has query parameters; saved without automatic fetching")
    return url


def _check_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if (not ip.is_global or ip.is_multicast or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_unspecified):
        raise FetchError("Destination is not a public IP address")
    if isinstance(ip, ipaddress.IPv6Address):
        # Disallow address transition mechanisms and scoped/mapped IPv6.
        if ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48"):
            raise FetchError("IPv6 site-local and transition addresses are not supported")


def resolve_public(host: str, port: int) -> list[str]:
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise FetchError("Could not resolve website") from exc
    ips = []
    for family, _, _, _, sockaddr in answers:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = ipaddress.ip_address(sockaddr[0])
        _check_ip(ip)  # fail closed even if another answer is public
        if str(ip) not in ips:
            ips.append(str(ip))
    if not ips:
        raise FetchError("Could not resolve a public IP address")
    return ips


class PinnedConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, ip: str, https: bool, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip
        self._https = https

    def connect(self) -> None:
        # Construct socket directly with a numeric address, avoiding any second DNS lookup.
        ip = ipaddress.ip_address(self._ip)
        _check_ip(ip)
        sock = socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect((str(ip), self.port))
            if self._https:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
            self.sock = sock
        except BaseException:
            sock.close()
            raise


class TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "nav", "footer"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "section", "article", "tr", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.skipped: list[str] = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipped.append(tag)
        elif not self.skipped:
            if tag == "title":
                self.in_title = True
            elif tag in self.BLOCK:
                self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skipped:
            if tag == self.skipped[-1]:
                self.skipped.pop()
            return
        if tag == "title":
            self.in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skipped:
            return
        if self.in_title:
            self.title_parts.append(data)
        else:
            self.parts.append(data)


def extract_text(data: str, mime: str, url: str) -> Page:
    if mime == "text/plain":
        title, text = "", data
    else:
        parser = TextExtractor()
        parser.feed(data)
        parser.close()
        title = " ".join(" ".join(parser.title_parts).split())
        text = " ".join(parser.parts)
    text = "\n".join(line for line in (" ".join(line.split()) for line in text.splitlines()) if line)
    if not text.strip():
        raise FetchError("Page contains no readable text")
    return Page(url, title[:300], text[:MAX_TEXT])


def fetch_page(value: str) -> Page:
    url = fetchable_url(value)
    deadline = time.monotonic() + TOTAL_TIMEOUT
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        assert parts.hostname
        port = PUBLIC_PORTS[parts.scheme]
        ips = resolve_public(parts.hostname, port)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchError("Website timed out")
        con = None
        for ip in ips:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            candidate = PinnedConnection(parts.hostname, port, ip, parts.scheme == "https", min(5, remaining))
            try:
                candidate.connect()
            except OSError:
                candidate.close()
                continue
            con = candidate
            break
        if con is None:
            raise FetchError("Could not connect to website")
        try:
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            con.request("GET", target, headers={"User-Agent": "SmartBookmarks/0.1", "Accept": "text/html,text/plain;q=0.9", "Accept-Encoding": "identity", "Connection": "close"})
            resp = con.getresponse()
            if resp.status in {301, 302, 303, 307, 308}:
                dest = resp.getheader("Location")
                if not dest:
                    raise FetchError("Invalid redirect")
                url = fetchable_url(urljoin(url, dest))
                continue
            if resp.status != 200:
                raise FetchError(f"Website returned HTTP {resp.status}")
            if not resp.getheader("Content-Type"):
                raise FetchError("Website did not identify its content type")
            content_type = resp.headers.get_content_type()
            if content_type not in {"text/html", "text/plain", "application/xhtml+xml"}:
                raise FetchError("Only HTML and plain text pages are supported")
            if resp.getheader("Content-Encoding", "identity").lower() not in ("identity", ""):
                raise FetchError("Encoded responses are not supported")
            charset = resp.headers.get_content_charset() or "utf-8"
            try:
                # The decoder must be a text codec.
                codecs.lookup(charset)
            except LookupError:
                charset = "utf-8"
            length = resp.getheader("Content-Length")
            if length and (not length.isdecimal() or int(length) > MAX_BYTES):
                raise FetchError("Page exceeds size limit")
            buf = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise FetchError("Website timed out")
                chunk = resp.read1(min(65536, MAX_BYTES + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    raise FetchError("Page exceeds size limit")
            try:
                decoded = buf.decode(charset, errors="replace")
            except (LookupError, UnicodeError):
                decoded = buf.decode("utf-8", errors="replace")
            return extract_text(decoded, content_type, url)
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            raise FetchError("Could not read website") from exc
        finally:
            con.close()
    raise FetchError("Too many redirects")

def fetch_page_bounded(value: str) -> Page:
    """Run the DNS/socket/parser workload in a killable subprocess.

    Socket inactivity timeouts alone cannot bound blocking DNS or a peer
    trickling response headers. A hard parent deadline covers both; the child
    receives only a validated URL on stdin, not account/model credentials.
    """
    value = fetchable_url(value)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "smart_bookmarks.fetch"],
            input=value, text=True, encoding="utf-8", capture_output=True,
            env={k: v for k, v in os.environ.items() if k in
                 {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR"}},
            timeout=TOTAL_TIMEOUT + 2, check=False,
        )
        if result.returncode:
            raise FetchError("Website reader failed")
        payload = json.loads(result.stdout)
        if "error" in payload:
            raise FetchError(payload["error"])
        return Page(payload["url"], payload["title"], payload["text"])
    except subprocess.TimeoutExpired:
        raise FetchError("Website timed out") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise FetchError("Website reader failed") from None


if __name__ == "__main__":
    # This subprocess runs the bounded public URL reader only, not the web or
    # model service. Never print an exception containing request details.
    try:
        page = fetch_page(sys.stdin.read(MAX_URL + 1))
        print(json.dumps({"url": page.url, "title": page.title, "text": page.text}))
    except FetchError as exc:
        print(json.dumps({"error": str(exc)}))
