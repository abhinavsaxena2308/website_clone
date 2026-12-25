"""Website cloner with a local web UI, plus a Payload CMS project generator.

Run:  python cloner.py   ->  open http://localhost:8000
The standard library is enough for plain cloning. Sites that render with JavaScript also need
Playwright (see requirements.txt).
"""
import atexit
import codecs
import datetime
import errno
import gzip
import hashlib
import html as htmlmod
import http.client
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import queue as _queue
import random
import urllib.robotparser
import uuid
import zipfile
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urldefrag, urljoin, urlparse, urlsplit, urlunparse, urlunsplit

import payload_gen
from compare import BLOCKED_HOSTS, SCROLL_JS, BrowserUnavailable, capture_pair, cookie_objects, launch_browser
import carousel
import fidelity
import reveal

ROOT = os.path.dirname(os.path.abspath(__file__))
# Point CLONER_DATA_DIR at a persistent volume in production. Everything cloned or generated lives under it.
OUT_DIR = os.path.abspath(os.environ.get("CLONER_DATA_DIR") or os.path.join(ROOT, "website_cloned"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SimpleCloner/1.0"
CTX = ssl.create_default_context()
HOST = os.environ.get("CLONER_HOST", "127.0.0.1")
PORT = int(os.environ.get("CLONER_PORT", "8000"))
# Host names this server answers to. Add your public name (for example "cloner.example.com") when you
# deploy behind a proxy: CLONER_ALLOWED_HOSTS="cloner.example.com".
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"} | {
    x.strip().lower() for x in os.environ.get("CLONER_ALLOWED_HOSTS", "").split(",") if x.strip()}
ALLOWED_ORIGINS = {f"{scheme}://{h}" for h in ALLOWED_HOSTS for scheme in ("http", "https")}


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# CLONER_ALLOWED_HOSTS=* accepts any address: for a server on a trusted internal network.
ANY_HOST = "*" in ALLOWED_HOSTS
# CLONER_SHARED=1: everyone who opens the server sees and manages the same sites (no per-browser workspaces).
SHARED = os.environ.get("CLONER_SHARED") == "1"
SHARED_FOLDER = hashlib.sha256(b"cloner-shared-workspace").hexdigest()[:32]
# By default "Build CMS" only generates the project to download (CMS ZIP): no npm, no database and no dev servers on
# the server. CLONER_CMS_DEV=1 lets the server install, seed and run the CMS itself (it then needs a PostgreSQL URL).
CMS_DEV = os.environ.get("CLONER_CMS_DEV", "0").strip().lower() in ("1", "true", "yes", "on")
MAX_CLONES = _int_env("CLONER_MAX_CLONES", 4)          # clones running at once on the whole server (0 = no limit)
MAX_BUILDS = _int_env("CLONER_MAX_BUILDS", 2)          # CMS builds running at once
MAX_PER_USER = _int_env("CLONER_MAX_PER_USER", 2)      # clones one browser may run at once (not used in shared mode)
MAX_DEV_SERVERS = _int_env("CLONER_MAX_DEV_SERVERS", 3)
log = logging.getLogger("cloner")
access_log = logging.getLogger("cloner.access")
MAX_BODY = 1 << 20
MAX_JOBS = 40

ASSET_ATTRS = {("img", "src"), ("img", "srcset"), ("source", "src"), ("source", "srcset"),
               ("script", "src"), ("link", "href"), ("video", "src"), ("video", "poster"),
               ("audio", "src"), ("input", "src"), ("img", "data-src")}
PAGE_ATTRS = {("a", "href")}
CSS_URL = re.compile(r"""url\(\s*['"]?([^'")]+)['"]?\s*\)""", re.I)
DOC_EXT = r"\.(pdf|docx?|xlsx?|pptx?|csv|txt|zip|rar|7z|jpe?g|png|gif|webp|svg|mp4|mp3|webm)$"
CSS_IMPORT = re.compile(r"""@import\s+['"]([^'"]+)['"]""", re.I)
DEFAULT_PORTS = {"http": 80, "https": 443}
HTTP_URL = re.compile(r"https?://", re.I)
ASSET_TIMEOUT, ASSET_RETRIES = 10, 2     # assets fail fast; a whole page may take longer
REPORT_CAP = 500                          # entries per list in report.json
TOOL_FILES = ("meta.json", "report.json", "manifest.json", "crawl_state.json", "thumb.jpg")
TOOL_DIRS = ("payload", "_compare")        # folders inside a site folder that are not part of the copy
RENDER_MODES = ("auto", "always", "never")
CACHE_LIMIT = 64 << 20                 # bytes of browser downloads kept in memory
MAX_PAGE_BYTES = 25 << 20              # a "page" bigger than this is not a web page worth copying
CONNECT_TIMEOUT = 6                    # seconds to open a connection; reading may take longer
BINARY_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|csv|txt|zip|rar|7z|jpe?g|png|gif|webp|avif|ico|mp4|mp3|webm|woff2?|ttf|otf|eot|css|m?js)$", re.I)
MAX_SEEN = 200_000                     # links remembered while crawling; past this new ones are ignored
# "Clone the whole site" has no page count of its own; this is the safety stop (and the sitemap read limits)
_fsm = os.environ.get("CLONER_FULL_SITE_MAX", "").strip()
FULL_SITE_MAX = int(_fsm) if _fsm.isdigit() and int(_fsm) > 0 else 5000
SITEMAP_MAX_FILES = 60                 # sitemap files read per site (an index points at many)
SITEMAP_MAX_URLS = 50_000
WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _mb_env(name, default_mb):
    try:
        return int(float(os.environ.get(name) or default_mb) * (1 << 20))
    except ValueError:
        return int(default_mb * (1 << 20))


MAX_ASSET_BYTES = _mb_env("CLONER_MAX_ASSET_MB", 150)    # one file
MAX_SITE_BYTES = _mb_env("CLONER_MAX_SITE_MB", 2048)     # everything one clone saves

# Page links are written as a marker first and resolved once we know which pages were really saved.
PAGE_MARK = "__cloner_page__"
PAGE_RE = re.compile(re.escape(PAGE_MARK) + r"([^!\"'\s<>]*)!")


# ---------------------------------------------------------------- URL helpers
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_QUERY_SAFE = "/?%:@!$&'()*+,;=-._~[]"
_BARE_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_PCT_LOWER = re.compile(r"%[0-9a-f]{2}")


def _encode_part(text, safe):
    text = _BARE_PERCENT.sub("%25", text)                    # a lone % is not an escape
    text = quote(text, safe=safe)                             # spaces, control and non-ASCII characters
    return _PCT_LOWER.sub(lambda m: m.group(0).upper(), text)  # %2f and %2F are the same URL


def encode_url(url):
    """Make a URL safe to send: IDNA host, percent-encoded path/query/fragment.

    Existing %XX escapes and URL delimiters are kept, so already-valid URLs are returned unchanged
    (no %20 -> %2520). Spaces, control characters and non-ASCII text become UTF-8 escapes.
    """
    url = (url or "").strip()
    try:
        s = urlsplit(url)
    except ValueError:
        return url
    netloc = s.netloc
    try:
        netloc.encode("ascii")
    except UnicodeEncodeError:
        userinfo, at, hostport = netloc.rpartition("@")
        host, port = hostport, ""
        if not hostport.startswith("[") and ":" in hostport:
            host, _, port = hostport.rpartition(":")
            port = ":" + port
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass  # leave it; the request will fail fast instead of retrying
        netloc = userinfo + at + host + port
    return urlunsplit((s.scheme, netloc, _encode_part(s.path, _PATH_SAFE),
                       _encode_part(s.query, _QUERY_SAFE), _encode_part(s.fragment, _QUERY_SAFE)))


