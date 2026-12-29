"""HTTP server: token-protected feeds, session-protected admin API, static UI."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from email.errors import FirstHeaderLineIsContinuationDefect, MissingHeaderBodySeparatorDefect
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, backup, feed_tokens, m3u, rules, timezones, updates, xmltv, xtream
from .config import Config, _persistent_secret
from .engine import IS_GUIDE, MAX_NUMBER, Busy, Engine, feed_warnings
from .log_safety import failure_reason

log = logging.getLogger("aiolineup.http")

STATIC_DIR = Path(__file__).parent / "static"


def _version_assets(html: bytes) -> bytes:
    """Add ?v=<content hash> to the UI's asset URLs. A proxy in front may cache static files for
    hours despite no-cache, and a new page with an old stylesheet breaks; a new hash forces a refetch."""
    digest = hashlib.sha256()
    for name in ("app.css", "app.js", "icons.svg", "icon.svg"):
        digest.update((STATIC_DIR / name).read_bytes())
    version = digest.hexdigest()[:10].encode()
    # The sprite's URLs carry a #symbol after the file name, so the version goes before it.
    return re.sub(rb'(/static/[a-z0-9_-]+\.(?:css|js|svg))(?=["#])', rb"\1?v=" + version, html)


SESSION_COOKIE = "aiolineup_session"
SESSION_TTL = 30 * 86400
_SESSION_RE = re.compile(r"([0-9]{1,12})\.([A-Za-z0-9_-]{43})")
# Marks a browser that has signed in before, so that it gets its own failure limit. It proves
# nothing else: a session is still needed for everything.
LOGIN_COOKIE = "aiolineup_login"
LOGIN_COOKIE_TTL = 90 * 86400
_MARKER_RE = re.compile(r"([0-9]{1,12})\.([0-9a-f]{32})\.([A-Za-z0-9_-]{43})")
MAX_BODY = 1024 * 1024
MAX_CONNECTIONS = 32
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_FAILURES = 10
BULK_LIMIT = 2000
_FEED_RE = re.compile(r"^/feed/([^/]+)/(playlist\.m3u|epg\.xml|epg\.xml\.gz)$")
_CATCHUP_RE = re.compile(r"/feed/([^/]+)/catchup/([1-9][0-9]{0,17})/([1-9][0-9]{0,17})\.(ts|m3u8)")
_UNIX_SECONDS_RE = re.compile(r"[0-9]{1,11}")
_YEAR_2000 = 946684800
# The first line of a built playlist that holds catch-up placeholders (engine.build_playlist).
_PLACEHOLDER_LINE_RE = re.compile(rb"#EXTM3U ([0-9a-f]{64}) ([0-9]{10})\n")
_SOURCE_ROUTE = re.compile(r"/sources/(\d+)(/refresh)?")
_LOG_METHODS = {method: method for method in ("GET", "HEAD", "POST", "PUT", "DELETE")}
_LOG_FEEDS = {name: f"/feed/***/{name}" for name in ("playlist.m3u", "epg.xml", "epg.xml.gz")}
_LOG_ROUTES = {
    f"/api/{name}": f"/api/{name}"
    for name in (
        "login",
        "logout",
        "about",
        "overview",
        "channels",
        "channel",
        "selection",
        "channel/number",
        "channel/streams",
        "channel/edit",
        "sources",
        "timezones",
        "refresh",
        "epg",
        "epg/search",
        "epg/mapping",
        "epg/rebuild",
        "settings",
        "feed-token",
        "backup",
        "backup/import",
    )
}
_LOG_ROUTES.update({"/health": "/health", "/": "/", "/index.html": "/"})
_LOG_ROUTES.update(
    dict.fromkeys(
        ("/static/app.css", "/static/app.js", "/static/icon.svg", "/static/icons.svg"),
        "/static/asset",
    )
)


def _route_label(target: str) -> str:
    try:
        raw_path = urlsplit(target).path
    except ValueError:
        return "-"
    feed, catchup = _FEED_RE.fullmatch(raw_path), _CATCHUP_RE.fullmatch(raw_path)
    if match := feed or catchup:
        if re.fullmatch(r"[A-Za-z0-9_-]+", match[1]) and not re.search(r"[\x00-\x20\x7f]", target):
            return _LOG_FEEDS[match[2]] if feed else "/feed/***/catchup"
    path = unquote(raw_path)
    if path.startswith("/api/") and (match := _SOURCE_ROUTE.fullmatch(path[4:])):
        return "/api/sources/:id/refresh" if match[2] else "/api/sources/:id"
    return _LOG_ROUTES.get(path, "-")


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
CSP = (
    "default-src 'self'; img-src 'self' https: data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def _wants_gzip(header: str) -> bool:
    """True when Accept-Encoding lists gzip with a q value above 0."""
    for part in header.split(","):
        bits = [b.strip() for b in part.split(";")]
        if not bits or bits[0].lower() != "gzip":
            continue
        quality = 1.0
        for bit in bits[1:]:
            if bit.lower().startswith("q="):
                try:
                    quality = float(bit.split("=", 1)[1])
                except ValueError:
                    quality = 0.0
        return quality > 0
    return False


def _public_source(row, db) -> dict:
    """A sources row as the API sends it: of the provider's account only the expiry date and,
    for the time zone, the known zone it reports and whether to warn that none is known."""
    out = dict(row)
    account = json.loads(out.pop("account") or "{}")
    out["expires"] = account.get("exp_date")
    if out["kind"] == "xtream":
        out["reported_timezone"] = timezones.find(account.get("timezone") or "")
        # Only catch-up needs the zone. The key is the one the provider's refresh writes.
        out["timezone_warning"] = not xtream.time_zone(row)[1] and bool(
            db.one(
                "SELECT EXISTS(SELECT 1 FROM streams WHERE source_id = ?"
                " AND json_type(attrs, '$._archive_days') IS NOT NULL)",
                (out["id"],),
            )[0]
        )
    else:
        del out["timezone"]
    return out


class HTTPError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _signature(key: bytes, text: str) -> str:
    digest = hmac.new(key, text.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


class App:
    def __init__(self, cfg: Config, engine: Engine):
        self.cfg = cfg
        self.engine = engine
        self.db = engine.db
        secret = _persistent_secret(cfg.data_dir / "session_secret")
        # Changing ADMIN_PASSWORD invalidates all existing sessions.
        self.session_key = hmac.new(
            secret.encode(), cfg.admin_password.encode(), hashlib.sha256
        ).digest()
        # Its own key, so a marker can never pass as a session or the other way round.
        self.marker_key = hmac.new(self.session_key, b"login marker", hashlib.sha256).digest()
        # Recent failure times per known browser; None is the limit all other browsers share.
        # Browser ids need a valid marker, so strangers cannot add entries.
        self._failures: dict[str | None, deque[float]] = {}
        self._failures_lock = threading.Lock()

    # ------------------------------------------------------------ sessions

    def make_session(self) -> str:
        expiry = str(int(time.time()) + SESSION_TTL)
        return f"{expiry}.{_signature(self.session_key, expiry)}"

    def check_session(self, value: str | None) -> bool:
        match = _SESSION_RE.fullmatch(value or "")
        if not match or int(match[1]) < time.time():
            return False
        return hmac.compare_digest(match[2], _signature(self.session_key, match[1]))

    # ------------------------------------------------------------ login limits

    def make_marker(self, browser: str | None) -> str:
        """The marker cookie. A known browser keeps its id, or signing in would reset its limit."""
        text = f"{int(time.time()) + LOGIN_COOKIE_TTL}.{browser or secrets.token_hex(16)}"
        return f"{text}.{_signature(self.marker_key, text)}"

    def known_browser(self, markers: Iterable[str]) -> str | None:
        """The browser id in the first valid marker. Another app on a parent domain can add junk
        cookies of the same name, so several are tried."""
        for marker in islice(markers, 8):
            match = _MARKER_RE.fullmatch(marker)
            if not match or int(match[1]) <= time.time():
                continue
            if hmac.compare_digest(match[3], _signature(self.marker_key, f"{match[1]}.{match[2]}")):
                return match[2]
        return None

    def check_login(self, user: str, password: str, browser: str | None = None) -> bool:
        # One lock over check, comparison and record: simultaneous guesses cannot slip past.
        with self._failures_lock:
            now = time.monotonic()
            for key, times in list(self._failures.items()):
                while times and times[0] <= now - LOGIN_WINDOW:
                    times.popleft()
                if not times:
                    del self._failures[key]
            if len(self._failures.get(browser, ())) >= LOGIN_MAX_FAILURES:
                raise HTTPError(429, "Too many failed logins. Try again in a few minutes.")
            # JSON can hold lone surrogates, which plain UTF-8 refuses to encode.
            ok_user = hmac.compare_digest(
                user.encode("utf-8", "surrogatepass"), self.cfg.admin_user.encode()
            )
            ok_pass = hmac.compare_digest(
                password.encode("utf-8", "surrogatepass"), self.cfg.admin_password.encode()
            )
            if ok_user and ok_pass:
                return True
            self._failures.setdefault(browser, deque()).append(now)
        time.sleep(0.5)
        return False

    @staticmethod
    def feed_urls(base: str, token: str) -> dict:
        prefix = f"{base}/feed/{token}"
        return {
            "playlist": f"{prefix}/playlist.m3u",
            "epg": f"{prefix}/epg.xml",
            "epg_gz": f"{prefix}/epg.xml.gz",
        }


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, app: App):
        super().__init__(addr, Handler)
        self.app = app
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)  # overloaded: drop instead of spawning threads
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        log.error(
            "%s HTTP connection failed: %s", client_address[0], failure_reason(sys.exception())
        )


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = f"aiolineup/{__version__}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # per socket operation; stops slow clients holding threads

    # ------------------------------------------------------------ plumbing

    @property
    def app(self) -> App:
        return self.server.app

    def finish(self):
        super().finish()
        self.app.db.close()  # this thread's SQLite connection ends with its connection

    def handle_one_request(self):
        # A reused connection can time out before the stdlib parses its next request.
        self.command = None
        self.path = ""
        super().handle_one_request()

    def _log_fields(self) -> tuple[str, str]:
        return _LOG_METHODS.get(self.command, "-"), _route_label(self.path)

    def send_error(self, code, message=None, explain=None):
        # The stdlib supplies request fragments and exception messages in these fields.
        # Parsing can fail before the version is set, leaving the HTTP/0.9 default.
        if self.request_version == "HTTP/0.9":
            self.request_version = self.protocol_version
        super().send_error(code)

    def log_request(self, code="-", size="-"):
        status = int(code) if isinstance(code, int) else "-"
        log.info("%s %s %s %s", self.client_address[0], *self._log_fields(), status)

    def log_error(self, fmt, *args):
        # send_error already records the response through log_request.
        if fmt == "Request timed out: %r":
            log.info(
                "%s %s %s - request timed out: I/O (ETIMEDOUT)",
                self.client_address[0],
                *self._log_fields(),
            )

    def log_message(self, fmt, *args):
        # Generic stdlib messages may include raw request text.
        pass

    def _base_headers(self, status: int, ctype: str, length: int | None, extra: dict):
        if self._must_close(status):
            extra = {**extra, "Connection": "close"}
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in extra.items():
            for value in v if isinstance(v, list) else [v]:  # a list repeats the header
                self.send_header(k, value)
        self.end_headers()

    def send_json(self, data, status: int = 200, extra: dict | None = None):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        self._base_headers(
            status,
            "application/json; charset=utf-8",
            len(body),
            {"Cache-Control": "no-store", **(extra or {})},
        )
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_json(self, status: int, message: str):
        self.send_json({"error": message}, status)

    def _body_length(self) -> int | None:
        """The body length the headers give (0 without one), or None when they are ambiguous:
        repeated or odd lengths, or lines the parser drops or folds into another header."""
        dropped = (FirstHeaderLineIsContinuationDefect, MissingHeaderBodySeparatorDefect)
        if any(isinstance(d, dropped) for d in self.headers.defects):
            return None
        if any("\n" in value for value in self.headers.values()):
            return None
        values = self.headers.get_all("Content-Length", ["0"])
        if len(values) > 1 or not re.fullmatch(r"[0-9]{1,18}[ \t]*", values[0]):
            return None
        return int(values[0])

    def _must_close(self, status: int) -> bool:
        """Left on the connection, request body bytes would be parsed as the next request.
        A small body a successful reply ignored is skipped; otherwise the connection ends."""
        length = self._body_length()
        if length is None or "Transfer-Encoding" in self.headers:  # chunked is never read
            return True
        if self._body_read or length == 0:
            return False
        if status >= 400 or length > MAX_BODY:
            return True
        self.rfile.read(length)
        self._body_read = True
        return False

    def read_json(self, limit: int = MAX_BODY) -> dict:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HTTPError(415, "Expected application/json.")
        if "Transfer-Encoding" in self.headers:
            raise HTTPError(411, "Send the body with a Content-Length.")
        length = self._body_length() or 0  # _dispatch refused an ambiguous one
        if length > limit:
            raise HTTPError(413, "Request body too large.")
        raw = self.rfile.read(length) if length else b"{}"
        self._body_read = True
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, RecursionError):  # bad JSON or UTF-8, a huge number, deep nesting
            raise HTTPError(400, "Invalid JSON.") from None
        if not isinstance(data, dict):
            raise HTTPError(400, "Expected a JSON object.")
        return data

    def cookies(self, name: str) -> Iterator[str]:
        """The values sent under this name; a browser can hold several for different scopes.
        Browsers send one Cookie header, so only the first is read, which bounds the work."""
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, equals, value = part.strip().partition("=")
            if equals and key == name:
                yield value

    def cookie(self, name: str) -> str | None:
        return next(self.cookies(name), None)

    def is_https(self) -> bool:
        if self.app.cfg.secure_cookies is not None:
            return self.app.cfg.secure_cookies
        return (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip() == "https"

    def base_url(self) -> str:
        if self.app.cfg.public_url:
            return self.app.cfg.public_url
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost"
        host = host.split(",")[0].strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            host = "localhost"
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
        return f"{'https' if proto == 'https' else 'http'}://{host}"

    # ------------------------------------------------------------ dispatch

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str):
        self._body_read = False
        try:
            if self._body_length() is None:
                raise HTTPError(400, "Bad Content-Length.")
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
            if path == "/health":
                self.app.db.one("SELECT 1")
                return self.send_json({"status": "ok", "version": __version__})
            # Tokens are [A-Za-z0-9_-], so a real feed URL never needs encoding;
            # matching the raw path refuses encoded variants.
            m = _FEED_RE.match(parts.path)
            if m and method == "GET":
                return self.serve_feed(m.group(1), m.group(2))
            if (m := _CATCHUP_RE.fullmatch(parts.path)) and method == "GET":
                return self.serve_catchup(*m.groups(), query)
            if path.startswith("/api/"):
                return self.api(method, path[4:], query)
            if method == "GET":
                return self.serve_static(path)
            raise HTTPError(404, "Not found.")
        except HTTPError as exc:
            self.send_error_json(exc.status, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            log.error(
                "request failed: %s %s: %s",
                *self._log_fields(),
                failure_reason(exc),
            )
            try:
                self.send_error_json(500, "Internal error.")
            except OSError:
                pass

    # ------------------------------------------------------------ feeds

    def serve_feed(self, token: str, name: str):
        if not feed_tokens.match(self.app.db, token):
            raise HTTPError(404, "Not found.")
        engine = self.app.engine
        # Private: a proxy that kept a copy could serve it after the token was replaced.
        extra = {"Cache-Control": "private, no-cache"}
        gzipped = False
        if name == "playlist.m3u":
            path, ctype = engine.playlist_path, "audio/x-mpegurl; charset=utf-8"
        elif name == "epg.xml.gz":
            path, ctype = engine.epg_gz_path, "application/gzip"
        else:
            ctype = "application/xml; charset=utf-8"
            path = engine.epg_path
            extra["Vary"] = "Accept-Encoding"
            gzipped = _wants_gzip(self.headers.get("Accept-Encoding") or "")
        # Open first: an atomic replace can't change what we send.
        fh = None
        if gzipped:
            with contextlib.suppress(FileNotFoundError):
                fh = open(engine.epg_gz_path, "rb")
                extra["Content-Encoding"] = "gzip"
        if fh is None:
            try:
                fh = open(path, "rb")
            except FileNotFoundError:
                raise HTTPError(503, "Feed not generated yet.") from None
        with fh:
            st = os.fstat(fh.fileno())
            size, tag = st.st_size, f"{st.st_mtime_ns:x}-{st.st_size:x}"
            first, start = b"", 0
            placeholder, count = b"", 0  # catch-up addresses waiting for this reader's token
            if name == "playlist.m3u":
                # The first line can hold the reader's own token, so it is written per request
                # and the file holds none: a replaced token never lives on in it.
                first = self._playlist_header(token)
                built = fh.readline()
                start = len(built)
                size += len(first) - start
                own = first
                if match := _PLACEHOLDER_LINE_RE.fullmatch(built):
                    placeholder, count = match[1], int(match[2])
                if count:
                    size += count * (len(token) - len(placeholder))
                    own += token.encode()
                tag += f"-{hashlib.sha256(own).hexdigest()[:16]}"
            etag = f'"{tag}"'
            extra["ETag"] = etag
            extra["Last-Modified"] = self.date_time_string(int(st.st_mtime))
            if self.headers.get("If-None-Match") == etag:
                self._base_headers(304, ctype, None, extra)
                return
            self._base_headers(200, ctype, size, extra)
            if self.command == "HEAD":
                return
            self.wfile.write(first)
            self.wfile.flush()
            if count:
                # Fixed blocks, so a long line cannot grow memory. The end of each is held back:
                # a placeholder split between two blocks is complete in the next round.
                new, held = token.encode(), b""
                while block := fh.read(256 * 1024):
                    data = (held + block).replace(placeholder, new)
                    cut = max(0, len(data) - len(placeholder) + 1)
                    self.wfile.write(data[:cut])
                    held = data[cut:]
                self.wfile.write(held)
                return
            try:
                self.connection.sendfile(fh, start)
            except (AttributeError, OSError):
                # socket.sendfile leaves the file at the offset it sent up to.
                while chunk := fh.read(256 * 1024):
                    self.wfile.write(chunk)

    def serve_catchup(
        self, token: str, source_id: str, stream_id: str, ext: str, query: dict
    ) -> None:
        """302 to the provider's address of a past programme; the stream never passes here."""
        db, engine = self.app.db, self.app.engine
        if not feed_tokens.match(db, token):
            raise HTTPError(404, "Not found.")
        sid = int(source_id)
        reference = f"xtream://{sid}/{stream_id}"
        with db.snapshot():
            src = db.one(
                "SELECT * FROM sources WHERE id = ? AND kind = 'xtream' AND enabled = 1", (sid,)
            )
            key = f"xc:{src['provider_key']}:{stream_id}" if src else ""
            offered = (
                src is not None
                and db.one("SELECT 1 FROM selections WHERE channel_key = ?", (key,)) is not None
                and any(
                    on
                    and row["source_id"] == sid
                    and row["url"] == reference
                    and engine.stream_days(row) > 0
                    for _, row, on in engine.channel_streams(key)
                )
            )
        if not offered:
            raise HTTPError(404, "Not found.")
        times = [query.get("start", ""), query.get("end", "")]
        if not all(_UNIX_SECONDS_RE.fullmatch(t) for t in times):
            raise HTTPError(400, "Bad start or end.")
        start, end = map(int, times)
        # A minute of slack for a player whose clock runs ahead.
        if not (_YEAR_2000 <= start <= time.time() + 60 and end > start):
            raise HTTPError(400, "Bad start or end.")
        location = xtream.archive_url(src, stream_id, ext, start, end)
        self._base_headers(
            302,
            "text/plain; charset=utf-8",
            0,
            {"Location": location, "Cache-Control": "no-store"},
        )

    def _playlist_header(self, token: str) -> bytes:
        header = "#EXTM3U"
        base = self.app.cfg.public_url
        if base and self.app.db.settings()["playlist_epg_header"]:
            header += f' x-tvg-url="{base}/feed/{token}/epg.xml"'
        return f"{header}\n".encode()

    # ------------------------------------------------------------ static

    def serve_static(self, path: str):
        if path in ("/", "/index.html"):
            target = STATIC_DIR / "index.html"
        else:
            name = path.removeprefix("/static/") if path.startswith("/static/") else ""
            if not re.fullmatch(r"[a-z0-9_-]+\.(js|css|svg|png)", name):
                raise HTTPError(404, "Not found.")
            target = STATIC_DIR / name
        if not target.is_file():
            raise HTTPError(404, "Not found.")
        body = target.read_bytes()
        if target.name == "index.html":
            body = _version_assets(body)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._base_headers(
            200, ctype, len(body), {"Content-Security-Policy": CSP, "Cache-Control": "no-cache"}
        )
        if self.command != "HEAD":
            self.wfile.write(body)

    # ------------------------------------------------------------ API

    def api(self, method: str, path: str, query: dict):
        if method != "GET":
            # CSRF guard: a custom header can't be sent cross-site without a CORS
            # preflight, which we never approve. SameSite=Strict cookies add a second layer.
            if self.headers.get("X-Requested-With") != "aiolineup":
                raise HTTPError(403, "Missing X-Requested-With header.")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc not in (
                urlsplit(self.base_url()).netloc,
                (self.headers.get("Host") or "").strip(),
            ):
                raise HTTPError(403, "Cross-origin request refused.")

        if path == "/login" and method == "POST":
            return self.api_login()
        if not self.app.check_session(self.cookie(SESSION_COOKIE)):
            raise HTTPError(401, "Login required.")

        routes = {
            ("POST", "/logout"): self.api_logout,
            ("GET", "/about"): lambda: self.send_json(self._about()),
            ("GET", "/overview"): self.api_overview,
            ("GET", "/channels"): lambda: self.api_channels(query),
            ("GET", "/channel"): lambda: self.api_channel(query),
            ("POST", "/selection"): self.api_selection,
            ("PUT", "/channel/number"): self.api_channel_number,
            ("PUT", "/channel/streams"): self.api_channel_streams,
            ("PUT", "/channel/edit"): self.api_channel_edit,
            ("GET", "/sources"): self.api_sources,
            ("POST", "/sources"): self.api_source_create,
            ("GET", "/timezones"): lambda: self.send_json(timezones.names()),
            ("POST", "/refresh"): self.api_refresh_all,
            ("GET", "/epg"): self.api_epg,
            ("GET", "/epg/search"): lambda: self.api_epg_search(query),
            ("PUT", "/epg/mapping"): self.api_epg_mapping,
            ("POST", "/epg/rebuild"): self.api_epg_rebuild,
            ("GET", "/settings"): self.api_settings,
            ("PUT", "/settings"): self.api_settings_update,
            ("POST", "/feed-token"): self.api_feed_token,
            ("GET", "/backup"): self.api_backup,
            ("POST", "/backup/import"): lambda: self.api_backup_import(query),
        }
        handler = routes.get((method, path))
        if handler:
            return handler()
        m = _SOURCE_ROUTE.fullmatch(path)
        if m:
            sid = int(m.group(1))
            if m.group(2) and method == "POST":
                return self.api_source_refresh(sid)
            if not m.group(2) and method == "PUT":
                return self.api_source_update(sid)
            if not m.group(2) and method == "DELETE":
                return self.api_source_delete(sid)
        raise HTTPError(404, "Not found.")

    def api_login(self):
        data = self.read_json()
        app = self.app
        browser = app.known_browser(self.cookies(LOGIN_COOKIE))
        if not app.check_login(
            str(data.get("username", "")), str(data.get("password", "")), browser
        ):
            raise HTTPError(401, "Wrong username or password.")
        flags = "HttpOnly; SameSite=Strict" + ("; Secure" if self.is_https() else "")
        cookies = [
            f"{SESSION_COOKIE}={app.make_session()}; Path=/; Max-Age={SESSION_TTL}; {flags}",
            f"{LOGIN_COOKIE}={app.make_marker(browser)}; Path=/api/login;"
            f" Max-Age={LOGIN_COOKIE_TTL}; {flags}",
        ]
        self.send_json({"ok": True}, extra={"Set-Cookie": cookies})

    def api_logout(self):
        self.send_json(
            {"ok": True},
            extra={
                "Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
            },
        )

    # ---------------- about

    def _about(self) -> dict:
        """The running version and, when there is one, the newer release."""
        latest = self.app.engine.available_update()
        return {
            "version": __version__,
            "repo_url": updates.REPO_URL,
            "update": {"version": latest, "url": updates.release_url(latest)} if latest else None,
        }

    # ---------------- overview

    def api_overview(self):
        engine = self.app.engine
        catalog = engine.catalog()
        selected = engine.selected_keys()
        sources = [
            _public_source(r, self.app.db)
            for r in self.app.db.query(
                "SELECT id, kind, name, enabled, last_success, last_error, last_attempt, use_guide,"
                " guide_last_success, guide_last_error, account, timezone"
                " FROM sources ORDER BY kind, priority, id"
            )
        ]
        for source in sources:  # Overview only warns
            source.pop("timezone", None)
            source.pop("reported_timezone", None)
        playlist = self.app.db.get_kv("playlist_stats", {}) or {}
        epg = self.app.db.get_kv("epg_stats", {}) or {}
        self.send_json(
            {
                "available": len(catalog),
                "selected": len(selected),
                "selected_available": sum(1 for k in selected if k in catalog),
                "sources": sources,
                "playlist": {
                    k: v
                    for k, v in playlist.items()
                    if k not in ("built_at", "channels", "catchup_off")
                },
                "epg": {
                    k: v
                    for k, v in epg.items()
                    if k not in ("channels", "duplicates", "outside_window", "history_cut")
                },
                "feed_warnings": feed_warnings(playlist, epg),
                "feeds": self.app.feed_urls(
                    self.base_url(), feed_tokens.current(self.app.db)["token"]
                ),
                "job": engine.current_job,
                "metadata": {"error": (self.app.db.get_kv("metadata_state") or {}).get("error")},
                "next_refresh": engine._next_scheduled(),
            }
        )

    # ---------------- channels

    def _filtered(self, f: dict) -> tuple:
        engine = self.app.engine
        catalog = engine.catalog()
        selected = engine.selection_numbers()  # key -> channel number
        coverage = self.app.db.get_kv("epg_coverage", {}) or {}
        terms = m3u.fold(str(f.get("q") or "")).split()
        source = str(f.get("source") or "")
        category = str(f.get("category") or "")
        country = str(f.get("country") or "").upper()
        language = str(f.get("language") or "").lower()
        status = str(f.get("status") or "all")
        epg = str(f.get("epg") or "")
        items = list(catalog.values())
        if status == "selected":
            # Selected channels currently missing upstream have a name and nothing else, so
            # only the search terms can match them; any other filter leaves them out.
            other_filters = source or category or country or language or epg
            missing = []
            if not other_filters:
                own = {
                    r["channel_key"]: r["name"]
                    for r in self.app.db.query("SELECT channel_key, name FROM channel_edits")
                    if r["name"]
                }
                for r in self.app.db.query("SELECT channel_key, name, number FROM selections"):
                    key = r["channel_key"]
                    names = m3u.fold(f"{r['name']} {own.get(key, '')}")
                    if key not in catalog and all(t in names for t in terms):
                        name = own.get(key) or r["name"]
                        missing.append({"key": key, "name": name, "number": r["number"]})
            items = [c for c in items if c.key in selected]
        else:
            missing = []
        out = []
        for ch in items:
            if terms and not all(t in ch.search for t in terms):
                continue
            if source and (not source.isdigit() or int(source) not in ch.sources):
                continue
            if category and category not in ch.shown_categories:
                continue
            if country and country not in ch.countries:
                continue
            if language and language not in ch.languages:
                continue
            if status == "unselected" and ch.key in selected:
                continue
            if epg == "yes" and ch.key not in coverage:
                continue
            if epg == "no" and ch.key in coverage:
                continue
            out.append(ch)
        out.sort(key=lambda c: (m3u.fold(c.feed_name), c.key))
        missing.sort(key=lambda r: (m3u.fold(r["name"]), r["key"]))
        if f.get("sort") == "number":  # selected channels first, by number; then by name
            out.sort(key=lambda c: (c.key not in selected, selected.get(c.key, 0)))
            missing.sort(key=lambda r: r["number"])
        return out, missing, selected, coverage

    def api_channels(self, q: dict):
        items, missing, selected, coverage = self._filtered(q)
        try:
            offset = max(0, int(q.get("offset", 0)))
            limit = min(500, max(1, int(q.get("limit", 100))))
        except ValueError:
            raise HTTPError(400, "Bad paging parameters.") from None
        catalog = self.app.engine.catalog()
        facets = {"categories": {}, "countries": {}, "languages": {}}
        for ch in catalog.values():
            for name, values in (
                ("categories", ch.shown_categories),
                ("countries", ch.countries),
                ("languages", ch.languages),
            ):
                for v in values:
                    facets[name][v] = facets[name].get(v, 0) + 1
        page = items[offset : offset + limit]
        self.send_json(
            {
                "total": len(items),
                "offset": offset,
                "available": len(catalog),
                "selected": len(selected),
                "job": self.app.engine.current_job,
                "missing": missing if offset == 0 else [],
                "items": [
                    {
                        "key": c.key,
                        "number": selected.get(c.key),  # None while not selected
                        "name": c.feed_name,  # what the feeds call it
                        "tvg_id": c.tvg_id,
                        "logo": c.feed_logo,
                        "source_logo": c.logo,
                        "categories": c.shown_categories,
                        "source_categories": c.categories,
                        "category_edited": bool(c.own_categories),
                        "countries": c.countries,
                        "languages": c.languages,
                        "streams": c.streams,
                        "selected": c.key in selected,
                        "epg": coverage.get(c.key),
                    }
                    for c in page
                ],
                "facets": {
                    k: sorted(v.items(), key=lambda kv: (-kv[1], kv[0])) for k, v in facets.items()
                },
            }
        )

    def api_channel(self, q: dict):
        key = q.get("key") or ""
        engine = self.app.engine
        number = engine.selection_numbers().get(key)
        # The feed's streams for this channel in feed order, switched-off ones included;
        # `sig` is what PUT /api/channel/streams takes back. AIOStreams keeps one stream per
        # URL (the first), so `url_repeat` marks one whose URL an earlier on stream has.
        prefs = engine.stream_prefs([key]).get(key, {})
        feed_streams = []
        urls: set[str] = set()
        for sig, row, on in engine.channel_streams(key, prefs):
            url = row["url"].strip().split("|", 1)[0]
            # An xtream stream is named by its id: its address would hold the login.
            xtream_id = url.rpartition("/")[2] if row["kind"] == "xtream" else None
            feed_streams.append(
                {
                    "sig": sig,
                    "source": row["source"],
                    "url": None if xtream_id else row["url"],
                    "stream_id": xtream_id,
                    "directives": json.loads(row["directives"]),
                    "on": on,
                    "url_repeat": url in urls,
                    "catchup_days": engine.stream_days(row),
                }
            )
            if on:
                urls.add(url)
        self.send_json(
            {
                "key": key,
                "number": number,
                **self._shown(key),
                "feed_streams": feed_streams,
                "streams_edited": bool(prefs),
            }
        )

    def api_selection(self):
        data = self.read_json()
        engine = self.app.engine
        if "filter" in data:
            if not isinstance(data["filter"], dict) or data.get("action") not in (
                "select",
                "deselect",
            ):
                raise HTTPError(400, "Bulk selection needs filter and action.")
            items, missing, _, _ = self._filtered(data["filter"])
            keys = [c.key for c in items]
            if data["action"] == "deselect":
                keys += [r["key"] for r in missing]
            if len(keys) > BULK_LIMIT:
                raise HTTPError(
                    400,
                    f"Refusing to change more than {BULK_LIMIT} channels at once; narrow the filter.",
                )
            select, deselect = (keys, []) if data["action"] == "select" else ([], keys)
        else:
            select = [] if data.get("select") is None else data.get("select")
            deselect = [] if data.get("deselect") is None else data.get("deselect")
            if not isinstance(select, list) or not isinstance(deselect, list):
                raise HTTPError(400, "Select and deselect must be lists.")
            select = [str(k) for k in select][:BULK_LIMIT]
            deselect = [str(k) for k in deselect][:BULK_LIMIT]
        changed = engine.set_selection(select, deselect)
        self.send_json({"changed": changed, "selected": len(engine.selected_keys())})

    def api_channel_number(self):
        data = self.read_json()
        key = str(data.get("key") or "")
        number = data.get("number")
        if type(number) is not int or not 1 <= number <= MAX_NUMBER:
            raise HTTPError(400, f"Number must be a whole number from 1 to {MAX_NUMBER}.")
        try:
            self.app.engine.set_number(key, number)
        except KeyError:
            raise HTTPError(404, "Channel is not selected.") from None
        except ValueError as exc:
            raise HTTPError(409, str(exc)) from None
        self.send_json({"ok": True, "number": number})

    def api_channel_streams(self):
        data = self.read_json()
        key = str(data.get("key") or "")
        if "streams" not in data:  # an absent field must not reset saved choices
            raise HTTPError(400, "Streams are required (a list, or null for source order).")
        raw = data["streams"]
        choices = None
        if raw is not None:
            if not isinstance(raw, list):
                raise HTTPError(400, "Streams must be a list.")
            if len(raw) > BULK_LIMIT:
                raise HTTPError(400, f"At most {BULK_LIMIT} streams.")
            choices = []
            for item in raw:
                if not (
                    isinstance(item, dict)
                    and isinstance(item.get("sig"), str)
                    and isinstance(item.get("on"), bool)
                ):
                    raise HTTPError(400, "Each stream needs sig (text) and on (true or false).")
                choices.append((item["sig"], item["on"]))
        try:
            self.app.engine.set_streams(key, choices)
        except KeyError:
            raise HTTPError(404, "Channel is not selected.") from None
        except ValueError as exc:
            raise HTTPError(400, str(exc)) from None
        self.send_json({"ok": True, "streams_edited": bool(choices)})

    def api_channel_edit(self):
        """Own name, logo and/or categories in one write; a field left out is kept, "" or
        null resets it."""
        data = self.read_json()
        key = str(data.get("key") or "")
        fields = {}
        if "name" in data:
            fields["name"] = self._rule(rules.edit_name, data["name"])
        if "logo" in data:
            logo = data["logo"]
            own = self.app.db.one("SELECT logo FROM channel_edits WHERE channel_key = ?", (key,))
            # a saved http logo keeps working: only a changed value must be https
            if own and own["logo"] and logo == own["logo"]:
                fields["logo"] = logo
            else:
                fields["logo"] = self._rule(rules.edit_logo, logo)
        if "categories" in data:
            cats = data["categories"]
            fields["categories"] = None if cats is None else self._rule(rules.categories, cats)
        if not fields:
            raise HTTPError(400, "Send name, logo, categories or any of them.")
        try:
            stored = self.app.engine.set_edit(key, **fields)
        except KeyError:
            raise HTTPError(404, "Unknown channel.") from None
        except ValueError as e:
            raise HTTPError(400, str(e)) from None
        shown = self._shown(key)
        out = {k: shown[k] for k in ("name", "name_edited", "logo", "logo_edited")}
        if "categories" in fields:
            ch = self.app.engine.catalog().get(key)
            cats = stored["categories"]
            if ch is None:  # a refresh dropped the channel after the save
                out["categories"] = cats or []
                out["source_categories"] = []
            else:
                out["categories"] = ch.shown_categories
                out["source_categories"] = ch.categories
            out["category_edited"] = cats is not None
        self.send_json({"ok": True, **out})

    def _shown(self, key: str) -> dict:
        """A channel's name and logo as the feeds give them, with the source values. A selected
        channel missing upstream shows its own name, else the name stored when selected."""
        ch = self.app.engine.catalog().get(key)
        edit = self.app.db.one("SELECT name, logo FROM channel_edits WHERE channel_key = ?", (key,))
        own_name, own_logo = (edit["name"], edit["logo"]) if edit else (None, None)
        if ch is not None:
            source_name, source_logo = ch.name, ch.logo
        else:
            sel = self.app.db.one("SELECT name FROM selections WHERE channel_key = ?", (key,))
            source_name, source_logo = (sel["name"] if sel else None), None
        return {
            "name": own_name or source_name,
            "source_name": source_name,
            "name_edited": own_name is not None,
            "logo": own_logo or source_logo,
            "source_logo": source_logo,
            "logo_edited": own_logo is not None,
        }

    # ---------------- sources

    def api_sources(self):
        rows = self.app.db.query(
            # Never the password: only whether there is one.
            "SELECT id, kind, name, url, enabled, priority, last_attempt, last_success, last_error,"
            " item_count, size_bytes, username, password IS NOT NULL AS has_password, use_guide,"
            " account, guide_last_attempt, guide_last_success, guide_last_error, guide_item_count,"
            " guide_size_bytes, timezone"
            " FROM sources ORDER BY kind, priority, id"
        )
        pending = set(self.app.engine.pending()["refresh"])
        # Selected channels each enabled source feeds: a playlist or provider that has a
        # stream for the channel, the one guide the last EPG build took its programmes from.
        # An xtream source is both, so the two are counted apart.
        listed = {
            r["source_id"]: r["n"]
            for r in self.app.db.query(
                """SELECT s.source_id, COUNT(DISTINCT s.channel_key) AS n
                   FROM streams s JOIN selections sel ON sel.channel_key = s.channel_key
                   GROUP BY s.source_id"""
            )
        }
        selected = self.app.engine.selected_keys()
        guided: dict[int, int] = {}
        for key, cov in (self.app.db.get_kv("epg_coverage", {}) or {}).items():
            if key in selected:
                guided[cov["source_id"]] = guided.get(cov["source_id"], 0) + 1
        out = []
        for r in rows:
            d = _public_source(r, self.app.db)
            d["has_password"] = bool(r["has_password"])
            d["use_guide"] = bool(r["use_guide"])
            d["pending"] = r["id"] in pending
            used = guided if r["kind"] == "xmltv" else listed
            d["channels_used"] = used.get(r["id"], 0) if r["enabled"] else None
            d["guide_used"] = guided.get(r["id"], 0) if r["enabled"] and r["use_guide"] else None
            out.append(d)
        self.send_json({"sources": out, "job": self.app.engine.current_job})

    @staticmethod
    def _rule(rule, *args):
        """Run one of the shared input rules; a refusal is a 400 with its message."""
        try:
            return rule(*args)
        except ValueError as exc:
            raise HTTPError(400, str(exc)) from None

    def api_source_create(self):
        fields = self._rule(rules.source_fields, self.read_json(), False)
        fields["created_at"] = time.time()
        with self.app.db.conn() as c:
            cur = c.execute(
                f"INSERT INTO sources ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                tuple(fields.values()),
            )
        self.app.engine.request_refresh([cur.lastrowid])
        self.send_json({"id": cur.lastrowid}, 201)

    def api_source_update(self, sid: int):
        data = self.read_json()
        engine = self.app.engine
        # Read and write in one transaction: what changed decides what is thrown away.
        with self.app.db.conn() as c:
            src = c.execute("SELECT * FROM sources WHERE id = ?", (sid,)).fetchone()
            if not src:
                raise HTTPError(404, "Source not found.")
            if data.get("kind", src["kind"]) != src["kind"]:
                raise HTTPError(400, "A source's kind cannot be changed; add a new source instead.")
            fields = self._rule(rules.source_fields, data, True, src["kind"])
            # Any of these makes a running refresh of the source stale (Engine._origin).
            origin = ("url", "username", "password", "use_guide")
            origin_changed = any(k in fields and fields[k] != src[k] for k in origin)
            guide_off = src["use_guide"] and fields.get("use_guide") == 0
            if origin_changed:
                fields |= dict.fromkeys(
                    ("etag", "last_modified", "guide_etag", "guide_last_modified")
                )
            if guide_off:
                c.execute("DELETE FROM epg_channels WHERE source_id = ?", (sid,))
                c.execute("DELETE FROM epg_schedule WHERE source_id = ?", (sid,))
                fields |= dict.fromkeys(
                    ("fragment_key", "guide_last_attempt", "guide_last_success", "guide_last_error")
                )
                fields |= {"guide_item_count": 0, "guide_size_bytes": 0}
            if fields:
                cols = ", ".join(f"{k} = ?" for k in fields)
                c.execute(f"UPDATE sources SET {cols} WHERE id = ?", (*fields.values(), sid))
        if not fields:  # answered here, not above: the write lock must not wait for a client
            return self.send_json({"ok": True})
        if guide_off:
            for path in (engine.raw_path(sid), engine.fragment_path(sid)):
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:  # the worker tries again after the refresh queued below
                    log.warning(
                        "could not remove a guide file for source %d: %s", sid, failure_reason(exc)
                    )
        engine.invalidate_catalog()
        if origin_changed or fields.get("enabled") == 1:
            engine.request_refresh([sid])
        engine.request_playlist()
        engine.request_epg()
        self.send_json({"ok": True})

    def api_source_delete(self, sid: int):
        with self.app.db.conn() as c:
            deleted = c.execute("DELETE FROM sources WHERE id = ?", (sid,)).rowcount
        if not deleted:
            raise HTTPError(404, "Source not found.")
        engine = self.app.engine
        engine.raw_path(sid).unlink(missing_ok=True)
        engine.fragment_path(sid).unlink(missing_ok=True)
        engine.invalidate_catalog()
        engine.request_playlist()
        engine.request_epg()
        self.send_json({"ok": True})

    def api_source_refresh(self, sid: int):
        if not self.app.db.one("SELECT 1 FROM sources WHERE id = ?", (sid,)):
            raise HTTPError(404, "Source not found.")
        self.app.engine.request_refresh([sid])
        self.send_json({"ok": True}, 202)

    def api_refresh_all(self):
        self.app.engine.request_refresh(None)
        self.send_json({"ok": True}, 202)

    # ---------------- EPG

    def api_epg(self):
        engine = self.app.engine
        catalog = engine.catalog()
        coverage = self.app.db.get_kv("epg_coverage", {}) or {}
        mapping_rows = self.app.db.query("SELECT * FROM epg_mappings")
        mappings = {r["channel_key"]: r["epg_id"] for r in mapping_rows}
        mapping_sources = {r["channel_key"]: r["source_id"] for r in mapping_rows}
        # Both kinds, whatever the guide switch says: a mapping outlives it.
        catchup = self.app.db.get_kv("catchup", {}) or {}  # as the built playlist has it
        sources = {
            r["id"]: r["name"]
            for r in self.app.db.query(
                "SELECT id, name FROM sources WHERE kind IN ('xmltv', 'xtream')"
            )
        }
        guide_sources = engine.guide_source_status()
        rows = []
        selections = self.app.db.query(
            "SELECT channel_key, name, number FROM selections ORDER BY added_at, channel_key"
        )
        own = {
            r["channel_key"]: r["name"]
            for r in self.app.db.query("SELECT channel_key, name FROM channel_edits")
            if r["name"]
        }
        missing = [
            catalog[r["channel_key"]]
            for r in selections
            if r["channel_key"] in catalog
            and r["channel_key"] not in coverage
            and mappings.get(r["channel_key"]) != ""
        ]
        diagnosis = engine.diagnose(missing, mappings)
        export_ids = engine.exported_ids(catalog, [r["channel_key"] for r in selections])
        for r in selections:
            ch = catalog.get(r["channel_key"])
            cov = coverage.get(r["channel_key"])
            rows.append(
                {
                    "key": r["channel_key"],
                    "number": r["number"],
                    "name": ch.feed_name if ch else own.get(r["channel_key"]) or r["name"],
                    "tvg_id": ch.tvg_id if ch else "",
                    "out_id": export_ids[r["channel_key"]] if ch else "",
                    "available": ch is not None,
                    "catchup": catchup.get(r["channel_key"], 0) if ch else 0,
                    "mapping": mappings.get(r["channel_key"]),
                    "mapping_source": sources.get(mapping_sources.get(r["channel_key"])),
                    "coverage": {**cov, "source": sources.get(cov["source_id"], "?")}
                    if cov
                    else None,
                    "diagnosis": diagnosis.get(r["channel_key"]),
                }
            )
        rows.sort(key=lambda x: (x["coverage"] is not None, m3u.fold(x["name"])))
        engine.now_playing(
            [r["coverage"] for r in rows if r["coverage"]]
            + [s for r in rows if r["diagnosis"] for s in r["diagnosis"]["suggestions"]]
        )
        stats = self.app.db.get_kv("epg_stats", {}) or {}
        self.send_json(
            {
                "channels": rows,
                "stats": {
                    k: v
                    for k, v in stats.items()
                    if k not in ("channels", "duplicates", "outside_window", "history_cut")
                },
                "has_sources": bool(guide_sources),
                "guide_sources": guide_sources,
                "feed_warnings": feed_warnings(
                    self.app.db.get_kv("playlist_stats", {}) or {},
                    stats,
                ),
                "job": engine.current_job,
                "epg_pending": engine.epg_pending(),
            }
        )

    def api_epg_search(self, q: dict):
        term = xmltv.norm_id(m3u.fold(str(q.get("q") or "")))
        if len(re.sub(r"[\W_]+", "", term)) < 2:
            return self.send_json({"results": []})

        def like(value: str) -> str:
            return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

        compact = like(re.sub(r"[\s\-_.]+", "", term))
        rows = self.app.db.query(
            f"""SELECT e.epg_id, e.display_name, e.programmes, s.name AS source, e.source_id
               FROM epg_channels e JOIN sources s ON s.id = e.source_id
               WHERE s.enabled = 1 AND {IS_GUIDE} AND (
                     e.epg_id_lc LIKE ?1 ESCAPE '\\' OR fold(e.display_name) LIKE ?1 ESCAPE '\\'
                  OR replace(e.epg_id_lc, '.', '') LIKE ?2 ESCAPE '\\'
                  OR replace(replace(fold(e.display_name), ' ', ''), '-', '') LIKE ?2 ESCAPE '\\')
               ORDER BY e.programmes = 0, s.priority, e.display_name LIMIT 50""",
            (like(term), compact),
        )
        results = [dict(r) for r in rows]
        self.app.engine.now_playing(results)
        self.send_json({"results": results})

    def api_epg_mapping(self):
        data = self.read_json()
        key = str(data.get("key") or "")
        epg_id = data.get("epg_id")
        source_id = data.get("source_id")
        with self.app.db.conn() as c:
            if not c.execute("SELECT 1 FROM selections WHERE channel_key = ?", (key,)).fetchone():
                raise HTTPError(404, "Channel is not selected.")
            if source_id is not None:
                if (
                    type(source_id) is not int
                    or not c.execute(
                        f"SELECT 1 FROM sources WHERE id = ? AND {IS_GUIDE}", (source_id,)
                    ).fetchone()
                ):
                    raise HTTPError(400, "Unknown guide source.")
            if epg_id is None:
                c.execute("DELETE FROM epg_mappings WHERE channel_key = ?", (key,))
            else:
                epg_id = self._rule(rules.epg_id, epg_id)
                c.execute(
                    "INSERT INTO epg_mappings (channel_key, epg_id, source_id) VALUES (?, ?, ?)"
                    " ON CONFLICT(channel_key) DO UPDATE SET epg_id = excluded.epg_id,"
                    " source_id = excluded.source_id",
                    (key, epg_id, source_id if epg_id else None),
                )
        self.app.engine.request_epg(delay=5)
        self.send_json({"ok": True})

    def api_epg_rebuild(self):
        self.app.engine.request_epg(force_scan=True)
        self.send_json({"ok": True}, 202)

    # ---------------- settings

    def api_settings(self):
        cfg = self.app.cfg
        token = feed_tokens.current(self.app.db)
        self.send_json(
            {
                "settings": self.app.db.settings(),
                "feed_token": {"id": token["id"], "created_at": token["created_at"]},
                "job": self.app.engine.current_job,
                "about": self._about(),
                "env": {
                    "refresh_seconds": cfg.refresh_seconds,
                    "request_timeout": cfg.request_timeout,
                    "m3u_max_mb": cfg.m3u_max_bytes // 2**20,
                    "epg_max_download_mb": cfg.epg_max_download_bytes // 2**20,
                    "epg_max_decompressed_mb": cfg.epg_max_decompressed_bytes // 2**20,
                    "allow_private_sources": cfg.allow_private_sources,
                    "update_check": cfg.update_check,
                    "public_url": cfg.public_url,
                    "admin_user": cfg.admin_user,
                },
            }
        )

    def api_settings_update(self):
        data = self.read_json()
        engine = self.app.engine
        disable_languages = False
        fetch_languages = False
        # Read, merge and write in one transaction, so concurrent updates keep each other.
        with self.app.db.conn() as c:
            current = self.app.db.settings()
            new = dict(current)
            for key, value in data.items():
                new[key] = self._rule(rules.setting, key, value)
            self.app.db.set_kv("settings", new)
            if (
                new["enrich_languages"] != current["enrich_languages"]
                or new["metadata_url"] != current["metadata_url"]
            ):
                if not new["enrich_languages"]:
                    c.execute("DELETE FROM meta_languages")
                    engine.clear_metadata_error()
                    disable_languages = True
                else:
                    fetch_languages = True
        if (new["epg_days"], new["epg_past_hours"]) != (
            current["epg_days"],
            current["epg_past_hours"],
        ):
            engine.request_epg()
        if disable_languages:
            engine.invalidate_catalog()
            engine.request_playlist()
        elif fetch_languages:
            engine.request_metadata()
        self.send_json({"settings": new})

    # ---------------- feed token

    def api_feed_token(self):
        """Replace the feed token named by the id and created_at that GET /settings gave."""
        data = self.read_json()
        app = self.app
        token = feed_tokens.replace(app.db, app.cfg, data.get("id"), data.get("created_at"))
        if token is None:
            raise HTTPError(409, "The feed links were already replaced. Reload the page.")
        self.send_json({"feeds": app.feed_urls(self.base_url(), token)})

    # ---------------- backup

    def api_backup(self):
        # Rows go to an anonymous temp file (never a named one holding secrets), so the
        # response has a Content-Length and memory stays flat.
        with tempfile.TemporaryFile() as fh:
            backup.export(self.app.db, fh)
            size = fh.tell()
            if size > backup.MAX_BYTES:  # a file no import accepts is no backup
                raise HTTPError(
                    413,
                    f"The backup is {size / 2**20:.1f} MiB, over the "
                    f"{backup.MAX_BYTES // 2**20} MiB an import accepts, so it was not downloaded.",
                )
            fh.seek(0)
            name = time.strftime("aiolineup-backup-%Y-%m-%d.json", time.gmtime())
            self._base_headers(
                200,
                "application/json",
                size,
                {
                    "Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{name}"',
                },
            )
            if self.command != "HEAD":
                shutil.copyfileobj(fh, self.wfile)

    def api_backup_import(self, query: dict):
        """The file as the request body. ?check=1 validates it and returns the summary only."""
        doc = self.read_json(backup.MAX_BYTES)
        try:
            parsed = backup.check(doc)
        except backup.BackupError as exc:
            raise HTTPError(400, str(exc)) from None
        del doc
        summary = parsed.summary()
        if query.get("check") == "1":
            return self.send_json(summary)
        try:
            refreshing = backup.apply(self.app.engine, parsed)
        except Busy:
            raise HTTPError(409, "A refresh is running; try again when it finishes.") from None
        log.info("backup imported: %s", summary["counts"])  # counts only, never contents
        self.send_json({"ok": True, **summary, "refreshing": refreshing})


def serve(cfg: Config, engine: Engine) -> Server:
    return Server((cfg.host, cfg.port), App(cfg, engine))