def _private_network_guard(url):
    """Optional SSRF guard: block loopback/link-local/private addresses when enabled."""
    if os.environ.get("CLONER_BLOCK_PRIVATE_NETWORKS", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    try:
        host = urlparse(url).hostname
        if not host:
            raise ValueError("URL has no host")
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
        if not addresses:
            raise ValueError("host could not be resolved")
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise ValueError(f"private or non-public address blocked: {address}")
    except ValueError:
        raise
    except (socket.gaierror, OSError) as e:
        raise ValueError(f"host could not be resolved safely: {e}") from e


def cache_key(url):
    """Key for the browser-response cache. Decoded, so Playwright's encoding of a URL and the one we
    build from the HTML (which may differ in how a quote or space is escaped) still meet."""
    return unquote(encode_url(urldefrag(url)[0]))


def normalize_url(url):
    """Canonical dictionary key: no fragment, lower-case scheme and host, default port dropped, '/' for empty path."""
    url = urldefrag(encode_url(url))[0]
    p = urlparse(url)
    scheme = p.scheme.lower()
    if scheme not in ("http", "https") or not p.hostname:
        return url
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = p.port
    except ValueError:
        port = None
    if port and port != DEFAULT_PORTS[scheme]:
        host += f":{port}"
    return urlunparse((scheme, host, p.path or "/", p.params, p.query, ""))


def host_key(url):
    """Host identity for 'same site' checks: case-insensitive, www. and default ports ignored."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    try:
        port = p.port
    except ValueError:
        port = None
    if port and port != DEFAULT_PORTS.get(p.scheme.lower()):
        host += f":{port}"
    return host


def decode_body(data, ctype):
    """Decode a response. Uses the declared charset (header, BOM, then <meta>/@charset); if nothing is declared,
    UTF-8 when it is valid and Windows-1252 otherwise, so old Latin-1 pages do not turn into mojibake."""
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    charset = None
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    if m:
        charset = m.group(1)
    else:
        m = re.search(rb"""(?:<meta[^>]+charset\s*=|@charset\s+)\s*["']?\s*([\w-]+)""", data[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    if charset:
        try:
            return data.decode(codecs.lookup(charset).name, "replace")
        except LookupError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


class SoftNotFound(Exception):
    """The server answered 200 with a web page where a file was expected (many sites do this for missing files)."""


def scheme_candidates(url, prefer_https=False):
    """The addresses to try for a URL: an http:// link is also tried as https:// (many sites dropped plain http,
    and old links in their pages still use it). Unusual ports are left alone."""
    if not url[:7].lower() == "http://":
        return [url]
    s = urlsplit(url)
    if s.port not in (None, 80):
        return [url]
    https = "https://" + url[7:]
    https = re.sub(r"^(https://[^/:?#]+):80(?=[/?#]|$)", r"\1", https, flags=re.I)
    return [https, url] if prefer_https else [url, https]


class TooLarge(ValueError):
    """A response is bigger than we are willing to hold. Not retried."""


class DiskFull(RuntimeError):
    """The disk ran out of space. Ends the whole clone."""


def _is_timeout(e):
    return isinstance(e, (TimeoutError, socket.timeout)) or (
        isinstance(e, urllib.error.URLError) and isinstance(e.reason, (TimeoutError, socket.timeout)))


# ---------------------------------------------------------------- request settings (user agent, login)
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_FORBIDDEN_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "accept-encoding", "upgrade"}


def parse_headers(value):
    """'Name: value' lines (or a dict) -> dict. Raises ValueError with a message the user can act on."""
    if value in (None, "", {}):
        return {}
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, str):
        items = []
        for line in value.splitlines():
            line = line.strip()
            if not line:
                continue
            name, sep, val = line.partition(":")
            if not sep:
                raise ValueError(f'The header "{line[:40]}" needs the form Name: value')
            items.append((name, val))
    else:
        raise ValueError("Headers must be text, one 'Name: value' per line")
    if len(items) > 20:
        raise ValueError("Use at most 20 extra headers")
    out = {}
    for name, val in items:
        name, val = str(name).strip(), str(val).strip()
        if not _HEADER_NAME.match(name):
            raise ValueError(f'"{name[:40]}" is not a valid header name')
        if name.lower() in _FORBIDDEN_HEADERS:
            raise ValueError(f"The {name} header is set by Cloner and cannot be changed")
        if re.search(r"[\r\n\x00]", val) or len(val) > 4096:
            raise ValueError(f"The value of the {name} header is not valid")
        out[name] = val
    return out


def clean_cookie(value):
    value = str(value or "").strip()
    if re.search(r"[\r\n\x00]", value) or len(value) > 8192:
        raise ValueError("The cookie value is not valid")
    return value


def clean_label(value, limit=40):
    """A display name typed by a person (who made this clone): one short line, no control characters."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return value[:limit].strip()


def clean_user_agent(value):
    value = str(value or "").strip()
    if re.search(r"[\r\n\x00]", value) or len(value) > 300:
        raise ValueError("The user agent is not valid")
    return value


class HttpSettings:
    """User agent, extra headers and a cookie for the requests of one clone. Credentials are only ever sent to
    the site being cloned (and dropped if a redirect leaves it), never to the CDNs and third parties it uses.
    They live in memory for the length of the job and are never written to disk or to the log."""

    def __init__(self, ua=None, headers=None, cookie="", site_key=""):
        self.ua = ua or UA
        self.headers = dict(headers or {})
        self.cookie = cookie or ""
        self.site_key = site_key

    @property
    def has_auth(self):
        return bool(self.headers or self.cookie)

    def apply(self, url, headers):
        """Add our headers to `headers`. Returns the names that carry credentials."""
        headers["User-Agent"] = self.ua
        added = []
        if self.has_auth and self.site_key and host_key(url) == self.site_key:
            headers.update(self.headers)
            added.extend(self.headers)
            if self.cookie:
                headers["Cookie"] = self.cookie
                added.append("Cookie")
        return tuple(added)


# ---------------------------------------------------------------- HTTP with kept-alive connections
_POOL = threading.local()
_PROXIES = None


def _use_proxy(url):
    """Proxies need urllib's machinery, so those requests keep using it."""
    global _PROXIES
    if _PROXIES is None:
        _PROXIES = urllib.request.getproxies()
    if not _PROXIES:
        return False
    s = urlsplit(url)
    return bool(_PROXIES.get(s.scheme)) and not urllib.request.proxy_bypass(s.hostname or "")


def _connection(scheme, netloc, timeout):
    """A connection for this thread and host. Opening it gets a short timeout of its own, so an address that
    silently drops connections costs a few seconds, not the whole read timeout times the retries."""
    pool = _POOL.__dict__.setdefault("conns", {})
    conn = pool.get((scheme, netloc))
    if conn is None:
        connect_timeout = min(timeout, CONNECT_TIMEOUT)
        if scheme == "https":
            conn = http.client.HTTPSConnection(netloc, timeout=connect_timeout, context=CTX)
        else:
            conn = http.client.HTTPConnection(netloc, timeout=connect_timeout)
        pool[(scheme, netloc)] = conn
    if conn.sock is None:
        conn.timeout = min(timeout, CONNECT_TIMEOUT)
        conn.connect()   # raises if the host does not answer; the caller drops this connection
    conn.timeout = timeout
    try:
        conn.sock.settimeout(timeout)
    except OSError:      # the socket died while idle: close it and open a new one
        conn.close()
        conn.timeout = min(timeout, CONNECT_TIMEOUT)
        conn.connect()
        conn.sock.settimeout(timeout)
    return conn


def close_connections():
    """Close this thread's kept-alive connections (call when a thread is done with the network)."""
    for key in list(_POOL.__dict__.get("conns", {})):
        _drop_connection(*key)


def _drop_connection(scheme, netloc):
    conn = _POOL.__dict__.get("conns", {}).pop((scheme, netloc), None)
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """urllib redirect handler that drops credential headers when a redirect leaves the original host."""
    sensitive = ()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            for name in list(new.headers):
                if name.lower() in {s.lower() for s in self.sensitive}:
                    del new.headers[name]
        return new


def _urlopen_get(url, headers, timeout, sensitive=(), max_bytes=None):
    handler = _SafeRedirects()
    handler.sensitive = sensitive
    opener = urllib.request.build_opener(handler, urllib.request.HTTPSHandler(context=CTX))
    with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        body = r.read(max_bytes + 1) if max_bytes else r.read()
        if max_bytes and len(body) > max_bytes:
            raise TooLarge(f"larger than {max_bytes >> 20} MB")
        return body, r.headers.get("Content-Type", ""), r.geturl()


def _read_limited(resp, max_bytes, deadline_s, scheme, netloc):
    """Read a response in chunks so one huge or trickling response cannot eat all memory or hang a worker."""
    declared = resp.getheader("Content-Length")
    if max_bytes and declared and declared.isdigit() and int(declared) > max_bytes:
        _drop_connection(scheme, netloc)
        raise TooLarge(f"larger than {max_bytes >> 20} MB")
    chunks, total, deadline = [], 0, time.monotonic() + deadline_s
    while True:
        chunk = resp.read(65536)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if max_bytes and total > max_bytes:
            _drop_connection(scheme, netloc)
            raise TooLarge(f"larger than {max_bytes >> 20} MB")
        if time.monotonic() > deadline:
            _drop_connection(scheme, netloc)
            raise TimeoutError("the response took too long to arrive")
        chunks.append(chunk)


def _gunzip(body, max_bytes):
    """Decompress with a ceiling, so a tiny gzip bomb cannot expand to gigabytes."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(body, max_bytes) if max_bytes else d.decompress(body)
    if max_bytes and d.unconsumed_tail:
        raise TooLarge(f"larger than {max_bytes >> 20} MB once unpacked")
    return out


def http_get(url, headers, timeout, sensitive=(), max_bytes=None):
    """GET over a kept-alive connection (one per thread and host), following redirects. Raises
    urllib.error.HTTPError for status >= 400, so callers see the same errors as with urllib."""
    if _use_proxy(url):
        return _urlopen_get(url, headers, timeout, sensitive, max_bytes)
    headers = dict(headers)
    headers.setdefault("Accept-Encoding", "gzip, identity")
    for _hop in range(8):
        s = urlsplit(url)
        if s.scheme not in ("http", "https"):
            raise ValueError("Only http and https addresses are supported")
        netloc = s.netloc.rpartition("@")[2]
        target = (s.path or "/") + ("?" + s.query if s.query else "")
        for attempt in (0, 1):
            try:
                conn = _connection(s.scheme, netloc, timeout)
                conn.request("GET", target, headers=headers)
                resp = conn.getresponse()
                body = _read_limited(resp, max_bytes, max(60.0, timeout * 4), s.scheme, netloc)
                break
            except (http.client.InvalidURL, ValueError):
                _drop_connection(s.scheme, netloc)
                raise
            except (OSError, http.client.HTTPException) as e:
                _drop_connection(s.scheme, netloc)
                # a kept-alive connection the server already closed fails on first use: try once on a fresh one
                if attempt == 1 or _is_timeout(e):
                    raise
        if resp.will_close:
            _drop_connection(s.scheme, netloc)
        location = resp.getheader("Location")
        if resp.status in (301, 302, 303, 307, 308) and location:
            new_url = encode_url(urljoin(url, location))
            if urlsplit(new_url).netloc != s.netloc:   # leaving the host: credentials stay behind
                headers = {k: v for k, v in headers.items() if k.lower() not in {x.lower() for x in sensitive}}
            url = new_url
            continue
        if (resp.getheader("Content-Encoding") or "").lower() in ("gzip", "x-gzip"):
            body = _gunzip(body, max_bytes)
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.msg, io.BytesIO(body))
        return body, resp.getheader("Content-Type", ""), url
    raise urllib.error.URLError("too many redirects")


def _retry_after(err):
    """Seconds a 429/503 asks us to wait (capped at 30), or None."""
    if err.code not in (429, 503):
        return None
    value = (err.headers.get("Retry-After") if err.headers else None) or ""
    return min(30.0, float(value)) if value.strip().isdigit() else None


def fetch(url, referer=None, retries=3, timeout=25, retry_timeouts=True, settings=None, max_bytes=None):
    """GET with retries. 4xx errors (except 429) fail immediately, others retry with backoff.
    With retry_timeouts=False a timeout fails at once too: the server is not answering, so waiting again is waste."""
    url = encode_url(url)
    _private_network_guard(url)
    headers = {"Accept": "*/*"}
    if referer:
        headers["Referer"] = encode_url(referer)
    sensitive = settings.apply(url, headers) if settings else ()
    if not settings:
        headers["User-Agent"] = UA
    last = None
    for attempt in range(retries):
        try:
            result = http_get(url, headers, timeout, sensitive, max_bytes)
            if isinstance(last, urllib.error.HTTPError):
                last.close()   # an earlier attempt failed but this one worked
            return result
        except urllib.error.HTTPError as e:
            if last is not None and last is not e and isinstance(last, urllib.error.HTTPError):
                last.close()   # the error we are about to replace
            last = e
            if 400 <= e.code < 500 and e.code != 429:
                raise
            wait = _retry_after(e)
        except (http.client.InvalidURL, ValueError):  # includes UnicodeError and TooLarge: retrying cannot fix them
            raise
        except Exception as e:
            last = e
            wait = None
            if not retry_timeouts and _is_timeout(e):
                raise
        if attempt + 1 < retries:
            # honour Retry-After from a rate-limited server; otherwise back off, with jitter so workers spread out
            time.sleep(wait if wait is not None else 1.5 * (attempt + 1) * (0.8 + 0.4 * random.random()))
    raise last


# ---------------------------------------------------------------- polite crawling
ROBOTS_AGENT = "SimpleCloner"


class Pacer:
    """Spaces page requests out, across all workers: at most one request start per `interval` seconds."""

    def __init__(self, interval):
        self.interval = max(0.0, interval)
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self, cancel_event, extra=0.0):
        step = max(self.interval, extra)
        if step <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + step
        while True:
            left = start - time.monotonic()
            if left <= 0 or cancel_event.is_set():
                return
            time.sleep(min(left, 0.1))


class Robots:
    """robots.txt per host, fetched once. Missing or unreadable robots.txt means no rules."""

    def __init__(self, settings, log):
        self.settings, self.log = settings, log
        self._rules, self._lock = {}, threading.Lock()

    def _load(self, url):
        s = urlsplit(url)
        origin = f"{s.scheme}://{s.netloc}"
        with self._lock:
            rp = self._rules.get(origin)
        if rp is not None:
            return rp
        rp = urllib.robotparser.RobotFileParser()
        try:
            data, ctype, _ = fetch(origin + "/robots.txt", retries=1, timeout=10, retry_timeouts=False, settings=self.settings)
            rp.parse(decode_body(data, ctype).splitlines())
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                self.log(f"note: robots.txt could not be read from {s.netloc} (HTTP {e.code}); carrying on without it")
            rp.parse([])
        except Exception as e:
            self.log(f"note: robots.txt could not be read from {s.netloc} ({e}); carrying on without it")
            rp.parse([])
        rp.modified()   # without this the parser treats the file as "never read" and refuses everything
        with self._lock:
            return self._rules.setdefault(origin, rp)

    def allowed(self, url):
        return self._load(url).can_fetch(ROBOTS_AGENT, url)

    def sitemaps(self, url):
        """Sitemap addresses the site's robots.txt announces."""
        try:
            return list(self._load(url).site_maps() or [])
        except Exception:
            return []

    def crawl_delay(self, url):
        try:
            return float(self._load(url).crawl_delay(ROBOTS_AGENT) or 0)
        except (TypeError, ValueError):
            return 0.0


# ---------------------------------------------------------------- HTML scanning with source offsets
ATTR_RE = re.compile(r"""([^\s"'<>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")


class TagScanner(HTMLParser):
    """Records every start tag with the exact source span of each attribute value, plus script/style spans."""

    def __init__(self, src):
        super().__init__(convert_charrefs=False)
        self.src = src
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", src)]
        self.tags = []          # {"tag","start","end","attrs":{name:value},"spans":[(name,value,vs,ve)]}
        self.script_spans = []  # (start, end) of whole <script>...</script>
        self.style_spans = []   # (start, end) of <style> contents
        self._script = None
        self._script_keep = False
        self._style = None

    def _off(self):
        line, col = self.getpos()
        return self.line_starts[line - 1] + col

    def handle_starttag(self, tag, attrs):
        text = self.get_starttag_text() or ""
        start = self._off()
        m = re.match(r"<[^\s/>]+", text)
        spans, values = [], {}
        for am in ATTR_RE.finditer(text, m.end() if m else 1):
            name, raw = am.group(1).lower(), am.group(2)
            if raw is None:
                spans.append((name, None, None, None))
                values.setdefault(name, "")
                continue
            quoted = raw[:1] in "\"'"
            val = htmlmod.unescape(raw[1:-1] if quoted else raw)
            spans.append((name, val, start + am.start(2), start + am.end(2)))
            values.setdefault(name, val)
        end = start + len(text)
        self.tags.append({"tag": tag, "start": start, "end": end, "attrs": values, "spans": spans})
        if tag == "script":
            self._script = start
            # data written by Cloner itself (carousel states) is not a page script and must survive
            self._script_keep = (dict(attrs).get("id") or "").startswith("cm-")
        elif tag == "style":
            self._style = end

    def handle_endtag(self, tag):
        off = self._off()
        if tag == "script" and self._script is not None:
            if not self._script_keep:
                self.script_spans.append((self._script, (self.src.find(">", off) + 1) or len(self.src)))
            self._script = None
        elif tag == "style" and self._style is not None:
            if off >= self._style:
                self.style_spans.append((self._style, off))
            self._style = None

    def finish(self):
        self.close()
        if self._script is not None and not self._script_keep:
            self.script_spans.append((self._script, len(self.src)))
        if self._style is not None:
            self.style_spans.append((self._style, len(self.src)))
        return self


def scan_html(html):
    sc = TagScanner(html)
    sc.feed(html)
    return sc.finish()


def apply_edits(src, edits):
    """edits: (start, end, replacement). Overlapping edits are skipped."""
    out, pos = [], 0
    for start, end, new in sorted(edits, key=lambda e: (e[0], e[1])):
        if start < pos:
            continue
        out.append(src[pos:start])
        out.append(new)
        pos = end
    out.append(src[pos:])
    return "".join(out)


def strip_scripts(html):
    """Remove <script> elements and script preloads, using real tag positions instead of a regex."""
    sc = scan_html(html)
    spans = list(sc.script_spans)
    for t in sc.tags:
        if t["tag"] != "link":
            continue
        rel = (t["attrs"].get("rel") or "").lower().split()
        if "modulepreload" in rel or ("preload" in rel and (t["attrs"].get("as") or "").lower() == "script"):
            spans.append((t["start"], t["end"]))
    return apply_edits(html, [(s, e, "") for s, e in spans])


DISMISS_RUNTIME = r"""<script id="cm-dismiss-run">
(() => {
  const hideDismissed = (trigger) => {
    const className = typeof trigger.className === 'string'
      ? trigger.className
      : (trigger.className && trigger.className.baseVal) || '';
    const own = (trigger.getAttribute('aria-label') || '') + ' ' +
      (trigger.textContent || '') + ' ' + className + ' ' +
      (trigger.getAttribute('title') || '');
    if (!/(close|dismiss|hide|remove|toast)/i.test(own) &&
        !trigger.matches('.toast_body_close,.Toastify__close-button,[role="button"][aria-label]')) return false;
    let toast = trigger.closest('[class*="Toastify__toast"], [class*="toast_body"], [role="alert"]');
    if (toast) {
      let toastBox = toast.closest('[class*="Toastify__toast"]') ||
        (toast.matches('[role="alert"],[class*="toast"]') ? toast : toast.parentElement || toast);
      toastBox.hidden = true;
      toastBox.style.setProperty('display', 'none', 'important');
      return true;
    }
    let box = trigger;
    for (let i = 0; i < 6 && box && box !== document.body; i++, box = box.parentElement) {
      const label = ((box.getAttribute('role') || '') + ' ' + (box.className || '') + ' ' + (box.id || '')).toLowerCase();
      const cs = getComputedStyle(box);
      const rect = box.getBoundingClientRect();
      const banner = /(^|[\s_-])(alert|banner|notice|toast|modal|dialog|cookie|consent|beta)([\s_-]|$)/i.test(label);
      const fixedTop = cs.position === 'fixed' && rect.top < 120 && rect.height < 260;
      if (banner || fixedTop) {
        box.hidden = true;
        box.style.setProperty('display', 'none', 'important');
        return true;
      }
    }
    return false;
  };
  const bind = () => {
    const controls = document.querySelectorAll(
      '[aria-label*="close" i],[aria-label*="dismiss" i],[title*="close" i],[title*="dismiss" i],' +
      '[data-dismiss],[data-close],[class*="close" i],[class*="dismiss" i],' +
      '.toast_body_close,.Toastify__close-button'
    );
    controls.forEach((trigger) => {
      if (trigger.getAttribute('data-cm-dismiss-bound') === '1') return;
      trigger.setAttribute('data-cm-dismiss-bound', '1');
      trigger.addEventListener('click', (event) => {
        if (!hideDismissed(trigger)) return;
        event.preventDefault();
        event.stopPropagation();
      });
    });
  };
  const start = () => {
    bind();
    if (!window.MutationObserver) return;
    const observer = new MutationObserver(() => bind());
    observer.observe(document.documentElement, { childList: true, subtree: true });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
</script>"""


INTERACTION_RUNTIME = r"""<script id="cm-interaction-run">
(() => {
  const expanded = (trigger, open) => {
    trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  const bind = () => {
    document.querySelectorAll('[aria-controls], [aria-haspopup="menu"], [aria-haspopup="true"], [data-toggle], [data-bs-toggle]').forEach((trigger) => {
      if (trigger.getAttribute('data-cm-interaction-bound') === '1') return;
      trigger.setAttribute('data-cm-interaction-bound', '1');
      trigger.addEventListener('click', (event) => {
        const controls = trigger.getAttribute('aria-controls');
        let panel = controls ? document.getElementById(controls) : null;
        if (!panel) {
          panel = trigger.nextElementSibling;
          if (panel && !/(menu|dropdown|collapse|popover|accordion|panel)/i.test(
            ((panel.className && (typeof panel.className === 'string' ? panel.className : panel.className.baseVal)) || '') +
            ' ' + (panel.getAttribute('role') || '')
          )) panel = null;
        }
        if (!panel) return;
        const open = panel.hidden || getComputedStyle(panel).display === 'none';
        panel.hidden = !open;
        panel.style.removeProperty('display');
        if (!open) panel.style.setProperty('display', 'none', 'important');
        expanded(trigger, open);
        event.stopPropagation();
      });
    });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
  if (window.MutationObserver) {
    new MutationObserver(bind).observe(document.documentElement, { childList: true, subtree: true });
  }
})();
</script>"""


def parse_srcset(value):
    """Split a srcset into (url, descriptor) pairs; URLs may contain commas."""
    out, i, n = [], 0, len(value)
    while i < n:
        while i < n and (value[i].isspace() or value[i] == ","):
            i += 1
        j = i
        while j < n and not value[j].isspace():
            j += 1
        url, i = value[i:j], j
        if not url:
            break
        desc = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            k = value.find(",", i)
            k = n if k == -1 else k
            desc, i = value[i:k].strip(), k
        out.append((url, desc))
    return out


# ---------------------------------------------------------------- bounded log
class LogBuf:
    """Append-only log with bounded memory. Indices stay stable: old lines drop but `next` keeps counting."""

    def __init__(self, limit=20000):
        self.lines, self.dropped, self.limit = [], 0, limit
        self._lock = threading.Lock()

    def append(self, line):
        with self._lock:
            self.lines.append(line)
            if len(self.lines) > self.limit:
                cut = self.limit // 2
                del self.lines[:cut]
                self.dropped += cut

    def since(self, n):
        with self._lock:
            return self.lines[max(0, n - self.dropped):], self.dropped + len(self.lines)


# ---------------------------------------------------------------- cloner
class Cancelled(Exception):
    """Raised inside a job when the user pressed Stop."""


def normalize_render(value):
    """'always' (default: every page goes through the browser, the most faithful), 'auto' or 'never'.
    Booleans from older callers mean always/never."""
    if value is True:
        return "always"
    if value is False:
        return "never"
    value = "always" if value in (None, "") else str(value).lower()
    if value not in RENDER_MODES:
        raise ValueError("JavaScript rendering must be auto, always or never")
    return value


_DATA_SCRIPT_TYPES = ("application/ld+json", "application/json", "importmap", "speculationrules", "text/template", "text/x-template")


def needs_rendering(html):
    """True when a server-sent page runs scripts of its own, so what a browser shows may differ from the HTML.
    Only a page with no script at all is safe to save as it was sent. (A page can look complete in the HTML
    and still have empty containers that a script fills in later, so how much text it has says nothing.)"""
    for m in re.finditer(r"<script\b([^>]*)>", html, re.I):
        attrs = m.group(1)
        t = re.search(r"""type\s*=\s*["']?([^\s"'>]+)""", attrs, re.I)
        if t and t.group(1).lower() in _DATA_SCRIPT_TYPES:
            continue
        return True
    return False


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path, obj):
    """Write atomically, so a reader never sees half a file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class Blocked(Exception):
    """robots.txt asks crawlers to stay away from this page."""


def _clamp(value, default, lo, hi):
    try:
        n = default if value in (None, "") else int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


class Cloner:
    def __init__(self, start_url, max_pages=20, render="always", keep_scripts=True, root=None, owner=None, *,
                 page_workers=None, asset_workers=None, delay_ms=None, respect_robots=True,
                 user_agent=None, headers=None, cookie=None, refresh=False, animations=True, carousels=None,
                 full_site=False, by=None):
        self.by = clean_label(by)                 # who started this clone (shown in the shared library)
        self.full_site = bool(full_site)          # every page of the site: follow all links and read its sitemap
        self.discovered = 1                       # pages known so far (full_site progress is shown against this)
        if self.full_site:
            max_pages = FULL_SITE_MAX
        self.render = normalize_render(render)
        self.animations = bool(animations) and not keep_scripts   # with the page's own scripts kept, its own animations run
        self.carousels = (self.animations if carousels is None else bool(carousels)) and not keep_scripts
        self._carousel_cache = {}                 # slider signature -> autoplay interval, so each kind is timed once
        self.settle_ms = _int_env("CLONER_SETTLE_MS", 15000)
        self.carousel_probe_s = _int_env("CLONER_CAROUSEL_PROBE_S", 20)
        self.owner = owner
        self.keep_scripts = keep_scripts
        self.refresh = refresh
        self.respect_robots = bool(respect_robots)
        self.page_workers = _clamp(page_workers, _env_number("CLONER_PAGE_WORKERS", int) or 3, 1, 6)
        self.asset_workers = _clamp(asset_workers, _env_number("CLONER_ASSET_WORKERS", int) or 8, 1, 32)
        env_delay = os.environ.get("CLONER_DELAY_MS", "")
        self.delay_ms = _clamp(delay_ms, int(env_delay) if env_delay.isdigit() else 200, 0, 10000)
        self.start = normalize_url(start_url)
        self.key = host_key(self.start)
        self.https_site = self.start.lower().startswith("https://")   # then its http:// links are tried as https:// first
        self.host = urlparse(self.start).netloc
        self.site_name = re.sub(r"[^\w.-]", "_", self.host)
        self.site_dir = os.path.join(root or OUT_DIR, self.site_name)
        self.asset_dir = os.path.join(self.site_dir, "assets")
        os.makedirs(self.asset_dir, exist_ok=True)
        self.max_pages = max_pages
        self.pages = {self.start: "index.html"}   # normalized url -> local filename (start page is always index.html)
        self.saved = {}                           # normalized url -> filename, only pages actually written
        self.page_urls = {}                       # filename -> url it was cloned from
        self.assets = {}                          # url -> local "assets/.." path (or the online URL on failure)
        self.written_assets = set()               # asset file names written by this run
        self.bytes_saved = 0
        env_limit = os.environ.get("CLONER_JOB_TIMEOUT_MIN")
        self.timeout_s = (float(env_limit) if env_limit and env_limit.replace(".", "", 1).isdigit() else 120.0) * 60   # 0 = no limit
        self.timed_out = False
        self._size_limit_logged = False
        self.missing = 0                          # files the original site itself does not have (404, or a web page instead)
        self._retried = set()                     # pages already given a second chance
        self.log = LogBuf()
        self.cache = {}                           # url -> (bytes, content-type) captured by the headless browser
        self._cache_bytes = 0
        self.failed = 0
        self.page_failed = 0
        self.done_pages = 0
        self.current = ""
        self.finished = False
        self.error = None
        self.created = time.time()
        self.cloned_at = utc_now()
        self.status = "running"
        self.cancel_event = threading.Event()
        self.use_browser = None                   # auto mode: decided on the first page
        self._browser_failed = False
        self._browser_logged = False
        self.report, self.report_counts = {}, {}
        self._lock = threading.RLock()            # guards the shared dicts and counters above
        self._inflight = {}                       # asset url -> Event, so two workers never fetch the same file
        self._tls = threading.local()             # per thread: browser page, download chain, dry-run recorder
        self._pool = None
        self.http = HttpSettings(ua=clean_user_agent(user_agent) or None, headers=parse_headers(headers),
                                 cookie=clean_cookie(cookie), site_key=self.key)
        self.pacer = Pacer(self.delay_ms / 1000)
        self.robots = Robots(self.http, self.log.append)

    def is_active(self):
        return not self.finished

    @property
    def page(self):
        """This thread's headless-browser page (Playwright objects must stay on the thread that made them)."""
        return getattr(self._tls, "page", None)

    @page.setter
    def page(self, value):
        self._tls.page = value

    # ---------- naming ----------
    def page_name(self, url):
        url = normalize_url(url)
        if url in self.pages:
            return self.pages[url]
        p = urlparse(url)
        path = p.path.strip("/")
        name = "index" if not path else re.sub(r"[^\w-]", "_", re.sub(r"\.html?$", "", path))
        if len(name) > 100:   # keep file names far below the 255 character limit
            name = name[:90] + "_" + hashlib.md5(name.encode()).hexdigest()[:8]
        if name.lower() in WINDOWS_RESERVED:   # CON, AUX, NUL... cannot be file names on Windows
            name = "_" + name
        if p.query:
            name += "_" + hashlib.md5(p.query.encode()).hexdigest()[:6]
        name += ".html"
        used = {v.lower() for v in self.pages.values()}   # About.html and about.html are one file on Windows and macOS
        base, i = name, 1
        while name.lower() in used:
            name = base.replace(".html", f"_{i}.html")
            i += 1
        self.pages[url] = name
        return name

    def asset_name(self, url):
        p = urlparse(url)
        base = os.path.basename(p.path) or "file"
        inner = parse_qs(p.query).get("url")  # e.g. /_next/image?url=/media/photo.jpg&w=640
        if inner:
            base = os.path.basename(urlparse(unquote(inner[0])).path) or base
        base = re.sub(r"[^\w.-]", "_", unquote(base))[-60:]
        return f"{hashlib.md5(url.encode()).hexdigest()[:8]}_{base}"

    def is_internal(self, url):
        p = urlparse(url)
        return p.scheme.lower() in ("http", "https") and host_key(url) == self.key

    # ---------- assets ----------
    def _cache_put(self, key, value):
        """Keep what the browser downloaded, but never more than CACHE_LIMIT bytes (oldest go first)."""
        with self._lock:
            old = self.cache.pop(key, None)
            if old:
                self._cache_bytes -= len(old[0])
            self.cache[key] = value
            self._cache_bytes += len(value[0])
            while self._cache_bytes > CACHE_LIMIT and self.cache:
                evicted = self.cache.pop(next(iter(self.cache)))   # the oldest entry
                self._cache_bytes -= len(evicted[0])

    # ---------- assets ----------
    def _get_bytes(self, url, referer):
        """Try: browser network cache -> plain HTTP (quick, few retries) -> the browser's own request context
        (only on the thread that owns a browser page)."""
        url = encode_url(url)
        hit = self.cache.get(cache_key(url))
        if hit:
            return hit
        try:
            data, ctype, _ = fetch(url, referer, retries=ASSET_RETRIES, timeout=ASSET_TIMEOUT, retry_timeouts=False,
                                   settings=self.http, max_bytes=MAX_ASSET_BYTES)
            return data, ctype
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                raise   # the file is gone; the browser would be told the same
            err = e
        except Exception as e:
            err = e
        page = self.page
        if page is not None:
            try:
                r = page.request.get(url, headers={"Referer": encode_url(referer or self.start)},
                                     timeout=ASSET_TIMEOUT * 1000)
                if r.ok:
                    return r.body(), r.headers.get("content-type", "")
            except Exception:
                pass
        raise err

    def download_asset(self, url, depth=0, alts=(), referer=None):
        """Save an asset and return its local path (or its online URL if it could not be fetched).
        Safe to call from several threads: a file is fetched once, the others wait for that result."""
        recorder = getattr(self._tls, "collect", None)
        if recorder is not None:   # dry run: only note what would be downloaded
            u = encode_url(urldefrag(url)[0])
            if HTTP_URL.match(u):
                recorder.append((u, tuple(alts), referer))
            return None
        self._check_cancel()
        url = encode_url(urldefrag(url)[0])
        with self._lock:
            if url in self.assets:
                return self.assets[url]
            if not HTTP_URL.match(url):
                return None
            event = self._inflight.get(url)
            owner = event is None
            if owner:
                self._inflight[url] = event = threading.Event()
        chain = self._tls.__dict__.setdefault("chain", [])
        if not owner:
            if url in chain:   # a stylesheet that (indirectly) imports itself: it will be saved under this name
                return "assets/" + self.asset_name(url)
            event.wait(60)
            return self.assets.get(url) or url
        chain.append(url)
        try:
            return self._download_owned(url, depth, alts, referer)
        finally:
            chain.pop()
            with self._lock:
                self._inflight.pop(url, None)
            event.set()

    def _download_owned(self, url, depth, alts, referer):
        name = self.asset_name(url)
        data = ctype = used = None
        err = status_err = None
        # try the main URL, then alternative resolutions (e.g. ignoring <base href>); each one as https and http
        bases = [url] + [encode_url(urldefrag(a)[0]) for a in alts if a and encode_url(urldefrag(a)[0]) != url]
        for base_url in bases:
            answered = False
            for cand in scheme_candidates(base_url, self.https_site):
                self._check_cancel()
                if answered:
                    break   # the server replied (even with "not found"): the other scheme would say the same
                if self.bytes_saved >= MAX_SITE_BYTES:
                    err = RuntimeError(f"the {MAX_SITE_BYTES >> 20} MB limit for one clone was reached")
                    if not self._size_limit_logged:
                        self._size_limit_logged = True
                        self.log.append(f"note: this clone reached its {MAX_SITE_BYTES >> 20} MB size limit; the remaining files stay online")
                    break
                try:
                    got, got_type = self._get_bytes(cand, referer)
                    if BINARY_EXT.search(urlparse(cand).path) and (got_type or "").lower().startswith(("text/html", "application/xhtml")):
                        raise SoftNotFound("the server sent a web page instead of the file")
                    data, ctype, used = got, got_type, cand
                    break
                except Cancelled:
                    raise
                except SoftNotFound as e:
                    status_err, answered = status_err or e, True
                except urllib.error.HTTPError as e:
                    err, status_err, answered = err or e, status_err or e, True
                except Exception as e:
                    err = err or e
            if data is not None:
                break
        if data is None:
            # keep the original online URL so the page still works instead of pointing at a missing file
            shown = status_err if status_err is not None else err
            gone = isinstance(status_err, SoftNotFound) or (isinstance(status_err, urllib.error.HTTPError) and status_err.code in (404, 410))
            with self._lock:
                self.assets[url] = url
                if gone:
                    self.missing += 1
                else:
                    self.failed += 1
            if gone:   # the original site does not have this file either: not a problem with the clone
                self.log.append(f"asset missing: {url} ({shown})")
                self._note("missing_assets", {"url": url, "error": str(shown)})
            else:
                self.log.append(f"asset failed: {url} ({shown})")
                self._note("failed_assets", {"url": url, "error": str(shown)})
            return url
        if (name.lower().endswith(".css") or "text/css" in (ctype or "")) and depth < 3:
            css = decode_body(data, ctype)
            data = self.rewrite_css(css, used, depth + 1, in_assets=True).encode("utf-8")
        try:
            with open(os.path.join(self.asset_dir, name), "wb") as f:
                f.write(data)
        except OSError as e:
            if e.errno == errno.ENOSPC:
                raise DiskFull("The disk is full. Free some space and clone again.")
            with self._lock:   # one unwritable file (bad name, permissions) must not sink the page: keep it online
                self.assets[url] = url
                self.failed += 1
            self.log.append(f"asset failed: {url} (could not be saved: {e.strerror or e})")
            self._note("failed_assets", {"url": url, "error": f"could not be saved: {e.strerror or e}"})
            return url
        with self._lock:
            self.assets[url] = "assets/" + name
            self.written_assets.add(name)
            self.bytes_saved += len(data)
        self.log.append(f"asset saved: assets/{name}  ({len(data)//1024} KB)")
        return "assets/" + name

    def prefetch_assets(self, html, page_url):
        """Download every asset of a page in parallel before the page is rewritten. A dry run of process_html
        finds the URLs; the real run then finds them all already saved."""
        if self._pool is None:
            return
        found = []
        self._tls.collect = found
        try:
            self.process_html(html, page_url)
        finally:
            self._tls.collect = None
        unique = {}
        for u, alts, ref in found:
            unique.setdefault(u, (alts, ref))
        futures = [self._pool.submit(self.download_asset, u, 0, alts, ref) for u, (alts, ref) in unique.items()]
        for f in futures:
            f.result()   # a Cancelled raised in a worker stops the page here; other errors are handled per asset

    def rewrite_css(self, css, base, depth, in_assets, alt_base=None):
        def repl(m, wrap):
            raw = m.group(1).strip()
            if not raw or raw.startswith(("data:", "#")):
                return m.group(0)
            alts = [urljoin(alt_base, raw)] if alt_base else []
            local = self.download_asset(urljoin(base, raw), depth, alts=alts, referer=base)
            if not local:
                return m.group(0)
            if in_assets and local.startswith("assets/"):
                local = local.split("/", 1)[1]  # same folder
            return wrap(local)
        css = CSS_IMPORT.sub(lambda m: repl(m, lambda l: f'@import "{l}"'), css)
        return CSS_URL.sub(lambda m: repl(m, lambda l: f'url("{l}")'), css)

    # ---------- pages ----------
    def _check_cancel(self):
        if self.cancel_event.is_set():
            raise Cancelled()

    def cancel(self):
        if not self.cancel_event.is_set():
            self.cancel_event.set()
            self.log.append("note: stopping, finishing the current download first")

    @property
    def cancelled(self):
        return self.cancel_event.is_set()

    def _check_deadline(self):
        """Stop a clone that has run past its time limit (CLONER_JOB_TIMEOUT_MIN, default 120 minutes)."""
        if self.timeout_s and not self.cancel_event.is_set() and time.time() - self.created > self.timeout_s:
            self.timed_out = True
            self.log.append(f"note: stopped because the {int(self.timeout_s // 60)} minute time limit was reached")
            self.cancel_event.set()

    def _note(self, kind, item):
        """Remember a problem for report.json (the list is capped, the count is not)."""
        with self._lock:
            self.report_counts[kind] = self.report_counts.get(kind, 0) + 1
            bucket = self.report.setdefault(kind, [])
            if len(bucket) < REPORT_CAP:
                bucket.append(item)

    def _ensure_browser(self):
        """Start this thread's headless browser the first time it is needed. Returns False if it cannot start."""
        if self.page is not None:
            return True
        if self._browser_failed:
            return False
        try:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            self._tls.pw = pw
            exe = os.environ.get("CLONER_CHROME_PATH") or None   # use an installed Chrome instead of downloading one
            browser = launch_browser(pw, exe)
            self._tls.browser = browser
            ctx = browser.new_context(user_agent=self.http.ua, viewport={"width": 1366, "height": 900})
            if self.http.cookie:
                ctx.add_cookies(cookie_objects(self.http.cookie, self.start))
            page = ctx.new_page()
            self._tls.responses = responses = []
            page.on("response", responses.append)
            page.route("**/*", self._route)
            self.page = page
            with self._lock:
                first = not self._browser_logged
                self._browser_logged = True
            if first:
                self.log.append("headless browser started (JavaScript rendering on)")
            return True
        except Exception as e:
            self._close_browser()
            with self._lock:
                already = self._browser_failed
                self._browser_failed = True
            if not already:
                self.log.append(f"note: headless browser unavailable ({e})")
            return False

    def _close_browser(self):
        """Close this thread's browser. Must run on the thread that started it."""
        for attr, closer in (("browser", "close"), ("pw", "stop")):
            obj = self._tls.__dict__.pop(attr, None)
            if obj is not None:
                try:
                    getattr(obj, closer)()
                except Exception:
                    pass
        self._tls.__dict__.pop("page", None)

    def _route(self, route):
        """Skip analytics, ads, chat widgets and video, and add login headers for the site's own requests only."""
        try:
            req = route.request
            try:
                _private_network_guard(req.url)
            except ValueError as e:
                self.log.append(f"network blocked: {req.url} ({e})")
                return route.abort()
            if req.resource_type == "media" or BLOCKED_HOSTS.search(urlparse(req.url).hostname or ""):
                return route.abort()
            if self.http.headers and host_key(req.url) == self.http.site_key:
                return route.continue_(headers={**req.headers, **{k.lower(): v for k, v in self.http.headers.items()}})
            return route.continue_()
        except Exception:
            pass

    def _plain_page(self, url):
        data, ctype, final = fetch(url, settings=self.http, max_bytes=MAX_PAGE_BYTES)
        if "html" not in (ctype or "").lower():
            return None
        return decode_body(data, ctype), final

    def _note_animations(self, n):
        with self._lock:
            self.report_counts["scroll_animations"] = self.report_counts.get("scroll_animations", 0) + n
        self.log.append(f"note: rebuilt {n} scroll animation{'s' if n != 1 else ''} on this page")

    @staticmethod
    def _browser_died(e):
        text = str(e)
        return any(s in text for s in ("Target closed", "has been closed", "Page crashed", "Browser closed",
                                       "Connection closed", "Target crashed"))

    def _browser_page(self, url):
        """Render a page. If the browser died (a crash, an out-of-memory kill) start a new one and try once more."""
        try:
            return self._browser_page_once(url)
        except Exception as e:
            if isinstance(e, Cancelled) or not self._browser_died(e):
                raise
            self.log.append("note: the headless browser stopped unexpectedly, starting a new one")
            self._close_browser()
            if not self._ensure_browser():
                raise
            return self._browser_page_once(url)

    def _idle(self, ms):
        """Wait for the network to go quiet. Pages that poll forever never do, which is fine: the wait just ends."""
        try:
            self.page.wait_for_load_state("networkidle", timeout=ms)
        except Exception as e:
            if type(e).__name__ != "TimeoutError" and "Timeout" not in str(e):
                raise

    def _settle(self, max_ms, why, min_ms=2500):
        info = fidelity.settle(self.page, max_ms, min_ms=min_ms)
        if info and info.get("limit"):
            self.log.append(f"note: {why} never stopped changing; saved after {info['waited'] / 1000:.0f}s")
        return info

    def _browser_page_once(self, url):
        responses = self._tls.responses
        responses.clear()
        try:
            self.page.goto(url, wait_until="load", timeout=45000)
        except Exception as e:
            if type(e).__name__ != "TimeoutError" and "Timeout" not in str(e):
                raise
            self.log.append(f"note: {url} took over 45s to load; saving what has loaded")
        self._idle(10000)
        # exactness over speed: wait until the page is really built (fonts, images, scripts that fill in text)
        self._settle(self.settle_ms, url)
        if self.carousels:
            n = carousel.capture(self.page, self.log.append, self._check_cancel, self._carousel_cache, self.carousel_probe_s)
            if n:
                with self._lock:
                    self.report_counts["carousels"] = self.report_counts.get("carousels", 0) + n
        if self.animations:
            # scroll through the page, which also loads lazy images, and tag the scroll-reveal elements on the way
            found = self.page.evaluate(reveal.SCAN_JS, 400)
            if found and found.get("marked"):
                self._note_animations(found["marked"])
        else:
            self.page.evaluate(SCROLL_JS)   # still scroll, so lazy-loaded images load
        self._idle(8000)
        self._settle(min(self.settle_ms, 8000), url, min_ms=1200)   # scrolling may have revealed more content
        if self.carousels:
            carousel.restore(self.page)                # the page's own autoplay may have moved a slider meanwhile
        try:
            discovered = self.page.evaluate("""() => {
              const out = new Set();
              const origin = location.origin;
              for (const a of document.querySelectorAll('a[href]')) {
                try {
                  const u = new URL(a.href, location.href);
                  if (u.origin === origin) out.add(u.href);
                } catch (e) {}
              }
              for (const frame of document.querySelectorAll('iframe[src]')) {
                try {
                  const u = new URL(frame.src, location.href);
                  if (u.origin === origin) out.add(u.href);
                } catch (e) {}
              }
              const walk = (root) => {
                for (const a of root.querySelectorAll ? root.querySelectorAll('a[href]') : []) {
                  try {
                    const u = new URL(a.href, location.href);
                    if (u.origin === origin) out.add(u.href);
                  } catch (e) {}
                }
                for (const el of root.querySelectorAll ? root.querySelectorAll('*') : []) {
                  if (el.shadowRoot) walk(el.shadowRoot);
                }
              };
              walk(document);
              if (location.hash && location.hash.length > 1) {
                try { out.add(new URL(location.hash.slice(1), location.href).href); } catch (e) {}
              }
              return [...out].slice(0, 500);
            }""")
            if discovered:
                with self._lock:
                    self.report_counts["spa_routes"] = len(discovered)
        except Exception:
            discovered = []
        # keep every file the real browser downloaded (exact URLs, with cookies) for reuse
        for r in list(responses):
            try:
                if r.ok and r.request.resource_type != "document":
                    self._cache_put(cache_key(r.url), (r.body(), r.headers.get("content-type", "")))
            except Exception:
                pass
        responses.clear()
        html, final = self.page.content(), self.page.url
        if discovered:
            route_links = "".join(
                f'<a href="{htmlmod.escape(u, quote=True)}" hidden data-cm-spa-route></a>'
                for u in discovered
            )
            if "</body>" in html:
                html = html.replace("</body>", route_links + "</body>", 1)
            else:
                html += route_links
        if normalize_url(url) == self.start:
            self._save_thumb()   # after content() was read, so it can never change what is saved
        return html, final

    def _save_thumb(self):
        """A small picture of the top of the start page for the library. Best effort: never fails a clone."""
        try:
            self.page.evaluate("window.scrollTo(0, 0)")
            self.page.wait_for_timeout(400)
            data = self.page.screenshot(type="jpeg", quality=62, full_page=False)
            if data and len(data) < 400_000:
                tmp = os.path.join(self.site_dir, "thumb.jpg.tmp")
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, os.path.join(self.site_dir, "thumb.jpg"))
        except Exception:
            pass

    @staticmethod
    def _connection_failed(e):
        """True when nothing answered (as opposed to the server replying with an error)."""
        if isinstance(e, urllib.error.HTTPError):
            return False
        if _is_timeout(e) or isinstance(e, (ConnectionError, ssl.SSLError, socket.gaierror, urllib.error.URLError)):
            return True
        return any(s in str(e) for s in ("ERR_CONNECTION", "ERR_TIMED_OUT", "ERR_SSL", "ERR_NAME_NOT_RESOLVED", "ERR_ADDRESS_UNREACHABLE"))

    @classmethod
    def _transient(cls, e):
        """Worth one more try later: the server did not answer, or said it is busy or broken."""
        if isinstance(e, urllib.error.HTTPError):
            return e.code >= 500 or e.code == 429
        return cls._connection_failed(e)

    def get_page(self, url):
        """Fetch a page. An http:// address that does not answer is tried as https:// (and the other way round)."""
        candidates = scheme_candidates(url, self.https_site)
        for i, cand in enumerate(candidates):
            try:
                return self._get_page_once(cand)
            except Cancelled:
                raise
            except Exception as e:
                if i + 1 < len(candidates) and self._connection_failed(e):
                    self.log.append(f"note: {cand} did not answer, trying {candidates[i + 1]}")
                    continue
                raise

    def _get_page_once(self, url):
        """Return (html, final_url) or None. In 'auto' mode the first page decides whether the whole site
        needs the headless browser; server-rendered sites never start it."""
        self._check_cancel()
        if self.render == "never":
            return self._plain_page(url)
        if self.render == "always":
            return self._browser_page(url) if self._ensure_browser() else self._plain_page(url)
        if self.use_browser is None:
            got = self._plain_page(url)
            if got is None:
                return None
            if not needs_rendering(got[0]):
                if self.animations and reveal.SCROLL_HINTS.search(got[0]):
                    if self._ensure_browser():
                        self.use_browser = True
                        self.log.append("note: this site animates on scroll, rendering with the headless browser to copy the animations")
                        return self._browser_page(url)
                    self.use_browser = False
                    self.log.append("note: this site animates on scroll, but there is no browser, so the animations are not copied")
                    return got
                self.use_browser = False
                self.log.append("note: this page runs no scripts, so its HTML is saved as the server sent it")
                return got
            if self._ensure_browser():
                self.use_browser = True
                self.log.append("note: this page runs scripts, so it is rendered with the headless browser")
                return self._browser_page(url)
            self.use_browser = False
            self.log.append("note: this site runs scripts that change the page, but there is no browser, so the copy may be incomplete")
            return got
        if self.use_browser and self._ensure_browser():
            return self._browser_page(url)
        return self._plain_page(url)

    # ---------- bookkeeping files ----------
    def _options(self):
        return {"render": self.render, "max_pages": self.max_pages, "keep_scripts": self.keep_scripts,
                "respect_robots": self.respect_robots, "delay_ms": self.delay_ms, "page_workers": self.page_workers,
                "animations": self.animations, "carousels": self.carousels, "full_site": self.full_site,
                "user_agent": self.http.ua if self.http.ua != UA else None}

    def _write_meta(self, status):
        self.status = status
        with self._lock:
            page_urls = dict(list(self.page_urls.items())[:2000])
        write_json(os.path.join(self.site_dir, "meta.json"), {
            "url": self.start, "max_pages": self.max_pages, "render": self.render, "keep_scripts": self.keep_scripts,
            "options": self._options(), "by": self.by,
            "auth_used": self.http.has_auth,   # only the fact: cookies and headers are never written down
            "cloned_at": self.cloned_at, "finished_at": None if status == "running" else utc_now(), "status": status,
            "pages": self.done_pages, "assets": len(self.assets) - self.failed - self.missing, "errors": self.failed + self.page_failed,
            "page_urls": page_urls,
        })

    def _write_manifest(self, status):
        page_files = []
        for name, url in sorted(self.page_urls.items()):
            page_files.append({"file": name, "source": url})
        manifest = {
            "schema": 1,
            "source": self.start,
            "status": status,
            "cloned_at": self.cloned_at,
            "options": self._options(),
            "counts": {
                "pages": self.done_pages,
                "assets": len(self.written_assets),
                "failed_assets": self.failed,
                "failed_pages": self.page_failed,
            },
            "pages": page_files,
            "assets": sorted("assets/" + name for name in self.written_assets),
            "scripts": {
                "preserved": bool(self.keep_scripts),
                "animations": bool(self.animations),
                "carousels": bool(self.carousels),
            },
            "cms": {
                "project_present": os.path.isdir(os.path.join(self.site_dir, "payload")),
                "spa_routes_discovered": int(self.report_counts.get("spa_routes", 0)),
            },
        }
        write_json(os.path.join(self.site_dir, "manifest.json"), manifest)

    def _write_report(self):
        write_json(os.path.join(self.site_dir, "report.json"), {
            "url": self.start, "status": self.status,
            "counts": {"pages": self.done_pages, "assets": len(self.assets) - self.failed - self.missing,
                       "failed_assets": self.failed, "failed_pages": self.page_failed,
                       **{k: v for k, v in self.report_counts.items() if k not in ("failed_assets", "failed_pages")}},
            "truncated_after": REPORT_CAP,
            "failed_assets": self.report.get("failed_assets", []),
            "missing_assets": self.report.get("missing_assets", []),
            "failed_pages": self.report.get("failed_pages", []),
            "skipped_pages": self.report.get("skipped_pages", []),
            "links_left_online": self.report.get("links_left_online", []),
        })

    def run(self):
        self._write_meta("running")
        self._pool = ThreadPoolExecutor(max_workers=self.asset_workers, thread_name_prefix="cloner-asset") \
            if self.asset_workers > 1 else None
        try:
            result = self._crawl()
            self._write_meta("cancelled" if self.cancelled else "done")
            self._write_manifest("cancelled" if self.cancelled else "done")
            return result
        except Exception:
            self._write_meta("failed")
            self._write_manifest("failed")
            raise
        finally:
            if self._pool is not None:
                self._pool.shutdown(wait=True, cancel_futures=True)
                self._pool = None
            self._close_browser()
            close_connections()
            self.cache.clear()
            self._cache_bytes = 0
            try:
                self._write_report()
            except OSError:
                pass

    def _crawl_page(self, url, first):
        """Fetch, download the assets of, rewrite and save one page. Runs on a page worker thread.
        Returns {"fname", "links", "nfinal"}, or None when the page was skipped."""
        self._check_cancel()
        if self.respect_robots and not self.robots.allowed(url):
            raise Blocked()
        self.pacer.wait(self.cancel_event, self.robots.crawl_delay(url) if self.respect_robots else 0)
        self._check_cancel()
        got = self.get_page(url)
        if not got:
            self.log.append(f"note: skipped {url} (not an HTML page)")
            self._note("skipped_pages", {"url": url, "reason": "not an HTML page"})
            return None
        html, final = got
        nfinal = normalize_url(final)
        with self._lock:
            if first and host_key(final) != self.key:
                self.key = self.http.site_key = host_key(final)  # the site lives on another host than the one typed
                self.log.append(f"note: redirected to {nfinal}; treating that host as the site")
            if nfinal != url and nfinal in self.saved:
                self.saved[url] = self.saved[nfinal]  # redirect to a page we already have
                return None
            fname = self.page_name(url)
            self.saved[url] = self.saved[nfinal] = fname
        try:
            self.prefetch_assets(html, final)
            html, links = self.process_html(html, final)
            try:
                with open(os.path.join(self.site_dir, fname), "w", encoding="utf-8") as f:
                    f.write(html)
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise DiskFull("The disk is full. Free some space and clone again.")
                raise
            with self._lock:
                self.bytes_saved += len(html)
        except BaseException:
            with self._lock:   # never written, so nothing may link to it
                self.saved.pop(url, None)
                self.saved.pop(nfinal, None)
            raise
        with self._lock:
            self.page_urls[fname] = url
        return {"fname": fname, "links": links, "nfinal": nfinal}

    def _sitemap_urls(self):
        """Page addresses listed in the site's sitemap(s): /sitemap.xml and whatever robots.txt announces.
        Follows sitemap indexes. Never raises: a site without a sitemap simply gives an empty list."""
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(self.start))
        todo = deque([origin + "/sitemap.xml"])
        for u in self.robots.sitemaps(self.start):
            todo.append(u)
        done, found, files = set(), [], 0
        while todo and files < SITEMAP_MAX_FILES and len(found) < SITEMAP_MAX_URLS and not self.cancelled:
            sm = todo.popleft()
            if sm in done:
                continue
            done.add(sm)
            try:
                data, ctype, _ = fetch(sm, retries=1, timeout=20, retry_timeouts=False, settings=self.http,
                                       max_bytes=50 * 1024 * 1024)
                if data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                text = decode_body(data, ctype)
            except Exception:
                continue
            files += 1
            locs = [htmlmod.unescape(m.strip()) for m in re.findall(r"<loc>\s*(.*?)\s*</loc>", text, re.S | re.I)]
            if re.search(r"<sitemapindex", text, re.I):
                todo.extend(locs)
                continue
            for loc in locs:
                if HTTP_URL.match(loc) and host_key(loc) == self.key and not BINARY_EXT.search(urlsplit(loc).path):
                    found.append(normalize_url(loc))
                    if len(found) >= SITEMAP_MAX_URLS:
                        break
        if files:
            self.log.append(f"sitemap: {len(found)} page address(es) found in {files} file(s)")
        else:
            self.log.append("note: no sitemap found; following the site's links instead")
        return found

    def _crawl(self):
        checkpoint = os.path.join(self.site_dir, "crawl_state.json")
        restored = None
        if self.refresh:
            try:
                old = read_json(checkpoint)
                if isinstance(old, dict) and old.get("url") == self.start:
                    restored = old
            except Exception:
                restored = None
        if restored:
            queue = deque(normalize_url(u) for u in restored.get("queue", []) if HTTP_URL.match(u))
            seen = {normalize_url(u) for u in restored.get("seen", []) if HTTP_URL.match(u)}
            done = int(restored.get("done", 0))
            if not queue:
                queue = deque([self.start])
                seen = {self.start}
            self.done_pages = done
            self.log.append(f"resume: continuing crawl from checkpoint ({done} pages saved)")
        else:
            queue = deque([self.start])
            seen = {self.start}
            done = 0
            if os.path.isfile(checkpoint):
                try:
                    os.remove(checkpoint)
                except OSError:
                    pass
        if self.full_site:
            for u in self._sitemap_urls():
                if u not in seen and len(seen) < MAX_SEEN:
                    seen.add(u)
                    queue.append(u)
            self.discovered = len(seen)
        done = 0
        n = self.page_workers
        threads, tasks, results, pending = [], None, None, deque()
        if n > 1:
            tasks, results = _queue.Queue(), _queue.Queue()

            def worker():
                try:
                    while True:
                        item = tasks.get()
                        if item is None:
                            return
                        try:
                            results.put((item[0], self._crawl_page(*item), None))
                        except BaseException as e:   # reported to the coordinator, which decides what it means
                            results.put((item[0], None, e))
                finally:
                    self._close_browser()   # each worker owns its own browser
                    close_connections()

            threads = [threading.Thread(target=worker, daemon=True, name=f"cloner-page-{i}") for i in range(n)]
            for t in threads:
                t.start()
        inflight, started_first, retry_later = 0, False, []
        try:
            while True:
                self._check_deadline()
                if not self.cancelled:
                    # the first page runs alone: it decides the render mode and gives us the first links
                    limit = 1 if done == 0 else n
                    while queue and inflight < limit and done + inflight < self.max_pages:
                        url = queue.popleft()
                        self.current = url
                        self.log.append(f"fetching page: {url}")
                        inflight += 1
                        if tasks is not None:
                            tasks.put((url, not started_first))
                        else:
                            try:
                                pending.append((url, self._crawl_page(url, not started_first), None))
                            except BaseException as e:
                                pending.append((url, None, e))
                        started_first = True
                if inflight == 0:
                    if retry_later and not self.cancelled and done < self.max_pages:
                        queue.extend(retry_later)   # pages that did not answer get one more try, now that the server has had a rest
                        retry_later.clear()
                        continue
                    break
                if results is not None:
                    try:
                        url, res, exc = results.get(timeout=1)   # wake up every second to check the time limit
                    except _queue.Empty:
                        continue
                else:
                    url, res, exc = pending.popleft()
                inflight -= 1
                if exc is None:
                    if res is None:
                        continue
                    done += 1
                    self.done_pages = done
                    self.log.append(f"page saved: {res['fname']}  <- {url}")
                    seen.add(res["nfinal"])
                    for link in res["links"]:
                        if link not in seen and len(seen) < MAX_SEEN:
                            seen.add(link)
                            queue.append(link)
                    self.discovered = len(seen)
                    try:
                        write_json(checkpoint, {
                            "url": self.start,
                            "done": done,
                            "queue": list(queue),
                            "seen": list(seen),
                        })
                    except OSError:
                        pass
                elif isinstance(exc, Cancelled):
                    pass
                elif isinstance(exc, DiskFull):
                    raise exc   # nothing more can be saved: end the clone with a clear message
                elif isinstance(exc, Blocked):
                    self.log.append(f"note: skipped {url} (robots.txt asks crawlers not to copy it)")
                    self._note("skipped_pages", {"url": url, "reason": "blocked by robots.txt"})
                    if url == self.start and done == 0:
                        raise RuntimeError("robots.txt asks crawlers not to copy this page. "
                                           "Turn off 'Respect robots.txt' in Options if you are allowed to copy it.")
                elif isinstance(exc, Exception):
                    if url not in self._retried and self._transient(exc) and not self.cancelled:
                        self._retried.add(url)
                        retry_later.append(url)
                        self.log.append(f"note: {url} did not answer ({exc}); trying once more at the end")
                        continue
                    hint = ""
                    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
                        hint = ". The server refuses access; if the site needs a login, add a cookie in Options"
                    self.page_failed += 1
                    self.log.append(f"page failed: {url} ({exc}{hint})")
                    self._note("failed_pages", {"url": url, "error": f"{exc}{hint}"})
                else:
                    raise exc
        finally:
            for _ in threads:
                tasks.put(None)
            for t in threads:
                t.join(30)
        self._finalize_links()   # also after a cancel, so no half-resolved link markers stay in the saved pages
        if self.cancelled and not self.timed_out:
            self.log.append(f"note: stopped by you after {done} page{'s' if done != 1 else ''}")
        elif self.refresh and done:
            self._prune_stale()
        if not self.cancelled:
            try:
                os.remove(checkpoint)
            except OSError:
                pass
        return {"folder": self.site_dir, "pages": done, "assets": len(self.assets) - self.failed - self.missing,
                "failed": self.failed + self.page_failed}

    def _prune_stale(self):
        """After a refresh, remove pages and files the new copy no longer has (the old ones are kept until now,
        so a failed or stopped refresh never loses the previous copy)."""
        keep_pages = set(self.saved.values())
        for f in os.listdir(self.site_dir):
            if f.endswith(".html") and f not in keep_pages:
                try:
                    os.remove(os.path.join(self.site_dir, f))
                except OSError:
                    pass
        for f in os.listdir(self.asset_dir):
            if f not in self.written_assets:
                try:
                    os.remove(os.path.join(self.asset_dir, f))
                except OSError:
                    pass
        shutil.rmtree(os.path.join(self.site_dir, "_compare"), ignore_errors=True)   # screenshots of the old copy

    def _finalize_links(self):
        """Second pass: links to pages we saved become local files; everything else keeps its online URL."""
        def repl(m):
            url = unquote(m.group(1))
            nofrag, frag = urldefrag(url)
            name = self.saved.get(normalize_url(nofrag))
            if not name:
                self._note("links_left_online", {"url": url})
                return htmlmod.escape(url, quote=True)
            return htmlmod.escape(name + ("#" + frag if frag else ""), quote=True)
        for fname in sorted(set(self.saved.values())):
            path = os.path.join(self.site_dir, fname)
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as f:
                text = f.read()
            new = PAGE_RE.sub(repl, text)
            if new != text:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(new)

    @staticmethod
    def _looks_like_trap(url):
        """Endless URL patterns (a/b/a/b/a/b..., very deep or very long): leave those links pointing online."""
        path = urlparse(url).path
        return (len(url) > 2000 or path.count("/") > 15 or re.search(r"(/[^/]+)\1{3,}", path) is not None
                or re.search(r"(/[^/]+/[^/]+)\1{2,}", path) is not None)

    def _link_value(self, val, base, alt, page_url, links):
        v = val.strip()
        if not v or v.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            return None
        absu = urljoin(base, v)
        if not HTTP_URL.match(absu):
            return None
        nofrag = urldefrag(absu)[0]
        if re.search(DOC_EXT, urlparse(nofrag).path, re.I):
            if self.is_internal(nofrag):  # linked files (PDF, docs, images...) go to assets
                return self.download_asset(nofrag, alts=[alt and urljoin(alt, v)], referer=page_url)
            return absu
        if self.is_internal(nofrag):
            if self._looks_like_trap(nofrag):
                return absu
            if self.https_site and nofrag[:7].lower() == "http://":   # same site, so use the scheme it is served over
                absu, nofrag = scheme_candidates(absu, True)[0], scheme_candidates(nofrag, True)[0]
            links.append(normalize_url(nofrag))
            return PAGE_MARK + quote(absu, safe="") + "!"
        return None

    def _asset_value(self, tag, name, val, rel, base, alt, page_url):
        if tag == "link" and not any(r in rel for r in ("stylesheet", "icon", "preload")):
            return None
        if "srcset" in name:
            parts = []
            for u, desc in parse_srcset(val):
                loc = None if u.startswith("data:") else self.download_asset(
                    urljoin(base, u), alts=[alt and urljoin(alt, u)], referer=page_url)
                parts.append(f"{loc or u} {desc}".strip())
            return ", ".join(parts)
        if val.strip().startswith("data:"):
            return None
        return self.download_asset(urljoin(base, val.strip()), alts=[alt and urljoin(alt, val.strip())], referer=page_url)

    def process_html(self, html, page_url):
        if not self.keep_scripts:
            html = strip_scripts(html)
        dismiss_hint = re.search(
            r'(?:aria-[a-z-]*=["\'][^"\']*(?:close|dismiss)[^"\']*["\']'
            r'|title=["\'][^"\']*(?:close|dismiss)[^"\']*["\']'
            r'|\b(?:data-dismiss|data-close)\b'
            r'|(?:class|id)\s*=\s*["\']?[^"\'\s>]*(?:close|dismiss|alert|banner|notice|toast|modal|dialog)[^"\'\s>]*'
            r'|(?:toast|notification|beta interface|all changes you make))',
            html, re.I)
        sc = scan_html(html)
        # relative URLs resolve against <base href> if the page has one (the first one wins, like browsers)
        base = page_url
        for t in sc.tags:
            if t["tag"] == "base" and t["attrs"].get("href"):
                base = urljoin(page_url, t["attrs"]["href"].strip())
                break
        alt = page_url if base != page_url else None
        edits, links = [], []
        for t in sc.tags:
            tag = t["tag"]
            if tag == "base":
                edits.append((t["start"], t["end"], ""))
                continue
            if tag == "meta" and (t["attrs"].get("http-equiv") or "").strip().lower() == "content-security-policy":
                edits.append((t["start"], t["end"], ""))
                continue
            rel = (t["attrs"].get("rel") or "").lower()
            rewritten_asset = False
            integrity_span = None
            for name, val, vs, ve in t["spans"]:
                if val is None:
                    continue
                if name == "integrity":
                    integrity_span = (vs, ve)
                    continue
                if name == "style":
                    new = self.rewrite_css(val, base, 1, in_assets=False, alt_base=alt)
                elif (tag, name) in PAGE_ATTRS:
                    new = self._link_value(val, base, alt, page_url, links)
                elif (tag, name) in ASSET_ATTRS:
                    new = self._asset_value(tag, name, val, rel, base, alt, page_url)
                else:
                    continue
                if new is not None and new != val:
                    edits.append((vs, ve, '"' + htmlmod.escape(new, quote=True) + '"'))
                    rewritten_asset = True
            if rewritten_asset and integrity_span is not None:
                integrity_start, integrity_end = integrity_span
                edits.append((integrity_start, integrity_end, '""'))
        for cs, ce in sc.style_spans:
            css = html[cs:ce]
            new = self.rewrite_css(css, base, 1, False, alt_base=alt)
            if new != css:
                edits.append((cs, ce, new))
        out = apply_edits(html, edits)
        if dismiss_hint and getattr(self._tls, "collect", None) is None:
            out = out.replace("</body>", DISMISS_RUNTIME + "</body>", 1)
            if "</body>" not in out:
                out += DISMISS_RUNTIME
        interaction_hint = re.search(
            r'(?:aria-(?:controls|expanded|haspopup)|data-(?:toggle|bs-toggle)|class=["\'][^"\']*(?:dropdown|menu|accordion|collapse))',
            html, re.I)
        if interaction_hint and getattr(self._tls, "collect", None) is None:
            out = out.replace("</body>", INTERACTION_RUNTIME + "</body>", 1)
            if "</body>" not in out:
                out += INTERACTION_RUNTIME
        if self.animations and getattr(self._tls, "collect", None) is None:
            out = reveal.inject(out)   # a no-op unless the browser tagged scroll-reveal elements
        if self.carousels and getattr(self._tls, "collect", None) is None:
            out = carousel.inject(out)   # a no-op unless sliders were captured
        return out, links


# ---------------------------------------------------------------- jobs
JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_HISTORY = deque(maxlen=100)
DEV_SERVERS = {}  # (workspace folder, site) -> (Popen, port)


class CapacityError(RuntimeError):
    """The server is busy: too many jobs of this kind are already running."""


def register_job(job, conflict=None, capacity=None):
    """Store a job and evict the oldest inactive ones. `conflict(j)` -> True blocks a duplicate (returns None);
    `capacity(running_jobs)` -> a message raises CapacityError when the server is at its limit."""
    with JOBS_LOCK:
        if conflict and any(conflict(j) for j in JOBS.values() if j.is_active()):
            return None
        if capacity:
            message = capacity([j for j in JOBS.values() if not j.finished])
            if message:
                raise CapacityError(message)
        job_id = uuid.uuid4().hex[:8]
        JOBS[job_id] = job
        for k in [k for k, j in JOBS.items() if k != job_id and not j.is_active()]:
            if len(JOBS) <= MAX_JOBS:
                break
            del JOBS[k]
        return job_id


def clone_capacity(folder):
    def check(running):
        clones = [j for j in running if isinstance(j, Cloner)]
        if MAX_CLONES and len(clones) >= MAX_CLONES:
            return f"The server is already copying {len(clones)} sites, which is its limit. Try again in a minute."
        if MAX_PER_USER and not SHARED and sum(1 for j in clones if j.owner == folder) >= MAX_PER_USER:
            return f"You already have {MAX_PER_USER} clones running. Wait for one to finish, or stop it."
    return check


def build_capacity(running):
    builds = [j for j in running if isinstance(j, PayloadJob)]
    if MAX_BUILDS and len(builds) >= MAX_BUILDS:
        return f"The server is already building {len(builds)} CMS projects, which is its limit. Try again in a minute."


def live_dev_servers(exclude=None):
    return sum(1 for k, (p, _port) in DEV_SERVERS.items() if k != exclude and p.poll() is None)


def log_url(url):
    """A URL that is safe to write to a log: no user name or password."""
    try:
        s = urlsplit(url)
        return urlunsplit((s.scheme, s.netloc.rpartition("@")[2], s.path, s.query, ""))
    except ValueError:
        return "(unreadable address)"


def mark_interrupted():
    """A clone that was running when the server stopped is left half done. Say so, so the UI can offer Refresh."""
    paths = []
    try:
        top = os.listdir(OUT_DIR)
    except OSError:
        return 0
    for a in top:
        pa = os.path.join(OUT_DIR, a)
        if not os.path.isdir(pa) or os.path.islink(pa):
            continue
        paths.append(os.path.join(pa, "meta.json"))      # a clone from before workspaces existed
        try:
            subs = os.listdir(pa)
        except OSError:
            continue
        paths += [os.path.join(pa, b, "meta.json") for b in subs if os.path.isdir(os.path.join(pa, b))]
    n = 0
    for p in paths:
        meta = read_json(p)
        if meta.get("status") == "running":
            meta["status"], meta["finished_at"] = "interrupted", utc_now()
            try:
                write_json(p, meta)
                n += 1
            except OSError:
                pass
    return n


def _record_job_history(job, job_id=None):
    kind = "cms" if isinstance(job, PayloadJob) else "clone"
    item = {
        "id": job_id,
        "kind": kind,
        "owner": getattr(job, "owner", ""),
        "site": getattr(job, "site_name", ""),
        "status": "cancelled" if getattr(job, "cancelled", False) else ("failed" if getattr(job, "error", None) else "done"),
        "started_at": utc_now(),
        "finished_at": utc_now(),
        "elapsed_seconds": int(time.time() - getattr(job, "created", time.time())),
        "pages": getattr(job, "done_pages", 0) if kind == "clone" else None,
        "error": getattr(job, "error", None),
    }
    JOB_HISTORY.append(item)


def run_job(c):
    try:
        c.run()
    except Exception as e:
        c.error = str(e)
        log.error("clone failed site=%s: %s", c.site_name, e)
    c.cache.clear()
    c.finished = True
    log.info("clone finished site=%s status=%s pages=%d files=%d errors=%d seconds=%d", c.site_name, c.status,
             c.done_pages, len(c.assets) - c.failed - c.missing, c.failed + c.page_failed, time.time() - c.created)
    _record_job_history(c)


def port_in_use(port):
    try:
        with socket.create_connection(("localhost", port), timeout=0.5):
            return True
    except OSError:
        return False


def kill_tree(p):
    if p.poll() is not None:
        return False
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            pgid = os.getpgid(p.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return False
    return True


def stop_dev(key):
    p = DEV_SERVERS.pop(key, (None, None))[0]
    return bool(p) and kill_tree(p)


def stop_all_dev():
    for key in list(DEV_SERVERS):
        stop_dev(key)


atexit.register(stop_all_dev)


class PayloadJob:
    """Generate a Payload project from a clone, optionally npm install + seed + start the dev server."""

    def __init__(self, site, db, db_url, install, seed, start, port, root=None, owner=None):
        self.site, self.db, self.db_url = site, db, db_url
        self.site_name, self.owner, self.root = site, owner, root
        self.key = (owner, site)
        self.install, self.seed, self.start, self.port = install, seed, start, port
        self.log, self.finished, self.error, self.current = LogBuf(), False, None, ""
        self.url = None
        self.proj = None
        self.dev = None
        self.proc = None                       # the npm command that is running right now
        self.created = time.time()
        self.cancel_event = threading.Event()

    def is_active(self):
        return not self.finished or (self.dev is not None and self.dev.poll() is None)

    @property
    def cancelled(self):
        return self.cancel_event.is_set()

    def cancel(self):
        """Stop the build: kill the running npm command and abandon the remaining steps."""
        if self.cancel_event.is_set():
            return
        self.cancel_event.set()
        self.say("Cancelling…")
        if self.proc is not None:
            kill_tree(self.proc)

    def _check_cancel(self):
        if self.cancel_event.is_set():
            raise Cancelled()

    def _cmd(self, cmd):
        self._check_cancel()
        payload_gen.run_cmd(cmd, self.proj, self.say, on_start=lambda p: setattr(self, "proc", p))
        self._check_cancel()

    def say(self, line):
        self.log.append(line)

    def step(self, name):
        self.current = name
        self.say(f"==> {name}")

    def run(self):
        self._check_cancel()
        self.step("Generating the project")
        self.proj = payload_gen.generate_project(self.site, self.db, self.db_url, self.say, root=self.root)
        adapter_dir = os.path.join(self.proj, "node_modules", *payload_gen.DB[self.db][0].split("/"))
        if not self.install and (self.seed or self.start) and not os.path.isdir(adapter_dir):
            self.say(f"{payload_gen.DB[self.db][0]} is not installed, running npm install")
            self.install = True
        if self.install:
            self.step("Installing packages (the first run can take 2 to 5 minutes)")
            stop_dev(self.key)  # a running dev server locks files in node_modules
            self._cmd("npm install --no-audit --no-fund")
        if os.path.isdir(os.path.join(self.proj, "node_modules")):
            self.step("Generating the admin import map")
            self._cmd("npm run generate:importmap")
        if self.seed:
            if not os.path.isdir(os.path.join(self.proj, "node_modules")):
                raise RuntimeError("Seeding needs packages. Turn on 'Install packages' first.")
            self.step("Loading content into the database")
            self._cmd("npm run seed")
        if self.start:
            self.start_dev()
        self.current = ""
        self.say("DONE")

    def start_dev(self):
        self.step(f"Starting the dev server (port {self.port})")
        stop_dev(self.key)
        if port_in_use(self.port):
            raise RuntimeError(f"Port {self.port} is already in use. Choose another port.")
        extra = {"start_new_session": True} if os.name != "nt" else {}
        p = subprocess.Popen(f"npm run dev -- -p {int(self.port)}", cwd=self.proj, shell=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace", **extra)
        self.dev = p
        DEV_SERVERS[self.key] = (p, self.port)

        def pump():
            for line in p.stdout:
                line = payload_gen.ANSI.sub("", line).rstrip()
                if line.strip():
                    self.say("[dev] " + line)
            self.say(f"[dev] process exited with code {p.wait()}")
        threading.Thread(target=pump, daemon=True).start()

        deadline = time.time() + 180
        while time.time() < deadline:
            if self.cancelled:
                stop_dev(self.key)
                raise Cancelled()
            if p.poll() is not None:
                raise RuntimeError(f"The dev server exited with code {p.returncode}. See the log for details.")
            if port_in_use(self.port):
                break
            time.sleep(0.5)
        else:
            stop_dev(self.key)
            raise RuntimeError("The dev server did not start listening within 3 minutes.")
        self.url = f"http://localhost:{self.port}"
        self.say(f"Site: {self.url}   Admin: {self.url}/admin  (the first request compiles, so it can be slow)")


def run_payload_job(j):
    try:
        j.run()
    except Cancelled:
        j.say("Cancelled")
    except Exception as e:
        if j.cancelled:   # the killed command exits with an error; that is the cancel, not a failure
            j.say("Cancelled")
        else:
            j.error = str(e)
            j.say(f"ERROR: {e}")
            log.error("cms build failed site=%s: %s", j.site_name, e)
    j.finished = True
    log.info("cms build finished site=%s ok=%s", j.site_name, j.error is None and not j.cancelled)
    _record_job_history(j)


def list_jobs(folder):
    """Active jobs of one workspace, oldest first, so a reloaded page can reattach to them."""
    with JOBS_LOCK:
        items = [(jid, j) for jid, j in JOBS.items() if j.owner == folder and j.is_active()]
    items.sort(key=lambda it: it[1].created)
    return [{"id": jid, "kind": "payload" if isinstance(j, PayloadJob) else "clone", "site": j.site_name,
             "finished": j.finished, "elapsed": int(time.time() - j.created)} for jid, j in items]


def cancel_job(folder, job_id):
    """True if the job exists in this workspace (cancelled now or already finished). None if it does not."""
    with JOBS_LOCK:
        j = JOBS.get(job_id)
    if j is None or j.owner != folder:
        return None
    if j.finished:
        return False
    j.cancel()
    return True


# ---------------------------------------------------------------- workspaces
# Every browser gets a secret cookie. Its sites live in OUT_DIR/<folder>/<site>, where folder is a hash of
# the secret, so one visitor cannot list, preview, download or delete another visitor's sites.
WS_COOKIE = "cloner_ws"
WS_ID = re.compile(r"^[0-9a-f]{32}$")
SITE_NAME = re.compile(r"^\w[\w.-]*$")
_ADOPT_LOCK = threading.Lock()


def ws_folder(ws_id):
    return hashlib.sha256(ws_id.encode()).hexdigest()[:32]


def adopt_legacy_sites(folder):
    """Sites cloned before workspaces existed sit directly in OUT_DIR. The first workspace to appear takes
    them over, which keeps a single local user's existing clones visible."""
    with _ADOPT_LOCK:
        try:
            entries = os.listdir(OUT_DIR)
        except OSError:
            return
        if any(WS_ID.match(e) and e != folder and os.path.isdir(os.path.join(OUT_DIR, e)) for e in entries):
            return
        root = os.path.join(OUT_DIR, folder)
        for e in entries:
            p = os.path.join(OUT_DIR, e)
            if not WS_ID.match(e) and os.path.isdir(p) and not os.path.islink(p) \
                    and os.path.isfile(os.path.join(p, "index.html")):
                try:
                    os.replace(p, os.path.join(root, e))
                except OSError:
                    pass


def workspace_root(folder):
    root = os.path.join(OUT_DIR, folder)
    if not os.path.isdir(root):
        os.makedirs(root, exist_ok=True)
        adopt_legacy_sites(folder)
    return root


def inside(root, path):
    try:
        return os.path.normcase(os.path.commonpath([root, path])) == os.path.normcase(root)
    except ValueError:  # different drives
        return False


def site_path(root, site):
    """Directory of a cloned site inside a workspace, or None. Only plain child folders qualify."""
    if not isinstance(site, str) or not SITE_NAME.match(site):
        return None
    p = os.path.join(root, site)
    real_root, real_p = os.path.realpath(root), os.path.realpath(p)
    if real_p == real_root or not inside(real_root, real_p) or os.path.islink(p) or not os.path.isdir(p):
        return None
    return p


def list_sites(root, owner=None):
    out = []
    with JOBS_LOCK:   # sites somebody is cloning or building right now (useful when the library is shared)
        busy = {j.site_name: "build" if isinstance(j, PayloadJob) else "clone"
                for j in JOBS.values() if j.owner == owner and not j.finished}
    if os.path.isdir(root):
        for s in sorted(os.listdir(root)):
            d = site_path(root, s)
            if d and os.path.isfile(os.path.join(d, "index.html")):
                proj = os.path.join(d, "payload")
                dev = DEV_SERVERS.get((owner, s))
                meta = read_json(os.path.join(d, "meta.json"))
                out.append({
                    "site": s,
                    "busy": busy.get(s),
                    "url": meta.get("url"),
                    "cloned_at": meta.get("cloned_at"),
                    "options": meta.get("options"),
                    "auth_used": bool(meta.get("auth_used")),
                    "status": meta.get("status"),
                    "by": meta.get("by") or "",
                    "errors": meta.get("errors") or 0,
                    "thumb": int(os.path.getmtime(os.path.join(d, "thumb.jpg"))) if os.path.isfile(os.path.join(d, "thumb.jpg")) else 0,
                    "has_report": os.path.isfile(os.path.join(d, "report.json")),
                    "pages": len([f for f in os.listdir(d) if f.endswith(".html")]),
                    "payload": os.path.isdir(proj),
                    "installed": os.path.isdir(os.path.join(proj, "node_modules")),
                    "running": f"http://localhost:{dev[1]}" if dev and dev[0].poll() is None else None,
                    "view": f"/view/{owner}/{s}/" if owner else None,
                })
    return out


def _force_remove(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)  # read-only files (common in node_modules on Windows)
        func(path)
    except OSError:
        pass


def remove_tree(path):
    for attempt in range(3):
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_force_remove)
        else:
            shutil.rmtree(path, onerror=_force_remove)
        if not os.path.exists(path):
            return
        time.sleep(0.5 * (attempt + 1))   # a just-stopped dev server may still hold files for a moment
    raise RuntimeError("Some files could not be deleted. Stop anything using the folder and try again.")


def delete_site(folder, site):
    """Stop the site's dev server and remove its folder. Returns False if there is no such site."""
    d = site_path(workspace_root(folder), site)
    if not d:
        return False
    with JOBS_LOCK:
        if any(not j.finished and j.owner == folder and j.site_name == site for j in JOBS.values()):
            raise RuntimeError("This site is being cloned or built right now. Wait for it to finish.")
    stop_dev((folder, site))
    remove_tree(d)
    return True


def _last_used(site_dir):
    times = [os.path.getmtime(site_dir)]
    for sub in ("index.html", "payload"):
        try:
            times.append(os.path.getmtime(os.path.join(site_dir, sub)))
        except OSError:
            pass
    return max(times)


def _env_number(name, cast):
    try:
        return cast(os.environ.get(name) or 0)
    except ValueError:
        return cast(0)


def cleanup_sites(ttl_hours=None, max_sites=None, now=None):
    """Delete sites unused for `ttl_hours` (CLONER_TTL_HOURS) and then the oldest ones beyond `max_sites`
    (CLONER_MAX_SITES, counted over all workspaces). Sites being cloned or served are never touched."""
    ttl = _env_number("CLONER_TTL_HOURS", float) if ttl_hours is None else ttl_hours
    cap = _env_number("CLONER_MAX_SITES", int) if max_sites is None else max_sites
    if not ttl and not cap:
        return []
    now = time.time() if now is None else now
    with JOBS_LOCK:
        busy = {(j.owner, j.site_name) for j in JOBS.values() if j.is_active()}
    busy |= {k for k, (p, _port) in DEV_SERVERS.items() if p.poll() is None}
    found = []
    try:
        folders = [f for f in os.listdir(OUT_DIR) if WS_ID.match(f) and os.path.isdir(os.path.join(OUT_DIR, f))]
    except OSError:
        return []
    for folder in folders:
        root = os.path.join(OUT_DIR, folder)
        for s in os.listdir(root):
            d = site_path(root, s)
            if d:
                found.append((_last_used(d), folder, s, d))
    found.sort()
    removed = []

    def drop(item):
        _t, folder, s, d = item
        try:
            remove_tree(d)
            removed.append((folder, s))
            log.info("cleanup removed site=%s", s)
            return True
        except RuntimeError:
            return False

    keep = []
    for item in found:   # `found` is sorted oldest first
        expired = ttl and (now - item[0]) > ttl * 3600
        if expired and (item[1], item[2]) not in busy and drop(item):
            continue
        keep.append(item)
    if cap:
        for item in list(keep):
            if len(keep) <= cap:
                break
            if (item[1], item[2]) not in busy and drop(item):
                keep.remove(item)
    return removed


def start_cleanup_thread(interval=600):
    if not (_env_number("CLONER_TTL_HOURS", float) or _env_number("CLONER_MAX_SITES", int)):
        return None

    def loop():
        while True:
            try:
                cleanup_sites()
            except Exception as e:  # never let housekeeping kill the server
                print("cleanup error:", e)
            time.sleep(interval)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------- ZIP export
SECRET_FILE = re.compile(r"^\.env(\..*)?$|.*\.(db|db-journal|db-wal|db-shm|sqlite|sqlite3)$", re.I)
CMS_SKIP_DIRS = {"node_modules", ".next"}
ENV_EXAMPLE = """# PostgreSQL connection URL, for example postgres://user:password@localhost:5432/dbname
# Write special characters in the password as %-codes: @ is %40, # is %23, / is %2F, $ is %24.
# `node setup.mjs` fills this in for you.
DATABASE_URL=
# Any long random string. `node setup.mjs` creates one for you.
PAYLOAD_SECRET=
"""


def zip_entries(site_dir, kind):
    """(files, extra) for a ZIP. kind 'site' = the static clone without payload/; kind 'cms' = the Payload
    project without node_modules, .next, .env or database files. A blank .env.example replaces .env."""
    base = os.path.join(site_dir, "payload") if kind == "cms" else site_dir
    files = []
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        skip = CMS_SKIP_DIRS if kind == "cms" else (set(TOOL_DIRS) if rel == "." else set())
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not os.path.islink(os.path.join(dirpath, d)))
        for f in sorted(filenames):
            p = os.path.join(dirpath, f)
            if os.path.islink(p) or (kind == "cms" and SECRET_FILE.match(f)) \
                    or (kind == "site" and rel == "." and f in TOOL_FILES):
                continue
            files.append((p, f if rel == "." else rel.replace(os.sep, "/") + "/" + f))
    extra = []
    if kind == "cms":
        extra.append((".env.example", ENV_EXAMPLE.encode()))
    return files, extra


def write_zip(stream, files, extra=()):
    """Write a ZIP to a stream that may not be seekable (a socket)."""
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, arc in files:
            try:
                zf.write(path, arc)
            except OSError:
                continue   # the file disappeared while we were reading
        for arc, data in extra:
            zf.writestr(arc, data)


# ---------------------------------------------------------------- compare with original
COMPARE_LOCK = threading.Lock()
COMPARE_PROGRESS = {}
COMPARE_WIDTHS = (390, 768, 1366)
COMPARE_IMAGE = re.compile(r"^(original|clone)-(390|768|1366)\.png$")


class Busy(RuntimeError):
    pass


def run_compare(folder, site, page_file, width, cookie="", headers=None):
    """Screenshot a page of the clone and its original at one width. Returns what the UI needs to show them."""
    d = site_path(workspace_root(folder), site)
    if not d:
        raise LookupError("Site not found")
    if width not in COMPARE_WIDTHS:
        raise ValueError("Width must be 390, 768 or 1366")
    page_file = page_file or "index.html"
    if not re.match(r"^[\w.-]+\.html$", page_file) or not os.path.isfile(os.path.join(d, page_file)):
        raise ValueError("That page is not part of the clone")
    meta = read_json(os.path.join(d, "meta.json"))
    original = (meta.get("page_urls") or {}).get(page_file) or (meta.get("url") if page_file == "index.html" else None)
    if not original:
        raise ValueError("The original address of this page is not recorded. Refresh the site to record it.")
    ua = ((meta.get("options") or {}).get("user_agent")) or UA
    out = os.path.join(d, "_compare")
    clone_url = f"http://127.0.0.1:{PORT}/view/{folder}/{site}/{quote(page_file)}"
    if not COMPARE_LOCK.acquire(blocking=False):
        raise Busy("Another comparison is running. Try again in a moment.")
    try:
        def progress(message):
            COMPARE_PROGRESS[folder] = message
        progress("Starting browser")
        sizes = capture_pair(
            [{"url": original, "out": os.path.join(out, f"original-{width}.png"), "cookie": cookie, "headers": headers, "ua": ua},
             {"url": clone_url, "out": os.path.join(out, f"clone-{width}.png")}],
            width, ua=ua, progress=progress, chrome_path=os.environ.get("CLONER_CHROME_PATH") or None)
    finally:
        COMPARE_PROGRESS.pop(folder, None)
        COMPARE_LOCK.release()
    stamp = int(time.time())
    img = lambda which: f"/compare/image?site={quote(site)}&name={which}-{width}.png&v={stamp}"
    return {"original": img("original"), "clone": img("clone"), "original_url": original, "page": page_file,
            "width": width, "sizes": {"original": list(sizes[0]), "clone": list(sizes[1])}}


# ---------------------------------------------------------------- HTTP
def send_json(h, obj, status=200):
    body = json.dumps(obj).encode()
    h.send_response(status)
    origin = h.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        h.send_header("Access-Control-Allow-Origin", origin)
        h.send_header("Vary", "Origin")
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def parse_int(value, default, lo, hi, label):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number")
    if not lo <= n <= hi:
        raise ValueError(f"{label} must be between {lo} and {hi}")
    return n


class Handler(BaseHTTPRequestHandler):
    _new_ws = None

    def log_message(self, fmt, *args):
        if self.path.split("?")[0] in ("/status", "/health", "/jobs", "/sites", "/config", "/compare/image"):
            return   # polled constantly: would drown everything else
        access_log.info("%s %s", self.client_address[0], fmt % args)

    def end_headers(self):
        if self._new_ws:
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") == "https"
                                    or os.environ.get("CLONER_COOKIE_SECURE") == "1") else ""
            self.send_header("Set-Cookie", f"{WS_COOKIE}={self._new_ws}; Path=/; HttpOnly; SameSite=Strict; "
                                           f"Max-Age=315360000{secure}")
        super().end_headers()

    def _workspace(self):
        """Folder name of the caller's workspace. A new cookie is issued the first time we see someone.
        In shared mode there is one workspace for everybody and no cookie."""
        if SHARED:
            self._new_ws = None
            return SHARED_FOLDER
        m = re.search(r"(?:^|;\s*)" + WS_COOKIE + r"=([0-9a-f]{32})(?:;|$)", self.headers.get("Cookie") or "")
        if m:
            self._new_ws = None
            ws = m.group(1)
        else:
            ws = self._new_ws = secrets.token_hex(16)
        return ws_folder(ws)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return bool(host) and (ANY_HOST or host in ALLOWED_HOSTS)

    def _origin_ok(self, origin):
        origin = origin.lower()
        if origin in ALLOWED_ORIGINS:
            return True
        # with any host allowed, a page may call this server from its own address, and from nowhere else
        return ANY_HOST and urlparse(origin).netloc == (self.headers.get("Host") or "").lower()

    def _guard(self, check_origin=True):
        """Reject DNS-rebinding (bad Host) and cross-site requests (bad Origin): this server can run commands."""
        if not self._host_ok():
            send_json(self, {"error": "Forbidden host. If you open Cloner by an address other than localhost, "
                                      "set CLONER_ALLOWED_HOSTS on the server to include it."}, 403)
            return False
        origin = self.headers.get("Origin")
        if check_origin and origin and not self._origin_ok(origin):
            send_json(self, {"error": "Forbidden origin"}, 403)
            return False
        return True

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if path == "/health":   # for monitoring: no Host check, no cookie
            ok = os.path.isdir(OUT_DIR) and os.access(OUT_DIR, os.W_OK)
            with JOBS_LOCK:
                running = sum(1 for j in JOBS.values() if not j.finished)
            return send_json(self, {"ok": ok, "running": running}, 200 if ok else 503)
        if path.startswith("/view/"):
            if not self._guard(check_origin=False):
                return
            return self.serve_clone(path)
        if not self._guard():
            return
        folder = self._workspace()
        if path == "/status":
            qs = parse_qs(url.query)
            with JOBS_LOCK:
                c = JOBS.get((qs.get("id") or [""])[0])
            if not c or c.owner != folder:
                return send_json(self, {"error": "job not found"}, 404)
            try:
                since = max(0, int((qs.get("since") or ["0"])[0]))
            except ValueError:
                return send_json(self, {"error": "since must be a whole number"}, 400)
            lines, nxt = c.log.since(since)
            if isinstance(c, PayloadJob):
                alive = c.dev is not None and c.dev.poll() is None
                return send_json(self, {
                    "site": c.site, "project": c.proj, "current": c.current, "finished": c.finished,
                    "error": c.error, "url": c.url, "log": lines, "next": nxt, "dev_alive": alive,
                    "cancelled": c.cancelled, "elapsed": int(time.time() - c.created),
                    "dev_exit": None if c.dev is None or alive else c.dev.returncode})
            return send_json(self, {
                "site": c.site_name, "folder": c.site_dir, "view": f"/view/{folder}/{c.site_name}/",
                "pages": c.done_pages, "full_site": c.full_site,
                "max_pages": max(c.done_pages, min(c.max_pages, c.discovered)) if c.full_site else c.max_pages, "assets": len(c.assets) - c.failed - c.missing,
                "errors": c.failed + c.page_failed, "current": c.current, "finished": c.finished,
                "error": c.error, "cancelled": c.cancelled, "elapsed": int(time.time() - c.created),
                "log": lines, "next": nxt})
        if path == "/compare/status":
            return send_json(self, {"stage": COMPARE_PROGRESS.get(folder)})
        if path == "/sites":
            return send_json(self, {"sites": list_sites(workspace_root(folder), folder)})
        if path == "/jobs":
            return send_json(self, {"jobs": list_jobs(folder)})
        if path == "/jobs/history":
            owner_history = [
                item for item in JOB_HISTORY
                if item.get("kind") in ("clone", "cms")
                and (SHARED or item.get("owner") == folder)
            ]
            return send_json(self, {"history": list(owner_history)[-50:]})
        if path == "/config":
            return send_json(self, {"shared": SHARED, "cms_dev": CMS_DEV, "max_clones": MAX_CLONES,
                                    "max_builds": MAX_BUILDS})
        if path == "/sites/info":
            d = site_path(workspace_root(folder), (parse_qs(url.query).get("site") or [""])[0])
            if not d:
                return send_json(self, {"error": "Site not found"}, 404)
            return send_json(self, {"meta": read_json(os.path.join(d, "meta.json")),
                                    "report": read_json(os.path.join(d, "report.json")) or None})
        if path == "/sites/thumb":
            d = site_path(workspace_root(folder), (parse_qs(url.query).get("site") or [""])[0])
            fp = os.path.join(d, "thumb.jpg") if d else None
            if not fp or not os.path.isfile(fp):
                return send_json(self, {"error": "not found"}, 404)
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/compare/image":
            return self.serve_compare_image(folder, parse_qs(url.query))
        if path.startswith("/download/"):
            return self.serve_zip(folder, unquote(path[len("/download/"):]))
        if path in ("/", "/index.html"):
            with open(os.path.join(ROOT, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path in ("/manual", "/manual/"):
            fp = os.path.join(ROOT, "templates", "manual", "index.html")
            if not os.path.isfile(fp):
                return send_json(self, {"error": "not found"}, 404)
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/manual/"):
            man_root = os.path.realpath(os.path.join(ROOT, "templates", "manual"))
            rel = unquote(path[len("/manual/"):]).lstrip("/\\")
            fp = os.path.realpath(os.path.join(man_root, rel)) if "\x00" not in rel else man_root
            if not inside(man_root, fp) or not os.path.isfile(fp) \
                    or not fp.lower().endswith((".png", ".jpg", ".jpeg", ".svg", ".webp")):
                return send_json(self, {"error": "not found"}, 404)
            with open(fp, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(fp)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(body)
        send_json(self, {"error": "not found"}, 404)

    def serve_compare_image(self, folder, qs):
        name = (qs.get("name") or [""])[0]
        d = site_path(workspace_root(folder), (qs.get("site") or [""])[0])
        fp = os.path.join(d, "_compare", name) if d and COMPARE_IMAGE.match(name) else None
        if not fp or not os.path.isfile(fp):
            return send_json(self, {"error": "not found"}, 404)
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def serve_report(self, folder, site):
        d = site_path(workspace_root(folder), site)
        fp = os.path.join(d, "report.json") if d else None
        if not fp or not os.path.isfile(fp):
            return send_json(self, {"error": "not found"}, 404)
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Disposition", f'attachment; filename="{site}-report.json"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_zip(self, folder, name):
        if name.endswith("-report.json"):
            return self.serve_report(folder, name[:-len("-report.json")])
        if name.endswith("-cms.zip"):
            site, kind = name[:-len("-cms.zip")], "cms"
        elif name.endswith(".zip"):
            site, kind = name[:-len(".zip")], "site"
        else:
            return send_json(self, {"error": "not found"}, 404)
        d = site_path(workspace_root(folder), site)
        if not d or (kind == "cms" and not os.path.isdir(os.path.join(d, "payload"))):
            return send_json(self, {"error": "not found"}, 404)
        files, extra = zip_entries(d, kind)
        try:
            os.utime(d)   # downloading counts as using the site, so cleanup keeps it
        except OSError:
            pass
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{site}{"-cms" if kind == "cms" else ""}.zip"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")   # streamed, so the length is unknown
        self.end_headers()
        try:
            write_zip(self.wfile, files, extra)
        except OSError:
            pass   # the client cancelled the download

    def serve_clone(self, path):
        """/view/<workspace>/<site>/<file>. The workspace id in the URL is an unguessable preview link; the
        cookie cannot be used here because the page runs in a sandbox that does not send it."""
        parts = path[len("/view/"):].split("/", 2)
        if len(parts) < 2 or not WS_ID.match(parts[0]):
            return send_json(self, {"error": "not found"}, 404)
        vid, site = parts[0], unquote(parts[1])
        rel = unquote(parts[2]) if len(parts) > 2 else ""
        root = os.path.join(OUT_DIR, vid)
        site_dir = site_path(root, site) if os.path.isdir(root) else None
        rel_norm = rel.replace("\\", "/").lstrip("/")
        if not site_dir or "\x00" in rel or rel_norm.split("/")[0] in TOOL_DIRS or rel_norm in TOOL_FILES:
            return send_json(self, {"error": "not found"}, 404)
        if len(parts) == 2:   # /view/<ws>/<site> -> add the slash so relative links resolve
            self.send_response(301)
            self.send_header("Location", path + "/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        real_site = os.path.realpath(site_dir)
        fp = os.path.realpath(os.path.join(real_site, rel.lstrip("/\\")))
        if os.path.isdir(fp):
            fp = os.path.join(fp, "index.html")
        if not os.path.isfile(fp):
            requested = os.path.basename(rel_norm)
            asset_dir_real = os.path.realpath(os.path.join(real_site, "assets"))
            if os.path.isdir(asset_dir_real):
                for candidate_name in os.listdir(asset_dir_real):
                    candidate_real = os.path.realpath(os.path.join(asset_dir_real, candidate_name))
                    if not inside(asset_dir_real, candidate_real):
                        continue
                    if candidate_name == requested or candidate_name.split("_", 1)[-1] == requested:
                        fp = candidate_real
                        break
        if not os.path.isfile(fp):
            ext = os.path.splitext(rel_norm)[1].lower()
            if ext in (".js", ".mjs", ".css", ".json", ".map", ".wasm"):
                meta_path = os.path.join(real_site, "meta.json")
                try:
                    meta = read_json(meta_path)
                    source = meta.get("url") if isinstance(meta, dict) else None
                    source_origin = f"{urlsplit(source).scheme}://{urlsplit(source).netloc}" if source else None
                except Exception:
                    source_origin = None
                if source_origin:
                    live_url = urljoin(source_origin + "/", rel_norm)
                    try:
                        body, ctype, _ = fetch(live_url, retries=1, timeout=10,
                                               retry_timeouts=False, settings=HttpSettings(
                                                   ua=clean_user_agent(None) or UA,
                                                   headers=None, cookie=None, site_key=host_key(live_url)),
                                               max_bytes=MAX_ASSET_BYTES)
                        name = f"{hashlib.md5(live_url.encode()).hexdigest()[:8]}_{os.path.basename(urlparse(live_url).path)}"
                        asset_dir = os.path.join(real_site, "assets")
                        os.makedirs(asset_dir, exist_ok=True)
                        save_fp = os.path.realpath(os.path.join(asset_dir, name))
                        if inside(asset_dir, save_fp):
                            with open(save_fp, "wb") as out:
                                out.write(body)
                            fp = save_fp
                    except Exception:
                        pass
        if not inside(real_site, fp) or not os.path.isfile(fp):
            return send_json(self, {"error": "not found"}, 404)
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(fp)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        # Keep a normal origin so ES modules can load, but never allow cloned scripts to call the server API.
        self.send_header("Content-Security-Policy",
                         "default-src 'self' https: data: blob:; "
                         "script-src 'self' 'unsafe-inline' https: blob: data:; "
                         "style-src 'self' 'unsafe-inline' https: data:; "
                         "font-src 'self' https: data:; "
                         "img-src 'self' https: data: blob:; "
                         "media-src 'self' https: data: blob:; "
                         "connect-src https: wss: blob: data:")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self._guard():
            return
        self.send_response(204)
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return send_json(self, {"error": "Invalid Content-Length"}, 400)
        if length < 0 or length > MAX_BODY:
            return send_json(self, {"error": "Request body too large"}, 413)
        # Read the body before answering anything. A reply sent while the client is still uploading makes the
        # connection reset, and the client then sees "connection aborted" instead of our error message.
        body = self.rfile.read(length)
        if not self._guard():
            return
        folder = self._workspace()
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return send_json(self, {"error": "Content-Type must be application/json"}, 415)
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise ValueError
        except ValueError:
            return send_json(self, {"error": "Request body must be a JSON object"}, 400)
        path = urlparse(self.path).path
        try:
            if path == "/clone":
                return self.start_clone(req, folder)
            if path == "/payload":
                return self.start_payload(req, folder)
            if path == "/payload/stop":
                return send_json(self, {"stopped": stop_dev((folder, str(req.get("site") or "")))})
            if path == "/sites/delete":
                return self.remove_site(req, folder)
            if path == "/compare":
                return self.compare(req, folder)
            if path == "/jobs/cancel":
                result = cancel_job(folder, str(req.get("id") or ""))
                if result is None:
                    return send_json(self, {"error": "job not found"}, 404)
                return send_json(self, {"cancelled": result})
        except ValueError as e:
            return send_json(self, {"error": str(e)}, 400)
        except CapacityError as e:
            return send_json(self, {"error": str(e)}, 429)
        send_json(self, {"error": "not found"}, 404)

    def remove_site(self, req, folder):
        try:
            deleted = delete_site(folder, req.get("site"))
        except RuntimeError as e:
            return send_json(self, {"error": str(e)}, 409)
        if not deleted:
            return send_json(self, {"error": "Site not found"}, 404)
        send_json(self, {"deleted": True})

    def compare(self, req, folder):
        try:
            result = run_compare(folder, str(req.get("site") or ""), str(req.get("page") or ""),
                                 parse_int(req.get("width"), 1366, 1, 100000, "Width"),
                                 clean_cookie(req.get("cookie")), parse_headers(req.get("headers")))
        except LookupError as e:
            return send_json(self, {"error": str(e)}, 404)
        except Busy as e:
            return send_json(self, {"error": str(e)}, 409)
        except BrowserUnavailable as e:
            return send_json(self, {"error": str(e)}, 501)
        except Exception as e:   # not ValueError: that one is a 400 further up
            if isinstance(e, ValueError):
                raise
            return send_json(self, {"error": f"The comparison failed: {str(e).splitlines()[0][:200]}"}, 500)
        send_json(self, result)

    def start_clone(self, req, folder):
        url = str(req.get("url") or "").strip()
        if not url:
            raise ValueError("Enter a web address")
        if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
            url = "https://" + url
        elif not HTTP_URL.match(url):
            raise ValueError("Only http and https addresses can be cloned")
        if not urlparse(url).hostname:
            raise ValueError("That web address has no host name")
        full_site = req.get("full_site") is True
        max_pages = FULL_SITE_MAX if full_site else parse_int(req.get("max_pages"), 20, 1, 1000, "Maximum pages")
        render = normalize_render(req.get("render"))
        page_workers = parse_int(req.get("page_workers"), None, 1, 6, "Parallel pages")
        delay_ms = parse_int(req.get("delay_ms"), None, 0, 10000, "Delay between pages")
        try:
            keep_scripts = req.get("keep_scripts") if isinstance(req.get("keep_scripts"), bool) else True
            c = Cloner(url, max_pages, render=render, keep_scripts=keep_scripts,
                       root=workspace_root(folder), owner=folder, page_workers=page_workers, delay_ms=delay_ms,
                       respect_robots=req.get("respect_robots") is not False, user_agent=req.get("user_agent"),
                       headers=req.get("headers"), cookie=req.get("cookie"), refresh=req.get("refresh") is True,
                       animations=req.get("animations") is not False, full_site=full_site, by=req.get("by"),
                       carousels=None if req.get("carousels") is None else req.get("carousels") is True)
        except OSError as e:
            return send_json(self, {"error": f"Cannot create the output folder: {e}"}, 500)
        job_id = register_job(c, lambda j: isinstance(j, Cloner) and j.site_dir == c.site_dir, clone_capacity(folder))
        if not job_id:
            return send_json(self, {"error": "This site is already being cloned right now"}, 409)
        log.info("clone started site=%s url=%s pages<=%d render=%s refresh=%s login=%s", c.site_name, log_url(c.start),
                 max_pages, c.render, c.refresh, c.http.has_auth)
        threading.Thread(target=run_job, args=(c,), daemon=True).start()
        send_json(self, {"id": job_id})

    def start_payload(self, req, folder):
        root = workspace_root(folder)
        site = str(req.get("site") or "")
        if site not in [s["site"] for s in list_sites(root, folder)]:
            raise ValueError("Site not found. Clone it first.")
        db = req.get("db") or "postgres"
        if db not in payload_gen.DB:
            raise ValueError("Only PostgreSQL is supported for the CMS")
        db_url = str(req.get("db_url") or "").strip()
        if not CMS_DEV:
            db_url = ""   # the server never connects to a database here, so never keep a password for one
        elif not db_url:
            raise ValueError("Enter the PostgreSQL connection URL")
        if db_url:
            if not re.match(r"^postgres(ql)?://", db_url, re.I):
                raise ValueError("The connection URL must start with postgres:// or postgresql://")
            if len(db_url) > 2000 or any(ch in db_url for ch in "\r\n\x00"):
                raise ValueError("The connection URL is not valid")
        port = parse_int(req.get("port"), 3000, 1024, 65535, "Port")
        # unless CLONER_CMS_DEV=1 only the project is generated; npm and dev servers stay off the server
        start, install, seed = (req.get(k) is True and CMS_DEV for k in ("start", "install", "seed"))
        if start and MAX_DEV_SERVERS and live_dev_servers(exclude=(folder, site)) >= MAX_DEV_SERVERS:
            raise CapacityError(f"The server already runs {MAX_DEV_SERVERS} CMS dev servers, which is its limit. "
                                "Stop one of them first.")
        j = PayloadJob(site, db, db_url, install, seed, start, port, root=root, owner=folder)
        job_id = register_job(j, lambda o: isinstance(o, PayloadJob) and o.key == j.key, build_capacity)
        if not job_id:
            return send_json(self, {"error": "A build is already running for this site"}, 409)
        log.info("cms build started site=%s db=%s install=%s seed=%s start=%s", site, db, install, seed, start)
        threading.Thread(target=run_payload_job, args=(j,), daemon=True).start()
        send_json(self, {"id": job_id})


class QuietServer(ThreadingHTTPServer):
    """A browser closing a tab or cancelling a download is normal, not an error worth a stack trace."""

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main():
    logging.basicConfig(level=(os.environ.get("CLONER_LOG_LEVEL") or "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.makedirs(OUT_DIR, exist_ok=True)
    interrupted = mark_interrupted()
    if interrupted:
        log.warning("%d clone(s) were still running when the server last stopped; marked as interrupted", interrupted)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = QuietServer((HOST, PORT), Handler)
    start_cleanup_thread()
    if HOST not in ("127.0.0.1", "localhost", "::1") and not ANY_HOST and len(ALLOWED_HOSTS) <= 2:
        log.warning("Listening on %s but CLONER_ALLOWED_HOSTS is not set, so browsers that use any other address get "
                    "'403 Forbidden host'. Set CLONER_ALLOWED_HOSTS=<address>:%d (comma separated), or * to accept "
                    "any address on a trusted network.", HOST, PORT)
    print(f"Cloner running at http://localhost:{PORT}  (data: {OUT_DIR})")
    log.info("listening on %s:%d shared=%s cms_dev=%s limits: clones=%d builds=%d per_user=%d dev_servers=%d", HOST, PORT,
             SHARED, CMS_DEV, MAX_CLONES, MAX_BUILDS, MAX_PER_USER, MAX_DEV_SERVERS)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        stop_all_dev()


if __name__ == "__main__":
    main()
