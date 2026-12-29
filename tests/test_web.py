import contextlib
import dataclasses
import errno
import http.client
import io
import json
import logging
import re
import socket
import ssl
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from urllib.parse import quote

from aiolineup import engine as engine_mod
from aiolineup import m3u, web
from aiolineup.web import serve
from tests.helpers import TempEnv


class WebCase(unittest.TestCase):
    env_extra: dict = {}

    @classmethod
    def setUpClass(cls):
        cls.env = TempEnv(PORT="0", HOST="127.0.0.1", **cls.env_extra)
        cls.env.engine.build_playlist()
        cls.env.engine.build_epg()
        cls.env.engine.current_job = (
            None  # build_epg leaves its label; the worker normally clears it
        )
        cls.server = serve(cls.env.cfg, cls.env.engine)
        cls.port = cls.server.socket.getsockname()[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.log_stream = io.StringIO()
        handler = logging.StreamHandler(cls.log_stream)
        logging.getLogger("aiolineup.http").addHandler(handler)
        logging.getLogger("aiolineup.http").setLevel(logging.INFO)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.env.close()

    def request(self, method, path, body=None, headers=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
            body = json.dumps(body)
        if cookie:
            hdrs["Cookie"] = cookie
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def login(self):
        resp, _ = self.request(
            "POST",
            "/api/login",
            {"username": "admin", "password": "correct-horse"},
            {"X-Requested-With": "aiolineup"},
        )
        self.assertEqual(resp.status, 200)
        cookies = resp.headers.get_all("Set-Cookie")
        for cookie in cookies:
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)
        return next(c for c in cookies if c.startswith(web.SESSION_COOKIE + "=")).split(";")[0]


class WebTests(WebCase):
    def test_health(self):
        resp, data = self.request("GET", "/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(data)["status"], "ok")

    def test_api_requires_login(self):
        for method, path in (
            ("GET", "/api/overview"),
            ("GET", "/api/channels"),
            ("GET", "/api/settings"),
        ):
            resp, _ = self.request(method, path)
            self.assertEqual(resp.status, 401, path)

    def test_about(self):
        self.assertEqual(self.request("GET", "/api/about")[0].status, 401)
        cookie = self.login()
        _, data = self.request("GET", "/api/about", cookie=cookie)
        about = json.loads(data)
        self.assertEqual(about["version"], web.__version__)
        self.assertIsNone(about["update"])
        with mock.patch.object(self.env.engine, "available_update", return_value="99.0.0"):
            _, data = self.request("GET", "/api/about", cookie=cookie)
        self.assertEqual(
            json.loads(data)["update"],
            {"version": "99.0.0", "url": f"{about['repo_url']}/releases/tag/v99.0.0"},
        )

    def test_wrong_password(self):
        resp, _ = self.request(
            "POST",
            "/api/login",
            {"username": "admin", "password": "nope"},
            {"X-Requested-With": "aiolineup"},
        )
        self.assertEqual(resp.status, 401)

    def test_wrong_username_with_right_password(self):
        resp, _ = self.request(
            "POST",
            "/api/login",
            {"username": "root", "password": "correct-horse"},
            {"X-Requested-With": "aiolineup"},
        )
        self.assertEqual(resp.status, 401)

    def test_expired_session_rejected(self):
        issued = time.time() - web.SESSION_TTL - 60
        with mock.patch.object(web.time, "time", return_value=issued):
            token = self.server.app.make_session()  # validly signed, expired a minute ago
        cookie = f"{web.SESSION_COOKIE}={token}"
        resp, _ = self.request("GET", "/api/overview", cookie=cookie)
        self.assertEqual(resp.status, 401)

    def test_logout_clears_the_cookie(self):
        resp, _ = self.request(
            "POST", "/api/logout", {}, {"X-Requested-With": "aiolineup"}, self.login()
        )
        self.assertEqual(resp.status, 200)
        cookie = resp.getheader("Set-Cookie")
        self.assertTrue(cookie.startswith(f"{web.SESSION_COOKIE}=;"), cookie)
        self.assertIn("Max-Age=0", cookie)

    def test_cookie_is_secure_only_behind_https(self):
        # (SECURE_COOKIES, X-Forwarded-Proto, flag). None leaves the header to decide.
        for override, proto, secure in (
            (None, "https", True),
            (None, "http", False),
            (None, None, False),
            (True, "http", True),
            (False, "https", False),
        ):
            headers = {"X-Requested-With": "aiolineup"}
            if proto:
                headers["X-Forwarded-Proto"] = proto
            # Set explicitly, so a SECURE_COOKIES in the shell cannot change the result.
            cfg = dataclasses.replace(self.env.cfg, secure_cookies=override)
            with mock.patch.object(self.server.app, "cfg", cfg):
                resp, _ = self.request(
                    "POST",
                    "/api/login",
                    {"username": "admin", "password": "correct-horse"},
                    headers,
                )
            cookies = resp.headers.get_all("Set-Cookie")
            self.assertEqual(len(cookies), 2)
            for cookie in cookies:
                self.assertEqual("Secure" in cookie.split("; "), secure, (override, proto))

    def test_password_change_ends_existing_sessions(self):
        token = self.server.app.make_session()
        same = web.App(self.env.cfg, self.env.engine)  # a restart keeps the session
        self.assertTrue(same.check_session(token))
        cfg = dataclasses.replace(self.env.cfg, admin_password="another-password")
        self.assertFalse(web.App(cfg, self.env.engine).check_session(token))

    def test_forged_cookie_rejected(self):
        resp, _ = self.request("GET", "/api/overview", cookie="aiolineup_session=9999999999.AAAA")
        self.assertEqual(resp.status, 401)

    def test_malformed_session_cookies_are_refused(self):
        sig = "A" * 43
        for value in ("", ".", f"\xb2.{sig}", f"{'9' * 5000}.{sig}", f"9999999999.{sig[1:]}\xe9"):
            cookie = f"{web.SESSION_COOKIE}={value}"
            resp, _ = self.request("GET", "/api/overview", cookie=cookie)
            self.assertEqual(resp.status, 401, value[:20])

    def test_deeply_nested_json_is_refused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        headers = {"X-Requested-With": "aiolineup", "Content-Type": "application/json"}
        conn.request("POST", "/api/login", body=b"[" * 200_000, headers=headers)
        self.assertEqual(conn.getresponse().status, 400)

    def test_csrf_protection(self):
        cookie = self.login()
        resp, _ = self.request("POST", "/api/refresh", {}, cookie=cookie)
        self.assertEqual(resp.status, 403)
        resp, _ = self.request(
            "POST",
            "/api/refresh",
            {},
            {"X-Requested-With": "aiolineup", "Origin": "https://evil.example"},
            cookie,
        )
        self.assertEqual(resp.status, 403)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/api/refresh",
            body="a=b",
            headers={
                "Cookie": cookie,
                "X-Requested-With": "aiolineup",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 202)  # refresh takes no body; header check is what matters
        resp, _ = self.request(
            "POST",
            "/api/sources",
            {"kind": "m3u", "name": "x", "url": "https://x/y"},
            {"X-Requested-With": "aiolineup", "Content-Type": "text/plain"},
            cookie,
        )
        self.assertEqual(resp.status, 415)

    def test_authenticated_api(self):
        cookie = self.login()
        h = {"X-Requested-With": "aiolineup"}
        resp, data = self.request("GET", "/api/overview", cookie=cookie)
        self.assertEqual(resp.status, 200)
        self.assertIn(
            "/feed/feedtoken_0123456789/playlist.m3u", json.loads(data)["feeds"]["playlist"]
        )
        resp, data = self.request("GET", "/api/channels?q=anything&limit=5", cookie=cookie)
        self.assertEqual(json.loads(data)["total"], 0)
        # Input validation
        for bad in (
            {"kind": "m3u", "name": "x", "url": "file:///etc/passwd"},
            {"kind": "m3u", "name": "x", "url": "https://user:pw@host/x"},
            {"kind": "bogus", "name": "x", "url": "https://host/x"},
            {"kind": "m3u", "name": "", "url": "https://host/x"},
        ):
            resp, _ = self.request("POST", "/api/sources", bad, h, cookie)
            self.assertEqual(resp.status, 400, bad)
        resp, _ = self.request("PUT", "/api/settings", {"bogus": 1}, h, cookie)
        self.assertEqual(resp.status, 400)
        resp, data = self.request("PUT", "/api/settings", {"epg_days": 3}, h, cookie)
        self.assertEqual(json.loads(data)["settings"]["epg_days"], 3)
        resp, data = self.request("GET", "/api/settings", cookie=cookie)  # stored, not just echoed
        self.assertEqual(json.loads(data)["settings"]["epg_days"], 3)

    def test_epg_search_ignores_accents_and_reports_sources(self):
        db = self.env.db
        with db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, priority, created_at) VALUES (90, 'xmltv', 'CZ', 'https://g/cz', 5, 0)"
            )
            c.execute(
                "INSERT INTO epg_channels (source_id, epg_id, epg_id_lc, display_name, programmes)"
                " VALUES (90, 'ČT1.cz', 'ct1.cz', 'CZ - ČT1', 12)"
            )
        try:
            cookie = self.login()
            for q in ("ct1", "ČT1", "CZ - CT1", "čt"):
                resp, data = self.request(
                    "GET",
                    f"/api/epg/search?q={__import__('urllib.parse').parse.quote(q)}",
                    cookie=cookie,
                )
                self.assertEqual([r["epg_id"] for r in json.loads(data)["results"]], ["ČT1.cz"], q)
            self.assertEqual(json.loads(data)["results"][0]["source_id"], 90)
            self.assertIsNone(json.loads(data)["results"][0]["now"])
            resp, data = self.request("GET", "/api/epg", cookie=cookie)
            status = {s["name"]: s for s in json.loads(data)["guide_sources"]}
            self.assertEqual((status["CZ"]["enabled"], status["CZ"]["cached"]), (True, False))

            # A mapping remembers the guide it was picked from.
            h = {"X-Requested-With": "aiolineup"}
            key = "id:ct1.cz"
            with db.conn() as c:
                c.execute("INSERT INTO selections VALUES (?, 'ČT1', 0, 1)", (key,))
            for bad in (999, "90", True):
                body = {"key": key, "epg_id": "ČT1.cz", "source_id": bad}
                resp, _ = self.request("PUT", "/api/epg/mapping", body, h, cookie)
                self.assertEqual(resp.status, 400, bad)
            body = {"key": key, "epg_id": "ČT1.cz", "source_id": 90}
            resp, _ = self.request("PUT", "/api/epg/mapping", body, h, cookie)
            self.assertEqual(resp.status, 200)
            rows = json.loads(self.request("GET", "/api/epg", cookie=cookie)[1])["channels"]
            row = next(r for r in rows if r["key"] == key)
            self.assertEqual((row["mapping"], row["mapping_source"]), ("ČT1.cz", "CZ"))
            # null returns the channel to automatic matching.
            resp, _ = self.request(
                "PUT", "/api/epg/mapping", {"key": key, "epg_id": None}, h, cookie
            )
            self.assertEqual(resp.status, 200)
            rows = json.loads(self.request("GET", "/api/epg", cookie=cookie)[1])["channels"]
            row = next(r for r in rows if r["key"] == key)
            self.assertIsNone(row["mapping"])
            self.assertIsNone(db.one("SELECT 1 FROM epg_mappings WHERE channel_key = ?", (key,)))
        finally:
            with db.conn() as c:
                c.execute("DELETE FROM sources WHERE id = 90")
                c.execute("DELETE FROM epg_mappings WHERE channel_key = 'id:ct1.cz'")
                c.execute("DELETE FROM selections WHERE channel_key = 'id:ct1.cz'")

    def test_sources_report_selected_channels_in_use(self):
        db = self.env.db
        coverage = db.get_kv("epg_coverage", {})
        with db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, enabled, created_at) VALUES"
                " (91, 'm3u', 'A', 'https://p/a', 1, 0), (92, 'm3u', 'B', 'https://p/b', 0, 0),"
                " (93, 'xmltv', 'G', 'https://g/g', 1, 0)"
            )
            for sid, pos, key in ((91, 0, "id:u1"), (91, 1, "id:u1"), (91, 2, "id:u2"),
                                  (91, 3, "id:other"), (92, 0, "id:u1")):  # fmt: skip
                c.execute(
                    "INSERT INTO streams VALUES (?, ?, ?, 't', 'https://s/x', '-1', '{}', '[]')",
                    (sid, pos, key),
                )
            c.execute("INSERT INTO selections VALUES ('id:u1', 'U1', 0, 1), ('id:u2', 'U2', 0, 2)")
        # A stale coverage entry for a channel no longer selected is not counted.
        db.set_kv(
            "epg_coverage",
            {
                "id:u1": {"source_id": 93, "epg_id": "U1"},
                "id:gone": {"source_id": 93, "epg_id": "X"},
            },
        )
        try:
            cookie = self.login()
            data = json.loads(self.request("GET", "/api/sources", cookie=cookie)[1])
            used = {s["id"]: s["channels_used"] for s in data["sources"]}
            self.assertEqual((used[91], used[92], used[93]), (2, None, 1))
        finally:
            db.set_kv("epg_coverage", coverage)
            with db.conn() as c:
                c.execute("DELETE FROM sources WHERE id IN (91, 92, 93)")
                c.execute("DELETE FROM selections WHERE channel_key IN ('id:u1', 'id:u2')")

    def test_feeds_need_token_and_are_redacted_in_logs(self):
        resp, _ = self.request("GET", "/feed/wrong-token-0000000/playlist.m3u")
        self.assertEqual(resp.status, 404)
        resp, data = self.request("GET", "/feed/feedtoken_0123456789/playlist.m3u")
        self.assertEqual(resp.status, 200)
        self.assertTrue(data.startswith(b"#EXTM3U"))
        etag = resp.getheader("ETag")
        resp, _ = self.request(
            "GET", "/feed/feedtoken_0123456789/playlist.m3u", headers={"If-None-Match": etag}
        )
        self.assertEqual(resp.status, 304)
        resp, data = self.request(
            "GET", "/feed/feedtoken_0123456789/epg.xml", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        self.assertEqual(data[:2], b"\x1f\x8b")
        resp, data = self.request("GET", "/feed/feedtoken_0123456789/epg.xml")
        self.assertIsNone(resp.getheader("Content-Encoding"))
        self.assertIn(b"<tv", data)
        self.assertNotIn("feedtoken_0123456789", self.log_stream.getvalue())
        self.assertIn("/feed/***/", self.log_stream.getvalue())

    def test_encoded_feed_paths_refused_and_redacted(self):
        token = "feedtoken_0123456789"
        encoded = "".join(f"%{ord(ch):02x}" for ch in token)
        for path in (
            f"/feed/{token}%2fplaylist.m3u",
            f"/%66eed/{token}/playlist.m3u",
            f"/feed/{encoded}/playlist.m3u",
            f"/feed/{encoded.replace('%', '%25')}/epg.xml",
            f"/FEED/{token}",
        ):
            with self.subTest(path):
                resp, _ = self.request("GET", path)
                self.assertEqual(resp.status, 404)
        self.assertNotIn(token, self.log_stream.getvalue())

    def test_access_logs_only_use_fixed_fields(self):
        marker = "synthetic-provider%2Fkey"
        with self.assertLogs("aiolineup.http", "DEBUG") as logs:
            self.request("HEAD", f"/health?user={marker}", headers={"X-Forwarded-For": marker})
            self.request("GET", f"/{marker}")
            self.request("GET", "/api/sources/918273/refresh")
            self.request("HEAD", "/feed/not-the-token/epg.xml.gz")
            self.request("GET", "/feed/%65ncoded/playlist.m3u")
            self.request("GET", "/static/app.css")
        self.assertEqual(
            logs.output,
            [
                f"INFO:aiolineup.http:127.0.0.1 {record}"
                for record in (
                    "HEAD /health 200",
                    "GET - 404",
                    "GET /api/sources/:id/refresh 401",
                    "HEAD /feed/***/epg.xml.gz 404",
                    "GET - 404",
                    "GET /static/asset 200",
                )
            ],
        )

    def test_malformed_requests_have_safe_logs_and_responses(self):
        stderr = io.StringIO()
        marker = "synthetic-request%2Fsecret"
        with self.assertLogs("aiolineup.http", "DEBUG") as logs, contextlib.redirect_stderr(stderr):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
                conn.sendall(b"GET /health HTTP/1.1\r\nHost: local\r\n\r\n")
                good = http.client.HTTPResponse(conn)
                good.begin()
                self.assertEqual(good.status, 200)
                good.read()
                conn.sendall(f"GET /{marker} extra HTTP/1.1\r\n\r\n".encode())
                bad = http.client.HTTPResponse(conn)
                bad.begin()
                self.assertEqual((bad.status, bad.reason), (400, "Bad Request"))
                self.assertEqual(bad.getheader("Connection"), "close")
                self.assertNotIn(marker.encode(), bad.read())
            resp, body = self.request(marker, "/health")
            self.assertEqual(resp.status, 501)
            self.assertEqual(resp.reason, "Not Implemented")
            self.assertNotIn(marker.encode(), body)
            for version, status, reason in (
                (f"bad-{marker}", 400, "Bad Request"),
                ("HTTP/9.9", 505, "HTTP Version Not Supported"),
            ):
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
                    conn.sendall(f"GET /{marker} {version}\r\n\r\n".encode())
                    bad = http.client.HTTPResponse(conn)
                    bad.begin()
                    self.assertEqual((bad.status, bad.reason), (status, reason))
                    self.assertEqual(bad.getheader("Connection"), "close")
                    self.assertNotIn(marker.encode(), bad.read())
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "127.0.0.1 GET /health 200",
                "127.0.0.1 - - 400",
                "127.0.0.1 - /health 501",
                "127.0.0.1 - - 400",
                "127.0.0.1 - - 505",
            ],
        )
        self.assertEqual(stderr.getvalue(), "")

    def test_request_line_and_header_limits_use_generic_errors(self):
        marker = b"synthetic%2Fsecret"
        oversized = marker + b"x" * 65536
        stderr = io.StringIO()
        with self.assertLogs("aiolineup.http", "DEBUG") as logs, contextlib.redirect_stderr(stderr):
            for request, status, reason in (
                (b"GET /" + oversized + b" HTTP/1.1\r\n\r\n", 414, "URI Too Long"),
                (
                    b"GET /feed/fake-token/playlist.m3u HTTP/1.1\r\nX-Test: "
                    + oversized
                    + b"\r\n\r\n",
                    431,
                    "Request Header Fields Too Large",
                ),
            ):
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
                    conn.sendall(request)
                    response = http.client.HTTPResponse(conn)
                    response.begin()
                    self.assertEqual((response.status, response.reason), (status, reason))
                    self.assertEqual(response.getheader("Connection"), "close")
                    body = response.read()
                    self.assertNotIn(marker, body)
                    self.assertNotIn(b"got more than", body)
        self.assertEqual(
            logs.output,
            [
                "INFO:aiolineup.http:127.0.0.1 - - 414",
                "INFO:aiolineup.http:127.0.0.1 GET /feed/***/playlist.m3u 431",
            ],
        )
        self.assertEqual(stderr.getvalue(), "")

    def test_request_and_server_failures_never_format_exceptions(self):
        marker = "synthetic-server%2Fsecret"
        error = OSError(errno.ENOSPC, marker, marker)
        error.__cause__ = RuntimeError(marker)
        stderr = io.StringIO()
        with self.assertLogs("aiolineup.http", "DEBUG") as logs, contextlib.redirect_stderr(stderr):
            with mock.patch.object(web.Handler, "serve_feed", side_effect=error):
                resp, data = self.request("GET", "/feed/feedtoken_0123456789/playlist.m3u")
                self.assertEqual(resp.status, 500)
                self.assertEqual(json.loads(data)["error"], "Internal error.")
            # Run the same server error path synchronously so stderr capture includes cleanup.
            with mock.patch.object(self.server, "finish_request", side_effect=error):
                with socket.socket() as request:
                    self.assertTrue(self.server._slots.acquire(blocking=False))
                    self.server.process_request_thread(request, ("127.0.0.1", 0))
        output = "\n".join(logs.output) + stderr.getvalue()
        self.assertNotIn(marker, output)
        self.assertIn("request failed", output)
        self.assertIn("HTTP connection failed", output)
        self.assertIn("I/O (ENOSPC)", output)

    def test_connection_errors_with_non_posix_codes_use_generic_io(self):
        for error in (
            socket.gaierror(errno.EPERM, "synthetic-dns"),
            socket.herror(errno.EPERM, "synthetic-dns"),
            ssl.SSLError(ssl.SSL_ERROR_SSL, "synthetic-tls"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(web.failure_reason(error), "I/O")

    def test_idle_keep_alive_timeout_does_not_repeat_the_previous_route(self):
        error = TimeoutError("synthetic-timeout%2Fsecret")
        # Feed the handler one valid request, then have the next socket read time out.
        data = io.BytesIO(b"HEAD /health HTTP/1.1\r\nHost: local\r\n\r\n")
        rfile = mock.Mock(wraps=data)
        rfile.readline.side_effect = [
            data.readline(),
            data.readline(),
            data.readline(),
            error,
        ]
        request = mock.Mock()
        request.makefile.return_value = rfile
        with self.assertLogs("aiolineup.http", "DEBUG") as logs:
            web.Handler(request, ("127.0.0.1", 0), self.server)
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["127.0.0.1 HEAD /health 200", "127.0.0.1 - - - request timed out: I/O (ETIMEDOUT)"],
        )

    def test_negative_content_length_refused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/login")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("X-Requested-With", "aiolineup")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        resp = conn.getresponse()  # before the fix this hung until the timeout
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 400)

    def test_static_and_traversal(self):
        resp, data = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn("default-src 'self'", resp.getheader("Content-Security-Policy"))
        page = data.decode()
        self.assertRegex(page, r'/static/app\.css\?v=[0-9a-f]{10}"')
        self.assertRegex(page, r'/static/app\.js\?v=[0-9a-f]{10}"')
        self.assertRegex(page, r'/static/icon\.svg\?v=[0-9a-f]{10}"')
        self.assertRegex(page, r'/static/icons\.svg\?v=[0-9a-f]{10}#i-overview"')
        resp, _ = self.request("GET", "/static/app.css?v=abc")
        self.assertEqual(resp.status, 200)
        for path in (
            "/static/../config.py",
            "/static/..%2fconfig.py",
            "/static/app.py",
            "/etc/passwd",
        ):
            resp, _ = self.request("GET", path)
            self.assertEqual(resp.status, 404, path)


H = {"X-Requested-With": "aiolineup"}


class WebApiTests(WebCase):
    """Selection, sources and limits, each test on its own data."""

    def setUp(self):
        self.cookie = self.login()
        self.env.engine._pending_epg_at = None  # other tests queue rebuilds on the shared engine
        self.addCleanup(self.reset)
        db = self.env.db
        with db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, priority, created_at) VALUES"
                " (91, 'm3u', 'A', 'https://p/a', 10, 0), (92, 'm3u', 'B', 'https://p/b', 20, 0)"
            )
            rows = (
                (91, 0, "id:a1", "Alpha One", "https://s/a1", "Sports"),
                (91, 1, "id:a2", "Alpha Two", "https://s/a2", "News"),
                (91, 2, "id:b1", "Beta", "https://s/b1", "Sports"),
            )
            for sid, pos, key, title, url, group in rows:
                c.execute(
                    "INSERT INTO streams VALUES (?, ?, ?, ?, ?, '-1', ?, '[]')",
                    (sid, pos, key, title, url, json.dumps({"group-title": group})),
                )
        self.env.engine.invalidate_catalog()

    def reset(self):
        with self.env.db.conn() as c:
            c.execute("DELETE FROM sources")
            c.execute("DELETE FROM selections")
            c.execute("DELETE FROM stream_prefs")
            c.execute("DELETE FROM channel_edits")
            c.execute("DELETE FROM category_overrides")
        self.env.engine.invalidate_catalog()
        self.env.engine._pending_epg_at = None
        for p in self.env.cfg.cache_dir.iterdir():
            p.unlink()

    def call(self, method, path, body=None):
        resp, data = self.request(method, path, body, H, self.cookie)
        return resp.status, json.loads(data) if data else None

    def selected(self):
        return {r["channel_key"] for r in self.env.db.query("SELECT channel_key FROM selections")}

    def test_bulk_select_and_deselect_follow_the_search(self):
        status, out = self.call(
            "POST", "/api/selection", {"filter": {"q": "alpha"}, "action": "select"}
        )
        self.assertEqual((status, out["changed"]), (200, 2))
        self.assertEqual(self.selected(), {"id:a1", "id:a2"})
        self.call("POST", "/api/selection", {"filter": {"q": "beta"}, "action": "select"})
        # Deselecting a search touches only what it matches.
        _, out = self.call(
            "POST", "/api/selection", {"filter": {"q": "alpha one"}, "action": "deselect"}
        )
        self.assertEqual(out["changed"], 1)
        self.assertEqual(self.selected(), {"id:a2", "id:b1"})

    def item(self, key: str, query: str = "") -> dict:
        _, data = self.call("GET", f"/api/channels{query}")
        return next(i for i in data["items"] if i["key"] == key)

    def test_category_edit_changes_items_filter_and_facets(self):
        # Works for an unselected channel too.
        status, out = self.call(
            "PUT", "/api/channel/edit", {"key": "id:a1", "categories": ["  news ", "Kids"]}
        )
        self.assertEqual(status, 200)
        # The existing spelling is taken; the list keeps the order given.
        self.assertEqual((out["categories"], out["category_edited"]), (["News", "Kids"], True))
        a1 = self.item("id:a1")
        self.assertEqual(
            (a1["categories"], a1["category_edited"]),
            (["News", "Kids"], True),
        )
        b1 = self.item("id:b1")
        self.assertEqual((b1["categories"], b1["category_edited"]), (["Sports"], False))
        catalog = self.env.engine.catalog()
        self.assertEqual(catalog["id:a1"].feed_categories, ["News", "Kids"])
        self.assertEqual(catalog["id:b1"].feed_categories, ["Sports"])
        _, data = self.call("GET", "/api/channels")
        self.assertEqual(dict(data["facets"]["categories"]), {"News": 2, "Sports": 1, "Kids": 1})
        # The source category the own list hides no longer matches.
        _, data = self.call("GET", "/api/channels?category=Sports")
        self.assertEqual([i["key"] for i in data["items"]], ["id:b1"])
        _, data = self.call("GET", "/api/channels?category=Kids")
        self.assertEqual([i["key"] for i in data["items"]], ["id:a1"])
        # Reset.
        status, out = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "categories": None})
        self.assertEqual(
            (status, out["categories"], out["category_edited"]), (200, ["Sports"], False)
        )
        _, data = self.call("GET", "/api/channels?category=Sports")
        self.assertEqual([i["key"] for i in data["items"]], ["id:a1", "id:b1"])

    def test_category_edit_validation(self):
        bad = [
            [],
            [""],
            ["   "],
            ["x" * 61],
            ["a;b"],
            ["a|b"],
            ['a"b'],
            ["a\nb"],
            ["a\x00b"],
            ["a\x7fb"],
            [5],
            ["ok", None],
            "News",  # text, not a list
            5,
            {"a": 1},
            [f"C{i}" for i in range(9)],  # more than 8
            ["News", "NEWS"],  # a repeat ignoring case
            ["Kids", " kids "],
        ]
        for value in bad:
            status, out = self.call(
                "PUT", "/api/channel/edit", {"key": "id:a1", "categories": value}
            )
            self.assertEqual(status, 400, repr(value))
        self.assertFalse(self.item("id:a1")["category_edited"])  # nothing was stored
        status, _ = self.call("PUT", "/api/channel/edit", {"key": "id:zzz", "categories": ["X"]})
        self.assertEqual(status, 404)
        # An absent field is an error, not a reset of a saved list; the old route is gone.
        self.call("PUT", "/api/channel/edit", {"key": "id:a1", "categories": ["Kept"]})
        status, _ = self.call("PUT", "/api/channel/edit", {"key": "id:a1"})
        self.assertEqual(status, 400)
        status, _ = self.call("PUT", "/api/channel/category", {"key": "id:a1", "category": "X"})
        self.assertEqual(status, 404)
        status, _ = self.call("PUT", "/api/channel/categories", {"key": "id:a1", "categories": []})
        self.assertEqual(status, 404)
        self.assertEqual(self.item("id:a1")["categories"], ["Kept"])
        eight = ["x" * 60, *(f"C{i}" for i in range(7))]
        status, out = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "categories": eight})
        self.assertEqual((status, out["categories"]), (200, eight))
        # Needs the same CSRF header as every mutating request.
        resp, _ = self.request(
            "PUT", "/api/channel/edit", {"key": "id:a1", "categories": ["X"]}, {}, self.cookie
        )
        self.assertEqual(resp.status, 403)

    def test_channels_and_settings_report_the_running_job(self):
        for path in ("/api/channels", "/api/settings"):
            _, out = self.call("GET", path)
            self.assertIsNone(out["job"], path)
            with mock.patch.object(self.env.engine, "current_job", "Refreshing A"):
                _, out = self.call("GET", path)
            self.assertEqual(out["job"], "Refreshing A", path)

    def test_bulk_deselect_treats_missing_channels_as_name_only(self):
        with self.env.db.conn() as c:
            c.execute("INSERT INTO selections VALUES ('id:gone', 'Alpha Gone', 0, 901)")
            c.execute("INSERT INTO selections VALUES ('id:a1', 'Alpha One', 0, 902)")
        sel = {"status": "selected"}
        # A search that does not match the missing channel's name leaves it selected.
        self.call("POST", "/api/selection", {"filter": {**sel, "q": "beta"}, "action": "deselect"})
        self.assertEqual(self.selected(), {"id:gone", "id:a1"})
        # Any other filter excludes missing channels: they have no category to match.
        self.call(
            "POST",
            "/api/selection",
            {"filter": {**sel, "category": "Sports"}, "action": "deselect"},
        )
        self.assertEqual(self.selected(), {"id:gone"})
        _, out = self.call("GET", "/api/channels?status=selected&category=Sports")
        self.assertEqual(out["missing"], [])
        _, out = self.call("GET", "/api/channels?status=selected&q=gone")
        self.assertEqual([m["key"] for m in out["missing"]], ["id:gone"])
        # The search matches it, so a bulk deselect of that search removes it too.
        self.call("POST", "/api/selection", {"filter": {**sel, "q": "gone"}, "action": "deselect"})
        self.assertEqual(self.selected(), set())

    def test_bulk_select_numbers_alphabetically_and_lists_by_number(self):
        self.call("POST", "/api/selection", {"select": ["id:b1"]})
        self.call("POST", "/api/selection", {"filter": {}, "action": "select"})
        self.assertEqual(self.env.engine.selection_numbers(), {"id:b1": 1, "id:a1": 2, "id:a2": 3})
        _, out = self.call("PUT", "/api/channel/number", {"key": "id:a2", "number": 50})
        self.assertEqual(out, {"ok": True, "number": 50})
        _, out = self.call("GET", "/api/channels?status=selected&sort=number")
        self.assertEqual(
            [(i["key"], i["number"]) for i in out["items"]],
            [("id:b1", 1), ("id:a1", 2), ("id:a2", 50)],
        )
        _, out = self.call("GET", "/api/channels")  # name order stays the default
        self.assertEqual([i["key"] for i in out["items"]], ["id:a1", "id:a2", "id:b1"])

    def test_number_validation(self):
        self.call("POST", "/api/selection", {"select": ["id:a1", "id:b1"]})
        for bad in (0, 10000, "3", 2.0, True, None):
            status, out = self.call("PUT", "/api/channel/number", {"key": "id:b1", "number": bad})
            self.assertEqual(status, 400, bad)
        status, out = self.call("PUT", "/api/channel/number", {"key": "id:b1", "number": 1})
        self.assertEqual((status, out["error"]), (409, "Number 1 is used by Alpha One."))
        status, _ = self.call("PUT", "/api/channel/number", {"key": "id:a2", "number": 9})
        self.assertEqual(status, 404)
        self.assertEqual(self.env.engine.selection_numbers(), {"id:a1": 1, "id:b1": 2})

    def test_stream_choices_round_trip(self):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO streams VALUES (92, 0, 'id:a1', 'Alpha One', 'https://s/a1b', '-1',"
                " '{}', '[\"#EXTVLCOPT:http-referrer=https://r/\"]')"
            )
        self.env.engine.invalidate_catalog()
        self.call("POST", "/api/selection", {"select": ["id:a1"]})
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual(
            [(s["source"], s["url"], s["on"]) for s in out["feed_streams"]],
            [("A", "https://s/a1", True), ("B", "https://s/a1b", True)],
        )
        self.assertFalse(out["streams_edited"])
        first, second = (s["sig"] for s in out["feed_streams"])
        body = {
            "key": "id:a1",
            "streams": [{"sig": second, "on": True}, {"sig": first, "on": False}],
        }
        self.assertEqual(self.call("PUT", "/api/channel/streams", body)[0], 200)
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual(
            [(s["url"], s["on"]) for s in out["feed_streams"]],
            [("https://s/a1b", True), ("https://s/a1", False)],
        )
        self.assertTrue(out["streams_edited"])
        all_off = {
            "key": "id:a1",
            "streams": [{"sig": first, "on": False}, {"sig": second, "on": False}],
        }
        status, out = self.call("PUT", "/api/channel/streams", all_off)
        self.assertEqual((status, out["error"]), (400, "At least one stream must stay on."))
        for bad in (
            {"key": "id:a1"},  # absent must not reset
            {"key": "id:a1", "streams": "x"},
            {"key": "id:a1", "streams": [{"sig": first}]},
            {"key": "id:a1", "streams": [{"sig": "x", "on": True}]},
        ):
            self.assertEqual(self.call("PUT", "/api/channel/streams", bad)[0], 400, bad)
        too_many = {"key": "id:a1", "streams": [{"sig": first, "on": True}] * 2001}
        status, out = self.call("PUT", "/api/channel/streams", too_many)
        self.assertEqual((status, out["error"]), (400, "At most 2000 streams."))
        status, _ = self.call("PUT", "/api/channel/streams", {"key": "id:b1", "streams": None})
        self.assertEqual(status, 404)
        status, out = self.call("PUT", "/api/channel/streams", {"key": "id:a1", "streams": None})
        self.assertEqual((status, out["streams_edited"]), (200, False))
        self.assertEqual(self.env.db.one("SELECT count(*) FROM stream_prefs")[0], 0)

    def test_own_name_and_logo(self):
        for bad in (
            {"key": "id:a1"},
            {"key": "id:a1", "name": "x" * 201},
            {"key": "id:a1", "name": "A\tB"},
            {"key": "id:a1", "name": 5},
            {"key": "id:a1", "logo": "ftp://l/x.png"},
            {"key": "id:a1", "logo": 'https://l/"x.png'},
            {"key": "id:a1", "logo": "https://l/" + "x" * 2048},
            # XML 1.0 forbids these: one in a name or logo would break the whole guide.
            {"key": "id:a1", "name": "A\U0000fffeB"},
            {"key": "id:a1", "name": "A\U0000ffff"},
            {"key": "id:a1", "logo": "https://l/x\U0000fffe.png"},
            {"key": "id:a1", "logo": "https://l/x\x7f.png"},
        ):
            self.assertEqual(self.call("PUT", "/api/channel/edit", bad)[0], 400, bad)
        self.assertEqual(
            self.call("PUT", "/api/channel/edit", {"key": "id:zz", "name": "Z"})[0], 404
        )
        body = {"key": "id:a1", "name": "  Uno  ", "logo": "https://l/uno.png"}
        status, out = self.call("PUT", "/api/channel/edit", body)
        self.assertEqual(
            (status, out),
            (200, {"ok": True, "name": "Uno", "name_edited": True,
                   "logo": "https://l/uno.png", "logo_edited": True}),
        )  # fmt: skip
        for q in ("uno", "alpha one"):  # the own name and the source name both match
            _, out = self.call("GET", f"/api/channels?q={q.replace(' ', '+')}")
            self.assertEqual([i["key"] for i in out["items"]], ["id:a1"], q)
        item = out["items"][0]
        self.assertEqual(
            (item["name"], item["logo"], item["source_logo"]), ("Uno", "https://l/uno.png", "")
        )
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual(out["source_name"], "Alpha One")
        _, out = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "name": ""})
        self.assertEqual(
            (out["name"], out["name_edited"], out["logo_edited"]), ("Alpha One", False, True)
        )

    def test_own_logo_must_be_https(self):
        for logo in ("http://l/x.png", "HTTP://l/x.png"):
            status, _ = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "logo": logo})
            self.assertEqual(status, 400, logo)
        self.assertFalse(self.call("GET", "/api/channel?key=id:a1")[1]["logo_edited"])
        # A saved http override (from before) is kept when sent back unchanged, refused when
        # edited to another http URL, and can be replaced or cleared.
        with self.env.db.conn() as c:
            c.execute("INSERT INTO channel_edits VALUES ('id:a1', NULL, 'http://l/old.png')")
        status, out = self.call(
            "PUT", "/api/channel/edit", {"key": "id:a1", "name": "N", "logo": "http://l/old.png"}
        )
        self.assertEqual((status, out["logo"]), (200, "http://l/old.png"))
        status, _ = self.call(
            "PUT", "/api/channel/edit", {"key": "id:a1", "logo": "http://l/new.png"}
        )
        self.assertEqual(status, 400)
        status, out = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "logo": ""})
        self.assertEqual((status, out["logo_edited"]), (200, False))

    def test_edit_saves_name_logo_and_categories_together(self):
        body = {"key": "id:a1", "name": "Uno", "logo": "https://l/u.png", "categories": ["Kids"]}
        status, out = self.call("PUT", "/api/channel/edit", body)
        self.assertEqual(status, 200)
        self.assertEqual(
            (out["name"], out["logo"], out["categories"], out["category_edited"]),
            ("Uno", "https://l/u.png", ["Kids"], True),
        )
        item = self.item("id:a1")
        self.assertEqual(
            (item["name"], item["logo"], item["categories"]), ("Uno", "https://l/u.png", ["Kids"])
        )
        # A refused part writes nothing: the bad category list keeps the name as it was.
        status, _ = self.call(
            "PUT", "/api/channel/edit", {"key": "id:a1", "name": "Dos", "categories": ["A", "a"]}
        )
        self.assertEqual(status, 400)
        item = self.item("id:a1")
        self.assertEqual((item["name"], item["categories"]), ("Uno", ["Kids"]))
        # Fields left out are kept; null categories reset only the list.
        status, out = self.call("PUT", "/api/channel/edit", {"key": "id:a1", "categories": None})
        self.assertEqual((status, out["name"], out["category_edited"]), (200, "Uno", False))

    def test_missing_channel_shows_and_matches_its_own_name(self):
        with self.env.db.conn() as c:
            c.execute("INSERT INTO selections VALUES ('id:gone', 'Gone', 0, 4)")
            c.execute("INSERT INTO channel_edits VALUES ('id:gone', 'Mine', NULL)")
        _, out = self.call("GET", "/api/channels?status=selected&q=mine")
        self.assertEqual(out["missing"], [{"key": "id:gone", "name": "Mine", "number": 4}])
        _, out = self.call("GET", "/api/channels?status=selected&q=gone")
        self.assertEqual([m["key"] for m in out["missing"]], ["id:gone"])
        status, _ = self.call("PUT", "/api/channel/number", {"key": "id:gone", "number": 5})
        self.assertEqual(status, 200)
        # The channel panel sees the stored edits, so the editor never shows them blank.
        _, out = self.call(
            "PUT", "/api/channel/edit", {"key": "id:gone", "logo": "https://l/g.png"}
        )
        self.assertEqual((out["name"], out["logo"]), ("Mine", "https://l/g.png"))
        _, out = self.call("GET", "/api/channel?key=id:gone")
        self.assertEqual(
            {k: out[k] for k in ("number", "name", "source_name", "name_edited", "logo")},
            {
                "number": 5,
                "name": "Mine",
                "source_name": "Gone",
                "name_edited": True,
                "logo": "https://l/g.png",
            },
        )
        _, out = self.call("PUT", "/api/channel/edit", {"key": "id:gone", "name": None})
        self.assertEqual((out["name"], out["name_edited"]), ("Gone", False))

    def test_feed_streams_mark_a_url_aiostreams_already_has(self):
        # Same URL, other headers: two streams here, one in AIOStreams (it keeps one per URL).
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO streams VALUES (92, 0, 'id:a1', 'Alpha One', 'https://s/a1', '-1',"
                " '{}', '[\"#EXTVLCOPT:http-referrer=https://r/\"]')"
            )
        self.env.engine.invalidate_catalog()
        self.call("POST", "/api/selection", {"select": ["id:a1"]})
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual([s["url_repeat"] for s in out["feed_streams"]], [False, True])
        first, second = (s["sig"] for s in out["feed_streams"])
        body = {
            "key": "id:a1",
            "streams": [{"sig": first, "on": False}, {"sig": second, "on": True}],
        }
        self.call("PUT", "/api/channel/streams", body)
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual([s["url_repeat"] for s in out["feed_streams"]], [False, False])

    def test_feed_streams_ignore_disabled_sources(self):
        with self.env.db.conn() as c:
            c.execute("UPDATE sources SET enabled = 0 WHERE id = 92")
            c.execute(
                "INSERT INTO streams VALUES (92, 0, 'id:a1', 'Alpha One', 'https://s/a1', '-1', '{}', '[]')"
            )
            c.execute(
                "INSERT INTO streams VALUES (91, 3, 'id:a1', 'Alpha One', 'https://s/a1', '-1', '{}', '[]')"
            )
        _, out = self.call("GET", "/api/channel?key=id:a1")
        # The same stream twice in one source is listed once; the disabled source not at all.
        self.assertEqual(
            [(s["source"], s["url"]) for s in out["feed_streams"]],
            [("A", "https://s/a1")],
        )
        with self.env.db.conn() as c:
            c.execute("UPDATE sources SET enabled = 1 WHERE id = 92")
            c.execute("UPDATE sources SET enabled = 0, priority = 5 WHERE id = 91")
            c.execute("UPDATE sources SET priority = 6 WHERE id = 92")
        _, out = self.call("GET", "/api/channel?key=id:a1")
        self.assertEqual(
            [(s["source"], s["url"]) for s in out["feed_streams"]], [("B", "https://s/a1")]
        )

    def test_source_update_and_delete(self):
        status, _ = self.call("PUT", "/api/sources/91", {"name": "Renamed", "priority": 3})
        self.assertEqual(status, 200)
        row = self.env.db.one("SELECT name, priority FROM sources WHERE id = 91")
        self.assertEqual((row["name"], row["priority"]), ("Renamed", 3))
        self.assertEqual(self.call("PUT", "/api/sources/91", {"kind": "xmltv"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/sources/999", {"name": "x"})[0], 404)
        self.assertEqual(self.call("DELETE", "/api/sources/999")[0], 404)
        engine = self.env.engine
        engine.raw_path(91).write_bytes(b"x")
        self.assertEqual(self.call("DELETE", "/api/sources/91")[0], 200)
        self.assertFalse(engine.raw_path(91).exists())
        self.assertEqual(self.env.db.one("SELECT count(*) n FROM streams")["n"], 0)
        self.assertNotIn("id:a1", engine.catalog())

    def test_source_create_stores_and_queues_it(self):
        self.env.engine._pending_refresh.clear()  # other tests queue on the shared engine
        body = {
            "kind": "m3u",
            "name": "New",
            "url": "https://p/new",
            "enabled": True,
            "priority": 7,
        }
        status, out = self.call("POST", "/api/sources", body)
        self.assertEqual(status, 201)
        row = self.env.db.one("SELECT * FROM sources WHERE id = ?", (out["id"],))
        self.assertEqual(
            (row["kind"], row["name"], row["url"], row["enabled"], row["priority"]),
            ("m3u", "New", "https://p/new", 1, 7),
        )
        self.assertEqual(self.env.engine.pending()["refresh"], [out["id"]])

    def test_source_url_change_clears_validators_and_queues_a_refresh(self):
        engine = self.env.engine
        with self.env.db.conn() as c:
            c.execute("UPDATE sources SET etag = 'e', last_modified = 'm' WHERE id = 91")

        def validators():
            row = self.env.db.one("SELECT etag, last_modified FROM sources WHERE id = 91")
            return (row["etag"], row["last_modified"])

        engine._pending_refresh.clear()
        self.assertEqual(self.call("PUT", "/api/sources/91", {"url": "https://p/a"})[0], 200)
        self.assertEqual(validators(), ("e", "m"))  # the same URL keeps the cache
        self.assertEqual(engine.pending()["refresh"], [])
        self.assertEqual(self.call("PUT", "/api/sources/91", {"url": "https://p/moved"})[0], 200)
        self.assertEqual(validators(), (None, None))
        self.assertEqual(engine.pending()["refresh"], [91])

    def test_single_channel_deselect(self):
        self.call("POST", "/api/selection", {"select": ["id:a1", "id:a2"]})
        status, out = self.call("POST", "/api/selection", {"deselect": ["id:a1"]})
        self.assertEqual((status, out["changed"]), (200, 1))
        self.assertEqual(self.selected(), {"id:a2"})

    def test_epg_search_uses_enabled_guides_and_two_characters(self):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, enabled, created_at) VALUES"
                " (93, 'xmltv', 'On', 'https://g/on', 1, 0), (94, 'xmltv', 'Off', 'https://g/off', 0, 0)"
            )
            for sid in (93, 94):
                c.execute(
                    "INSERT INTO epg_channels (source_id, epg_id, epg_id_lc, display_name, programmes)"
                    " VALUES (?, 'Foo.us', 'foo.us', 'Foo', 3)",
                    (sid,),
                )
        _, out = self.call("GET", "/api/epg/search?q=foo")
        self.assertEqual([r["source_id"] for r in out["results"]], [93])
        for q in ("f", "-", " . ", "%", "_"):
            self.assertEqual(self.call("GET", "/api/epg/search?q=" + quote(q))[1]["results"], [], q)

    def test_epg_reports_a_pending_rebuild(self):
        _, out = self.call("GET", "/api/epg")
        self.assertFalse(out["epg_pending"])
        self.env.engine.request_epg(delay=3600)
        _, out = self.call("GET", "/api/epg")
        self.assertTrue(out["epg_pending"])

    def test_oversized_body_refused_before_reading(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/login")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("X-Requested-With", "aiolineup")
        conn.putheader("Content-Length", str(web.MAX_BODY + 1))
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 413)

    def test_feed_resumes_from_the_sent_offset_when_sendfile_fails(self):
        path = self.env.engine.playlist_path
        self.env.engine.build_playlist()
        path.write_bytes(b"#EXTM3U\n" + b"#EXTINF:-1,x\nhttp://s/x\n" * 2000)
        expected = path.read_bytes()

        def partial_sendfile(sock, fh, *args, **kwargs):
            sock.sendall(fh.read(1000))  # sent, offset advanced, then the call fails
            raise OSError("sendfile failed")

        with mock.patch.object(socket.socket, "sendfile", partial_sendfile):
            resp, data = self.request("GET", "/feed/feedtoken_0123456789/playlist.m3u")
        self.assertEqual(resp.status, 200)
        self.assertEqual(data, expected)

    def test_request_threads_close_their_database_connection(self):
        closed = []
        real = self.env.db.close
        with mock.patch.object(self.env.db, "close", lambda: (closed.append(1), real())[1]):
            self.request("GET", "/health")
            for _ in range(50):
                if closed:
                    break
                threading.Event().wait(0.05)
        self.assertTrue(closed)

    def test_concurrent_partial_settings_keep_both_fields(self):
        real = self.env.db.settings

        def slow_read():
            current = real()
            time.sleep(0.2)  # long enough for the other update to read the same values
            return current

        cookie = self.login()
        statuses = []

        def put(body):
            statuses.append(self.request("PUT", "/api/settings", body, H, cookie)[0].status)

        with mock.patch.object(self.env.db, "settings", slow_read):
            threads = [
                threading.Thread(target=put, args=({"epg_days": 3},)),
                threading.Thread(target=put, args=({"epg_past_hours": 12},)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(statuses, [200, 200])
        stored = self.env.db.settings()
        self.assertEqual((stored["epg_days"], stored["epg_past_hours"]), (3, 12))

    def test_mapping_a_guide_deleted_under_the_write_is_400(self):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at) VALUES"
                " (93, 'xmltv', 'G', 'https://g/x', 0)"
            )
            c.execute("INSERT INTO selections VALUES ('id:a1', 'Alpha One', 0, 1)")
        started = threading.Event()
        release = threading.Event()

        def hold_delete():
            try:
                with self.env.db.conn() as c:
                    c.execute("DELETE FROM sources WHERE id = 93")
                    started.set()
                    release.wait(5)
            finally:
                self.env.db.close()  # this thread's own connection

        holder = threading.Thread(target=hold_delete)
        holder.start()
        self.assertTrue(started.wait(5))
        result = []

        def mapping():
            result.append(
                self.call(
                    "PUT",
                    "/api/epg/mapping",
                    {"key": "id:a1", "epg_id": "A1", "source_id": 93},
                )
            )

        worker = threading.Thread(target=mapping)
        worker.start()
        threading.Event().wait(0.2)
        release.set()
        worker.join(5)
        holder.join(5)
        self.assertEqual(result[0][0], 400)
        self.assertIn("Unknown guide source", result[0][1]["error"])

    def test_feed_scheme_ignores_the_cookie_override(self):
        env = TempEnv(PORT="0", HOST="127.0.0.1", SECURE_COOKIES="false")
        env.engine.build_playlist()
        env.engine.build_epg()
        server = serve(env.cfg, env.engine)
        port = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                "/api/login",
                body=json.dumps({"username": "admin", "password": "correct-horse"}),
                headers={
                    "Content-Type": "application/json",
                    "X-Requested-With": "aiolineup",
                    "X-Forwarded-Proto": "https",
                    "Host": "iptv.example.com",
                },
            )
            resp = conn.getresponse()
            resp.read()
            cookies = resp.headers.get_all("Set-Cookie")
            cookie = next(c for c in cookies if c.startswith(web.SESSION_COOKIE + "="))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertNotIn("Secure", "".join(cookies))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "GET",
                "/api/overview",
                headers={
                    "Cookie": cookie.split(";")[0],
                    "X-Forwarded-Proto": "https",
                    "Host": "iptv.example.com",
                },
            )
            resp = conn.getresponse()
            data = json.loads(resp.read())
            conn.close()
            self.assertTrue(data["feeds"]["playlist"].startswith("https://iptv.example.com/"))
        finally:
            server.shutdown()
            server.server_close()
            env.close()

    def test_gzip_q0_is_honoured_for_the_guide(self):
        resp, data = self.request(
            "GET",
            "/feed/feedtoken_0123456789/epg.xml",
            headers={"Accept-Encoding": "gzip;q=0, identity"},
        )
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.getheader("Content-Encoding"))
        self.assertIn(b"<tv", data)

    def test_guide_gzip_vanishing_before_the_open_serves_the_plain_file(self):
        gz = self.env.engine.epg_gz_path
        saved = gz.read_bytes()
        self.addCleanup(gz.write_bytes, saved)

        def vanishing(path, *args, **kwargs):
            if path == gz:
                gz.unlink(missing_ok=True)
            return open(path, *args, **kwargs)

        with mock.patch.object(web, "open", vanishing, create=True):
            resp, data = self.request(
                "GET", "/feed/feedtoken_0123456789/epg.xml", headers={"Accept-Encoding": "gzip"}
            )
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.getheader("Content-Encoding"))
        self.assertEqual(resp.getheader("Vary"), "Accept-Encoding")
        self.assertIn(b"<tv", data)

    def test_invalid_utf8_and_non_list_selection_are_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/api/login",
            body=b"\xff",
            headers={
                "Content-Type": "application/json",
                "X-Requested-With": "aiolineup",
                "Content-Length": "1",
            },
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 400)
        cookie = self.login()
        for body in ({"select": 1}, {"select": "id:a1"}, {"deselect": "id:a1"}):
            resp, data = self.request("POST", "/api/selection", body, H, cookie)
            self.assertEqual(resp.status, 400, body)

    def test_unread_error_body_closes_the_connection(self):
        # 413 and 401 reply before reading the body: what follows must not become a request.
        for path, length, status in (
            ("/api/login", web.MAX_BODY + 1, b"413"),
            ("/api/selection", 40, b"401"),
        ):
            with self.subTest(path), socket.create_connection(("127.0.0.1", self.port), 5) as sock:
                sock.sendall(
                    f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                    f"X-Requested-With: aiolineup\r\nContent-Length: {length}\r\n\r\n"
                    "GET /health HTTP/1.1\r\nHost: x\r\n\r\n".encode()
                )
                data = b"".join(iter(lambda: sock.recv(65536), b""))
                self.assertIn(status, data.split(b"\r\n", 1)[0])
                self.assertIn(b"Connection: close", data)
                self.assertEqual(data.count(b"HTTP/1.1 "), 1)

    def test_leftover_body_bytes_never_become_a_request(self):
        smuggled = "GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
        last = "GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"

        def replies(head, body):
            with socket.create_connection(("127.0.0.1", self.port), 5) as sock:
                sock.sendall(f"{head}Host: x\r\n\r\n{body}".encode())
                return b"".join(iter(lambda: sock.recv(65536), b""))

        # A body nobody reads is skipped on success, and only the real next request runs.
        data = replies(
            f"GET /health HTTP/1.1\r\nContent-Length: {len(smuggled)}\r\n", smuggled + last
        )
        self.assertEqual(data.count(b"HTTP/1.1 200"), 2, data)
        # A chunked body is never read: JSON calls are refused, and the connection always ends.
        cookie = self.login()
        for extra in ("", "Content-Length: 2\r\n"):
            with self.subTest(extra):
                data = replies(
                    "PUT /api/settings HTTP/1.1\r\nContent-Type: application/json\r\n"
                    f"X-Requested-With: aiolineup\r\nCookie: {cookie}\r\n"
                    f"Transfer-Encoding: chunked\r\n{extra}",
                    "{}" + smuggled,
                )
                self.assertTrue(data.startswith(b"HTTP/1.1 411 "), data)
                self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
                self.assertIn(b"Connection: close", data)
        data = replies("GET /health HTTP/1.1\r\nTransfer-Encoding: chunked\r\n", "0\r\n\r\n")
        self.assertTrue(data.startswith(b"HTTP/1.1 200 "), data)
        self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
        # Without one clear body length nothing is read and nothing after it runs.
        for framing in (
            "Content-Length: 0\r\nContent-Length: 35\r\n",
            "Content-Length: 35\r\nContent-Length: 35\r\n",
            "Content-Length: 0, 35\r\n",
            "Content-Length: +0\r\n",
            "Content-Length: -1\r\n",
            "Content-Length:\r\n",
            "Content-Length: 0\x1c\r\n",
            "Content-Length : 35\r\n",  # the parser stops at this line and drops the rest
            " Content-Length: 35\r\n",  # dropped as a continuation of nothing
            "X-A: b\r\n Content-Length: 35\r\n",  # folded into the header above it
        ):
            for head in ("GET /health HTTP/1.1\r\n", "POST /api/login HTTP/1.1\r\n"):
                with self.subTest(framing=framing, head=head):
                    data = replies(head + framing, smuggled)
                    self.assertTrue(data.startswith(b"HTTP/1.1 400 "), data)
                    self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
                    self.assertIn(b"Connection: close", data)

    def test_wrong_json_types_and_surrogates_are_400(self):
        with self.env.db.conn() as c:
            c.execute("INSERT INTO selections VALUES ('id:a1', 'Alpha One', 0, 1)")
        cookie = self.login()
        source = {"kind": "m3u", "name": "N", "url": "https://host/x"}
        cases = [
            ("POST", "/api/sources", {**source, "name": "\ud800"}),
            ("POST", "/api/sources", {**source, "name": 5}),
            ("POST", "/api/sources", {**source, "enabled": "false"}),
            ("POST", "/api/sources", {**source, "priority": "5"}),
            ("PUT", "/api/epg/mapping", {"key": "id:a1", "epg_id": False}),
            ("PUT", "/api/epg/mapping", {"key": "id:a1", "epg_id": "\ud800"}),
            ("PUT", "/api/channel/edit", {"key": "id:a1", "categories": ["\ud800"]}),
            ("PUT", "/api/settings", {"enrich_languages": "false"}),
            ("PUT", "/api/settings", {"epg_days": "3"}),
            ("PUT", "/api/settings", {"metadata_url": "https://example.com/\ud800"}),
        ]
        for method, path, body in cases:
            with self.subTest(body=ascii(body)):
                resp, data = self.request(method, path, body, H, cookie)
                self.assertEqual(resp.status, 400, data)
                self.assertNotIn(b"codec", data)

    def test_url_repeat_compares_the_address_before_the_pipe(self):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO streams VALUES (91, 3, 'id:a1', 'Alpha One',"
                " 'http://h/p.m3u8|User-Agent=one', '-1', '{}', '[]')"
            )
            c.execute(
                "INSERT INTO streams VALUES (92, 0, 'id:a1', 'Alpha One',"
                " 'http://h/p.m3u8|User-Agent=two', '-1', '{}', '[]')"
            )
        self.env.engine.invalidate_catalog()
        self.call("POST", "/api/selection", {"select": ["id:a1"]})
        _, out = self.call("GET", "/api/channel?key=id:a1")
        repeats = [s["url_repeat"] for s in out["feed_streams"] if "|User-Agent=" in s["url"]]
        self.assertEqual(repeats, [False, True])


class LoginLimitTests(WebCase):
    """Browsers that signed in before have their own failure limit; all others share one."""

    def setUp(self):
        self.app = self.server.app
        self.app._failures.clear()
        self.addCleanup(self.app._failures.clear)
        self.wall, self.clock = time.time(), 1000.0
        fake = mock.Mock(wraps=time)
        fake.time.side_effect = lambda: self.wall
        fake.monotonic.side_effect = lambda: self.clock
        fake.sleep.side_effect = self.check_unlocked
        patcher = mock.patch.object(web, "time", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleep = fake.sleep

    def check_unlocked(self, _):
        """The delay after a failure must not hold up other logins. Another thread may hold the
        lock for a moment; this one would wait for itself."""
        self.assertTrue(self.app._failures_lock.acquire(timeout=2))
        self.app._failures_lock.release()

    def sign_in(self, password="correct-horse", marker=None, username="admin"):
        """The response, with its cookies by name as {name: (value, attributes)}."""
        cookie = marker if marker is None or "=" in marker else f"{web.LOGIN_COOKIE}={marker}"
        body = {"username": username, "password": password}
        resp, data = self.request("POST", "/api/login", body, H, cookie)
        resp.cookies, resp.error = {}, json.loads(data).get("error")
        for line in resp.headers.get_all("Set-Cookie") or []:
            pair, *flags = line.split("; ")
            name, _, value = pair.partition("=")
            resp.cookies[name] = (value, set(flags))
        return resp

    def marker(self, old=None):
        resp = self.sign_in(marker=old)
        self.assertEqual(resp.status, 200)
        return resp.cookies[web.LOGIN_COOKIE][0]

    def fail(self, times, marker=None):
        for _ in range(times):
            self.assertEqual(self.sign_in("no", marker).status, 401)

    def assert_blocked(self, marker=None):
        resp = self.sign_in(marker=marker)
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.error, "Too many failed logins. Try again in a few minutes.")
        self.assertIsNone(resp.getheader("Retry-After"))
        self.assertEqual(resp.cookies, {})

    def test_strangers_share_a_limit_that_spares_known_browsers(self):
        marker = self.marker()
        self.fail(web.LOGIN_MAX_FAILURES)
        self.assert_blocked()
        self.assertEqual(self.sign_in(marker=marker).status, 200)

    def test_known_browsers_have_separate_limits(self):
        first, second = self.marker(), self.marker()
        self.fail(web.LOGIN_MAX_FAILURES, first)
        self.assert_blocked(first)
        self.assertEqual(self.sign_in(marker=second).status, 200)
        self.assertEqual(self.sign_in().status, 200)

    def test_failures_expire_one_by_one(self):
        start = self.clock
        self.fail(5)
        self.clock = start + 600
        self.fail(5)
        self.clock = start + web.LOGIN_WINDOW - 1
        self.assert_blocked()  # and this retry does not extend the wait
        self.clock = start + web.LOGIN_WINDOW + 1
        self.fail(5)
        self.assert_blocked()

    def test_signing_in_keeps_the_browser_and_its_failures(self):
        marker = self.marker()
        self.fail(web.LOGIN_MAX_FAILURES - 1, marker)
        self.wall += 86400
        renewed = self.marker(marker)
        self.assertEqual(renewed.split(".")[1], marker.split(".")[1])
        self.assertEqual(int(renewed.split(".")[0]), int(marker.split(".")[0]) + 86400)
        self.fail(1, renewed)
        self.assert_blocked(renewed)
        self.assert_blocked(marker)

    def test_invalid_markers_use_the_shared_limit(self):
        marker = self.marker()
        expiry, browser, sig = marker.split(".")
        session = self.app.make_session()
        text = f"{expiry}.{browser}"
        bad_markers = (
            "",
            "..",
            f"{int(expiry) + 1}.{browser}.{sig}",
            f"{expiry}.{'0' * 32}.{sig}",
            f"{expiry}.{browser}.{'A' * 43}",
            f"{expiry}.{browser}.{sig}\xe9",
            f"{expiry}.{browser}.{sig[:-1]}\xe9",
            f"\xb2.{browser}.{sig}",
            f"{'9' * 5000}.{browser}.{sig}",
            f"{marker}.x",
            f"{text}.{web._signature(self.app.session_key, text)}",
            session,
        )
        for bad in bad_markers:
            self.assertEqual(self.sign_in(marker=f"{web.LOGIN_COOKIE}={bad}").status, 200, bad)
        self.fail(web.LOGIN_MAX_FAILURES)
        for bad in bad_markers:
            self.assert_blocked(f"{web.LOGIN_COOKIE}={bad}")
        self.wall = int(expiry) - 1
        self.assertEqual(self.sign_in(marker=marker).status, 200)
        self.wall = int(expiry)
        self.assert_blocked(marker)

    def test_a_junk_cookie_does_not_hide_a_valid_marker(self):
        marker = self.marker()
        self.fail(web.LOGIN_MAX_FAILURES)
        name = web.LOGIN_COOKIE
        for junk in (f"{name}=junk", name):
            self.assertEqual(self.sign_in(marker=f"{junk}; {name}={marker}").status, 200)
        self.assert_blocked("; ".join([f"{name}=junk"] * 8 + [f"{name}={marker}"]))

    def test_a_marker_is_not_a_session(self):
        marker = self.marker()
        expiry, browser, sig = marker.split(".")
        for value in (marker, f"{expiry}.{sig}", f"{expiry}.{browser}"):
            self.assertFalse(self.app.check_session(value))
            cookie = f"{web.SESSION_COOKIE}={value}; {web.LOGIN_COOKIE}={marker}"
            self.assertEqual(self.request("GET", "/api/overview", cookie=cookie)[0].status, 401)

    def test_markers_survive_a_restart_but_not_a_password_change(self):
        marker = self.marker()
        browser = marker.split(".")[1]
        self.fail(web.LOGIN_MAX_FAILURES, marker)
        restarted = web.App(self.env.cfg, self.env.engine)
        self.assertEqual(restarted.known_browser([marker]), browser)
        self.assertTrue(restarted.check_login("admin", "correct-horse", browser))
        cfg = dataclasses.replace(self.env.cfg, admin_password="another-horse")
        self.assertIsNone(web.App(cfg, self.env.engine).known_browser([marker]))

    def test_cookie_attributes(self):
        for proto, secure in (("http", set()), ("https", {"Secure"})):
            cfg = dataclasses.replace(self.env.cfg, secure_cookies=proto == "https")
            with mock.patch.object(self.app, "cfg", cfg):
                cookies = self.sign_in().cookies
            common = {"HttpOnly", "SameSite=Strict"} | secure
            self.assertEqual(
                {name: flags for name, (_, flags) in cookies.items()},
                {
                    web.SESSION_COOKIE: common | {"Path=/", "Max-Age=2592000"},
                    web.LOGIN_COOKIE: common | {"Path=/api/login", "Max-Age=7776000"},
                },
            )
        self.assertEqual(self.sign_in("no").cookies, {})

    def test_signing_out_keeps_the_marker(self):
        resp, _ = self.request("POST", "/api/logout", {}, H, self.login())
        cookies = resp.headers.get_all("Set-Cookie")
        self.assertEqual(len(cookies), 1)
        self.assertTrue(cookies[0].startswith(f"{web.SESSION_COOKIE}=;"), cookies)

    def test_text_that_is_not_utf8_is_a_failed_login(self):
        for _ in range(web.LOGIN_MAX_FAILURES // 2):
            self.assertEqual(self.sign_in("\ud800").status, 401)
            self.assertEqual(self.sign_in(username="\ud800").status, 401)
        self.assertEqual(self.sleep.call_count, web.LOGIN_MAX_FAILURES)
        self.assert_blocked()
        self.assertEqual(self.sleep.call_count, web.LOGIN_MAX_FAILURES)  # refused without a wait

    def test_only_recent_failures_are_kept_in_memory(self):
        marker = self.marker()
        self.assertEqual(self.app._failures, {})
        self.fail(1, marker)
        self.assertEqual(list(self.app._failures), [marker.split(".")[1]])
        self.clock += web.LOGIN_WINDOW + 1
        self.assertEqual(self.sign_in().status, 200)
        self.assertEqual(self.app._failures, {})

    def test_simultaneous_guesses_stay_within_the_limit(self):
        guesses = 24
        barrier = threading.Barrier(guesses)
        compared = []
        real = web.hmac.compare_digest

        def slow_compare(a, b):
            compared.append(b)
            time.sleep(0.01)  # long enough for every other guess to pass an unlocked check
            return real(a, b)

        def guess(_):
            barrier.wait(10)
            try:
                return self.app.check_login("admin", "no")
            except web.HTTPError as exc:
                return exc.status

        with (
            mock.patch.object(web.hmac, "compare_digest", slow_compare),
            ThreadPoolExecutor(guesses) as pool,
        ):
            results = list(pool.map(guess, range(guesses)))
        self.assertEqual(results.count(False), web.LOGIN_MAX_FAILURES)
        self.assertEqual(results.count(429), guesses - web.LOGIN_MAX_FAILURES)
        self.assertEqual(compared.count(b"correct-horse"), web.LOGIN_MAX_FAILURES)


class XtreamSourceTests(WebCase):
    """The source API's rules for a provider login."""

    LOGIN = {"url": "http://tv.example:8080/", "username": "me", "password": "S3cret/pw"}

    def setUp(self):
        self.cookie = self.login()
        self.addCleanup(self.reset)
        self.replies = []

    def reset(self):
        with self.env.db.conn() as c:
            c.execute("DELETE FROM sources")
        self.env.engine._pending_refresh.clear()
        self.env.engine._pending_epg_at = None

    def call(self, method, path, body=None):
        resp, data = self.request(method, path, body, H, self.cookie)
        self.replies.append(data)
        return resp.status, json.loads(data)

    def add(self, **fields) -> int:
        body = {"kind": "xtream", "name": "Provider", **self.LOGIN, **fields}
        status, out = self.call("POST", "/api/sources", body)
        self.assertEqual(status, 201, out)
        self.env.engine._pending_refresh.clear()
        return out["id"]

    def row(self, sid: int):
        return self.env.db.one("SELECT * FROM sources WHERE id = ?", (sid,))

    def edit(self, sid: int, **fields) -> list[int]:
        """Saves the fields and returns which sources that queued."""
        self.env.engine._pending_refresh.clear()
        status, out = self.call("PUT", f"/api/sources/{sid}", fields)
        self.assertEqual(status, 200, out)
        return self.env.engine.pending()["refresh"]

    def test_login_is_stored_but_never_returned_or_logged(self):
        sid = self.add()
        row = self.row(sid)
        self.assertEqual(
            [row[c] for c in ("url", "username", "password", "provider_key", "use_guide")],
            ["http://tv.example:8080", "me", "S3cret/pw", "tv.example:8080", 1],
        )
        self.call("PUT", f"/api/sources/{sid}", {"password": "S3cret\n"})  # refused
        self.edit(sid, password="S3cret2", url="http://h/get.php?username=u&password=S3cret3")
        shown = self.call("GET", "/api/sources")[1]["sources"][0]
        self.assertEqual(
            (shown["url"], shown["username"], shown["has_password"], shown["use_guide"]),
            ("http://h", "u", True, True),
        )
        self.assertNotIn("password", shown)
        for path in ("/api/overview", "/api/epg", "/api/settings", "/api/channels"):
            self.assertEqual(self.call("GET", path)[0], 200)
        self.assertNotIn(b"S3cret", b"".join(self.replies))
        self.assertNotIn("S3cret", self.log_stream.getvalue())

    def test_other_kinds_show_no_login(self):
        self.call("POST", "/api/sources", {"kind": "m3u", "name": "A", "url": "https://p/a"})
        shown = self.call("GET", "/api/sources")[1]["sources"][0]
        self.assertEqual(
            (shown["username"], shown["has_password"], shown["use_guide"]), (None, False, False)
        )

    def test_an_empty_password_keeps_the_old_one(self):
        sid = self.add()
        self.assertEqual(self.edit(sid, name="N", **{**self.LOGIN, "password": ""}), [])
        row = self.row(sid)
        self.assertEqual((row["name"], row["password"]), ("N", "S3cret/pw"))
        self.assertEqual(self.edit(sid, password=""), [])
        self.assertEqual(self.row(sid)["password"], "S3cret/pw")

    def test_a_new_login_or_address_is_fetched_again_under_the_same_key(self):
        sid = self.add()
        for change in (
            {"username": "other"},
            {"password": "new"},
            {"url": "https://moved.example"},
            {"use_guide": False},
            {"use_guide": True},
        ):
            with self.subTest(change):
                with self.env.db.conn() as c:
                    c.execute("UPDATE sources SET guide_etag = 'e', guide_last_modified = 'm'")
                before = self.row(sid)
                self.env.engine._require_source(before)  # a refresh started now is current
                self.assertEqual(self.edit(sid, **change), [sid])
                after = self.row(sid)
                self.assertEqual((after["guide_etag"], after["guide_last_modified"]), (None, None))
                self.assertEqual(after["provider_key"], "tv.example:8080")
                # A refresh that was running with the old values may store nothing now.
                with self.assertRaises(engine_mod._SourceReplaced):
                    self.env.engine._require_source(before)
                self.assertFalse(self.env.engine._mark(before, last_error="old"))
                self.assertIsNone(self.row(sid)["last_error"])
                self.assertEqual(self.edit(sid, **change), [])  # saved again: nothing new

    def test_switching_the_guide_off_removes_only_its_own_data(self):
        engine = self.env.engine
        sid, other = self.add(), self.add(name="Other")
        for s in (sid, other):
            engine.raw_path(s).write_bytes(b"x")
            engine.fragment_path(s).write_bytes(b"x")
            with self.env.db.conn() as c:
                c.execute("INSERT INTO epg_channels VALUES (?, 'A', 'a', 'A', 1, 1, 2)", (s,))
                c.execute("INSERT INTO epg_schedule VALUES (?, 'a', 1, 2, 'T')", (s,))
                c.execute(
                    "INSERT INTO streams VALUES (?, 0, 'k', 'T', 'u', '-1', '{}', '[]')", (s,)
                )
                c.execute(
                    "UPDATE sources SET item_count = 1, last_success = 5, fragment_key = 'f',"
                    " guide_item_count = 9, guide_last_success = 5, guide_last_error = 'e'"
                    " WHERE id = ?",
                    (s,),
                )
        kept = tuple(self.row(other))
        self.edit(sid, use_guide=False)
        for s, left in ((sid, 0), (other, 1)):
            for table in ("epg_channels", "epg_schedule"):
                sql = f"SELECT count(*) FROM {table} WHERE source_id = ?"
                self.assertEqual(self.env.db.one(sql, (s,))[0], left)
            self.assertEqual(engine.raw_path(s).exists(), bool(left))
            self.assertEqual(engine.fragment_path(s).exists(), bool(left))
        self.assertEqual(tuple(self.row(other)), kept)
        row = self.row(sid)
        self.assertEqual(
            [row[c] for c in ("guide_item_count", "guide_last_success", "guide_last_error")],
            [0, None, None],
        )
        # The channel list is not the guide's business.
        self.assertEqual((row["item_count"], row["last_success"]), (1, 5))
        self.assertEqual(self.env.db.one("SELECT count(*) FROM streams")[0], 2)

    def test_guide_files_do_not_outlive_the_guide(self):
        engine = self.env.engine
        sid, on = self.add(), self.add(name="On")
        files = [engine.raw_path(sid), engine.fragment_path(sid)]
        kept = [engine.raw_path(on), engine.fragment_path(on), engine.m3u_download_path(sid)]
        src = self.row(sid)
        for p in files + kept:
            p.write_bytes(b"x")
            self.addCleanup(p.unlink, missing_ok=True)
        # A file that cannot be removed now: the switch holds and the refresh is still queued.
        with (
            mock.patch.object(web.Path, "unlink", side_effect=PermissionError("denied")),
            self.assertLogs("aiolineup.http", "WARNING"),
        ):
            self.assertEqual(self.edit(sid, use_guide=False), [sid])
        self.assertTrue(files[0].exists())
        engine._sweep_cache()  # the worker does this after every job
        self.assertEqual([p.exists() for p in files + kept], [False, False, True, True, True])
        # A refresh that puts its files in place just after the switch takes them away again.
        for p in files:
            p.write_bytes(b"x")
        with self.assertRaises(engine_mod._SourceReplaced):
            engine._check_guide_swap(src)
        self.assertFalse(any(p.exists() for p in files))
        engine._check_guide_swap(self.row(on))

    def test_the_kind_of_a_source_cannot_change(self):
        sid = self.add()
        self.assertEqual(self.call("PUT", f"/api/sources/{sid}", {"kind": "m3u"})[0], 400)
        self.assertEqual(self.call("PUT", f"/api/sources/{sid}", {"kind": None})[0], 400)
        out = self.call("POST", "/api/sources", {"kind": "m3u", "name": "A", "url": "https://p/a"})
        body = {"kind": "xtream", **self.LOGIN}
        self.assertEqual(self.call("PUT", f"/api/sources/{out[1]['id']}", body)[0], 400)


class XtreamTimeZoneApiTests(WebCase):
    """The time zone field's API and the "time zone unknown" warning."""

    LOGIN = {"url": "http://tv.example:8080", "username": "me", "password": "S3cret/pw"}

    def setUp(self):
        self.cookie = self.login()
        self.addCleanup(self.reset)

    def reset(self):
        with self.env.db.conn() as c:
            c.execute("DELETE FROM sources")
        self.env.engine._pending_refresh.clear()

    def call(self, method, path, body=None):
        resp, data = self.request(method, path, body, H, self.cookie)
        return resp.status, json.loads(data)

    def add(self, **fields) -> int:
        body = {"kind": "xtream", "name": "Provider", **self.LOGIN, **fields}
        status, out = self.call("POST", "/api/sources", body)
        self.assertEqual(status, 201, out)
        self.env.engine._pending_refresh.clear()
        return out["id"]

    def report(self, sid: int, zone):
        with self.env.db.conn() as c:
            account = json.dumps({"timezone": zone})
            c.execute("UPDATE sources SET account = ? WHERE id = ?", (account, sid))

    def stream(self, sid: int, attrs: dict):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO streams (source_id, pos, channel_key, title, url, duration, attrs,"
                " directives) VALUES (?, 0, 'id:a', 'A', 'u', '-1', ?, '[]')",
                (sid, json.dumps(attrs)),
            )

    def shown(self, sid: int, path="/api/sources") -> dict:
        return next(s for s in self.call("GET", path)[1]["sources"] if s["id"] == sid)

    def warnings(self, sid: int) -> list[bool]:
        paths = ("/api/sources", "/api/overview")
        return [self.shown(sid, p)["timezone_warning"] for p in paths]

    def test_set_clear_left_out_and_unknown(self):
        sid = self.add(timezone="europe/kiev")
        self.assertEqual(self.shown(sid)["timezone"], "Europe/Kyiv")
        self.assertEqual(self.call("PUT", f"/api/sources/{sid}", {"name": "N"})[0], 200)
        self.assertEqual(self.shown(sid)["timezone"], "Europe/Kyiv")
        body = {"name": "Other", "timezone": "Mars/Base"}
        status, out = self.call("PUT", f"/api/sources/{sid}", body)
        self.assertEqual(status, 400)
        self.assertIn("time zone", out["error"])
        shown = self.shown(sid)
        self.assertEqual((shown["name"], shown["timezone"]), ("N", "Europe/Kyiv"))
        self.assertEqual(self.call("PUT", f"/api/sources/{sid}", {"timezone": ""})[0], 200)
        self.assertIsNone(self.shown(sid)["timezone"])

    def test_a_zone_only_edit_queues_no_refresh(self):
        sid = self.add()
        for zone in ("Europe/Prague", ""):
            self.assertEqual(self.call("PUT", f"/api/sources/{sid}", {"timezone": zone})[0], 200)
            self.assertEqual(self.env.engine.pending()["refresh"], [])

    def test_the_reported_zone_is_sent_as_a_known_name(self):
        sid = self.add()
        self.stream(sid, {"_archive_days": "3"})
        for reported, name in (("asia/calcutta", "Asia/Kolkata"), (None, None), ("CET+1h", None)):
            self.report(sid, reported)
            shown = self.shown(sid)
            self.assertEqual(
                (shown["timezone"], shown["reported_timezone"], shown["timezone_warning"]),
                (None, name, name is None),
            )
            self.assertNotIn("account", shown)

    def test_warning_needs_catch_up_and_no_usable_zone(self):
        sid = self.add()
        self.stream(sid, {"tvg-id": "a"})
        self.assertEqual(self.warnings(sid), [False, False])
        with self.env.db.conn() as c:
            c.execute("UPDATE streams SET attrs = ?", (json.dumps({"_archive_days": "3"}),))
        self.assertEqual(self.warnings(sid), [True, True])
        self.call("PUT", f"/api/sources/{sid}", {"timezone": "Europe/Prague"})
        self.assertEqual(self.warnings(sid), [False, False])
        overview = self.shown(sid, "/api/overview")
        for key in ("account", "timezone", "reported_timezone"):
            self.assertNotIn(key, overview)

    def test_an_m3u_attribute_never_warns(self):
        body = {"kind": "m3u", "name": "A", "url": "https://p/a"}
        sid = self.call("POST", "/api/sources", body)[1]["id"]
        self.stream(sid, {"_archive_days": "3"})
        for path in ("/api/sources", "/api/overview"):
            shown = self.shown(sid, path)
            for key in ("timezone", "reported_timezone", "timezone_warning"):
                self.assertNotIn(key, shown)

    def test_zone_names_need_the_session(self):
        self.assertEqual(self.request("GET", "/api/timezones")[0].status, 401)
        status, names = self.call("GET", "/api/timezones")
        self.assertEqual(status, 200)
        self.assertIn("Europe/Prague", names)


class XtreamCatalogueApiTests(WebCase):
    """What the API says about a provider's channels and guide, never with its password."""

    KEY = "xc:tv.example:7"

    def setUp(self):
        self.cookie = self.login()
        self.addCleanup(self.reset)
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at, username, password,"
                " provider_key, use_guide, account, guide_last_error, guide_item_count)"
                " VALUES (50, 'xtream', 'Provider', 'http://tv.example', 0, 'me', 'S3cret',"
                " 'tv.example', 1, ?, 'broken', 1)",
                (json.dumps({"exp_date": 1900000000, "status": "Active"}),),
            )
            c.execute(
                "INSERT INTO streams (source_id, pos, channel_key, title, url, duration, attrs,"
                " directives) VALUES (50, 0, ?, 'Film', 'xtream://50/7', '-1', '{}', '[]')",
                (self.KEY,),
            )
            c.execute(
                "INSERT INTO epg_channels (source_id, epg_id, epg_id_lc, display_name, programmes)"
                " VALUES (50, 'film.cz', 'film.cz', 'Film', 2)"
            )
        self.env.engine.invalidate_catalog()
        self.call("POST", "/api/selection", {"select": [self.KEY]})

    def reset(self):
        self.call("POST", "/api/selection", {"deselect": [self.KEY]})
        with self.env.db.conn() as c:
            c.execute("DELETE FROM sources WHERE id = 50")
            c.execute("DELETE FROM epg_mappings")
        self.env.db.set_kv("epg_coverage", {})
        self.env.engine.invalidate_catalog()

    def call(self, method, path, body=None):
        resp, data = self.request(method, path, body, H, self.cookie)
        self.assertNotIn(b"S3cret", data)
        return resp.status, json.loads(data)

    def source(self, path):
        return next(s for s in self.call("GET", path)[1]["sources"] if s["id"] == 50)

    def test_sources_count_channels_and_guide_apart(self):
        self.env.db.set_kv("epg_coverage", {self.KEY: {"source_id": 50, "epg_id": "film.cz"}})
        src = self.source("/api/sources")
        self.assertEqual((src["channels_used"], src["guide_used"]), (1, 1))
        self.assertEqual((src["expires"], src["guide_last_error"]), (1900000000, "broken"))
        self.assertNotIn("account", src)

    def test_overview_has_the_expiry_and_the_guide_error(self):
        src = self.source("/api/overview")
        self.assertEqual((src["expires"], src["guide_last_error"]), (1900000000, "broken"))
        self.assertNotIn("account", src)

    def test_the_stream_is_named_by_its_id(self):
        _, out = self.call("GET", f"/api/channel?key={self.KEY}")
        stream = out["feed_streams"][0]
        self.assertEqual((stream["url"], stream["stream_id"]), (None, "7"))

    def test_the_providers_guide_can_be_searched_and_picked(self):
        _, out = self.call("GET", "/api/epg/search?q=film")
        self.assertIn(50, [r["source_id"] for r in out["results"]])
        body = {"key": self.KEY, "epg_id": "film.cz", "source_id": 50}
        self.assertEqual(self.call("PUT", "/api/epg/mapping", body)[0], 200)
        _, epg = self.call("GET", "/api/epg")
        self.assertTrue(epg["has_sources"])
        self.assertIn(50, [s["id"] for s in epg["guide_sources"]])
        # Switching the guide off takes it out of the search, but the mapping keeps its name.
        with self.env.db.conn() as c:
            c.execute("UPDATE sources SET use_guide = 0 WHERE id = 50")
        self.assertEqual(self.call("PUT", "/api/epg/mapping", body)[0], 400)
        _, epg = self.call("GET", "/api/epg")
        row = next(r for r in epg["channels"] if r["key"] == self.KEY)
        self.assertEqual(row["mapping_source"], "Provider")


class PublicUrlConfigTests(unittest.TestCase):
    def test_unusable_public_url_is_ignored(self):
        cases = {
            "https://iptv.example.com/lineup/": "https://iptv.example.com/lineup",
            "iptv.example.com": "",
            "not a url": "",
            "https://iptv.example.com/x?y=1": "",
            "https://iptv.example.com/x?": "",
            "https://iptv.example.com/#a": "",
            'https://iptv.example.com/"': "",
        }
        for given, kept in cases.items():
            with self.subTest(given):
                env = TempEnv(PUBLIC_URL=given)
                try:
                    self.assertEqual(env.cfg.public_url, kept)
                finally:
                    env.close()

    def test_ignored_public_url_is_not_written_to_the_log(self):
        with self.assertLogs("aiolineup", "WARNING") as logs:
            env = TempEnv(PUBLIC_URL="https://user:secretpass@iptv.example.com")
            env.close()
        self.assertNotIn("secretpass", "".join(logs.output))


class CatchupTests(WebCase):
    env_extra = {"PUBLIC_URL": "https://aio.example"}
    TOKEN = "feedtoken_0123456789"
    KEY = "xc:tv.example:8080:7"
    DECOY = "0123456789abcdef" * 4

    def setUp(self):
        db = self.env.db
        with db.conn() as c:
            for table in ("sources", "selections", "stream_prefs"):
                c.execute(f"DELETE FROM {table}")
            c.execute("UPDATE feed_tokens SET token = ? WHERE id = 1", (self.TOKEN,))
            c.execute("DELETE FROM feed_tokens WHERE id != 1")
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at, username, password,"
                " provider_key, account, timezone) VALUES (1, 'xtream', 'P',"
                " 'http://tv.example:8080', 0, 'me', 'S3cret/pw', 'tv.example:8080',"
                " '{}', 'Europe/Prague')"
            )
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at)"
                " VALUES (2, 'm3u', 'M', 'https://m.example/a.m3u', 0)"
            )
        self.add_stream(1, 0, self.KEY, "xtream://1/7", {"_archive_days": "3"})
        self.add_stream(1, 1, "xc:tv.example:8080:8", "xtream://1/8", {})
        # Text that looks like the first line or a placeholder comes from upstream.
        self.add_stream(
            2,
            0,
            "id:decoy",
            f"https://m.example/{self.DECOY}.m3u8",
            {"catchup": "shift", "tvg-logo": f"#EXTM3U {self.DECOY} 0000000009"},
        )
        self.build([self.KEY, "xc:tv.example:8080:8", "id:decoy"])

    def tearDown(self):
        self.env.cfg = self.env.engine.cfg = self.server.app.cfg = self.original_cfg

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.original_cfg = cls.env.cfg

    def add_stream(self, source, pos, key, url, attrs):
        with self.env.db.conn() as c:
            c.execute(
                "INSERT INTO streams (source_id, pos, channel_key, title, url, duration, attrs,"
                " directives) VALUES (?, ?, ?, ?, ?, '-1', ?, '[]')",
                (source, pos, key, key, url, json.dumps(attrs)),
            )

    def build(self, select=()):
        engine = self.env.engine
        engine.invalidate_catalog()
        engine.set_selection(list(select), [])
        engine.build_playlist()

    def without_public_url(self):
        cfg = dataclasses.replace(self.original_cfg, public_url="")
        self.env.engine.cfg = self.server.app.cfg = cfg
        self.env.engine.build_playlist()

    def built(self) -> str:
        return self.env.engine.playlist_path.read_text()

    def fetch(self, token=TOKEN, method="GET", headers=None):
        return self.request(method, f"/feed/{token}/playlist.m3u", headers=headers)

    def catchup(self, path="1/7.ts", query=None, token=TOKEN, method="GET"):
        if query is None:
            start = int(time.time()) - 7200
            query = f"start={start}&end={start + 3600}"
        return self.request(method, f"/feed/{token}/catchup/{path}?{query}")

    def set_token(self, token):
        with self.env.db.conn() as c:
            c.execute("UPDATE feed_tokens SET token = ? WHERE id = 1", (token,))

    def test_the_file_holds_no_token_and_the_reader_gets_their_own(self):
        text = self.built()
        first = text.partition("\n")[0]
        match = re.fullmatch(r"#EXTM3U ([0-9a-f]{64}) 0000000001", first)
        self.assertTrue(match, first)
        self.assertNotIn(self.TOKEN, text)
        self.assertNotIn("S3cret/pw", text.partition("/live/")[0])
        resp, body = self.fetch()
        served = body.decode()
        self.assertEqual(served.partition("\n")[0], "#EXTM3U")
        self.assertNotIn(match[1], served)
        self.assertIn(
            f'catchup-source="https://aio.example/feed/{self.TOKEN}/catchup/1/7.ts'
            '?start={utc}&end={utcend}"',
            served,
        )
        # Upstream text is as it was built.
        rest = text.partition("\n")[2].replace(match[1], self.TOKEN)
        self.assertEqual(served.partition("\n")[2], rest)
        self.assertEqual(served.count(self.DECOY), 2)
        entry = next(e for e in m3u.parse(served.splitlines()) if e.attr("catchup-days") == "3")
        self.assertEqual(entry.attr("catchup"), "default")

    def test_length_and_etag_follow_the_token(self):
        seen = {}
        for token in ("a" * 16, "b" * 64, "c" * 90):
            self.set_token(token)
            resp, body = self.fetch(token)
            self.assertEqual(int(resp.headers["Content-Length"]), len(body))
            self.assertIn(f"/feed/{token}/catchup/1/7.ts".encode(), body)
            head, empty = self.fetch(token, method="HEAD")
            self.assertEqual((head.status, empty), (200, b""))
            self.assertEqual(head.headers["Content-Length"], resp.headers["Content-Length"])
            self.assertEqual(head.headers["ETag"], resp.headers["ETag"])
            unchanged, _ = self.fetch(token, headers={"If-None-Match": resp.headers["ETag"]})
            self.assertEqual(unchanged.status, 304)
            seen[resp.headers["ETag"]] = token
        self.assertEqual(len(seen), 3)

    def test_a_large_playlist_is_replaced_across_blocks(self):
        for n in range(20, 3020):
            key = f"xc:tv.example:8080:{n}"
            self.add_stream(1, n, key, f"xtream://1/{n}", {"_archive_days": "1"})
        self.build([f"xc:tv.example:8080:{n}" for n in range(20, 2000)])
        self.assertGreater(self.env.engine.playlist_path.stat().st_size, 512 * 1024)
        resp, body = self.fetch()
        self.assertEqual(int(resp.headers["Content-Length"]), len(body))
        self.assertEqual(body.count(f"/feed/{self.TOKEN}/catchup/".encode()), 1981)

    def test_a_placeholder_across_a_block_boundary_is_replaced(self):
        placeholder = b"f" * 64
        head = b"#EXTM3U " + placeholder + b" 0000000002\n"
        block = 256 * 1024
        for offset in (-64, -63, -1, 0):
            body = b"x" * (block + offset) + placeholder + b"y" * block + placeholder + b"\n"
            self.env.engine.playlist_path.write_bytes(head + body)
            resp, served = self.fetch()
            expected = b"#EXTM3U\n" + body.replace(placeholder, self.TOKEN.encode())
            self.assertEqual(served, expected, offset)
            self.assertEqual(int(resp.headers["Content-Length"]), len(served))

    def test_the_playlist_size_counts_the_token(self):
        self.set_token("c" * 90)
        self.env.engine.build_playlist()
        _, body = self.fetch("c" * 90)
        stats = self.env.db.get_kv("playlist_stats")
        # The served first line is shorter than the built one.
        built_first = len("#EXTM3U " + "f" * 64 + " 0000000001\n")
        self.assertEqual(stats["size_bytes"], len(body) + built_first - len("#EXTM3U\n"))

    def test_two_tokens_get_their_own_addresses(self):
        other = "second-consumer-token-000"
        with self.env.db.conn() as c:
            c.execute("INSERT INTO feed_tokens (token, created_at) VALUES (?, 1)", (other,))
        for token, foreign in ((self.TOKEN, other), (other, self.TOKEN)):
            _, body = self.fetch(token)
            self.assertIn(f"/feed/{token}/catchup/".encode(), body)
            self.assertNotIn(foreign.encode(), body)

    def test_an_old_plain_first_line_is_served_as_before(self):
        self.env.engine.playlist_path.write_bytes(b"#EXTM3U\n#EXTINF:-1,A\nhttps://a/1\n")
        resp, body = self.fetch()
        self.assertEqual(body, b"#EXTM3U\n#EXTINF:-1,A\nhttps://a/1\n")
        self.assertEqual(int(resp.headers["Content-Length"]), len(body))

    def test_the_redirect(self):
        for method in ("GET", "HEAD"):
            resp, body = self.catchup(method=method, query="start=1782928800&end=1782932400")
            self.assertEqual((resp.status, body), (302, b""))
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertEqual(
                resp.headers["Location"],
                "http://tv.example:8080/timeshift/me/S3cret%2Fpw/60/2026-07-01:20-00/7.ts",
            )
        self.assertEqual(self.catchup("1/7.m3u8")[0].status, 302)
        now = int(time.time())
        self.assertEqual(self.catchup(query=f"start={now + 30}&end={now + 999}")[0].status, 302)

    def test_every_refusal_is_a_404(self):
        bad = ["1/8.ts", "1/9.ts", "2/7.ts", "3/7.ts", "0/7.ts", "1/07.ts", "1/7.mp4", "1/7"]
        for path in [*bad, "1/" + "9" * 19 + ".ts"]:
            self.assertEqual(self.catchup(path)[0].status, 404, path)
        # A wrong token is refused before anything else is looked at.
        self.assertEqual(self.catchup(token="wrong" * 5)[0].status, 404)
        self.assertEqual(self.catchup(token="wrong" * 5, query="start=x")[0].status, 404)
        self.assertEqual(self.catchup(method="POST")[0].status, 404)
        db = self.env.db
        for change, undo in (
            ("UPDATE sources SET enabled = 0", "UPDATE sources SET enabled = 1"),
            ("DELETE FROM selections", None),
        ):
            with db.conn() as c:
                c.execute(change)
            self.assertEqual(self.catchup()[0].status, 404, change)
            if undo:
                with db.conn() as c:
                    c.execute(undo)
                self.assertEqual(self.catchup()[0].status, 302)

    def test_a_switched_off_or_archiveless_stream_is_a_404(self):
        db = self.env.db
        signature = m3u.signature_key("xtream://1/7", [])
        with db.conn() as c:
            c.execute("INSERT INTO stream_prefs VALUES (?, ?, 0, 0)", (self.KEY, signature))
        self.assertEqual(self.catchup()[0].status, 404)
        with db.conn() as c:
            c.execute("DELETE FROM stream_prefs")
            c.execute("UPDATE streams SET attrs = '{}' WHERE url = 'xtream://1/7'")
        self.assertEqual(self.catchup()[0].status, 404)

    def test_bad_times_are_a_400(self):
        now = int(time.time())
        for query in (
            "",
            "start=&end=",
            f"start={now - 100}",
            f"end={now}",
            f"start={now - 100}&end={now - 100}",
            f"start={now - 100}&end={now - 200}",
            f"start=946684799&end={now}",
            f"start={now + 3600}&end={now + 7200}",
            f"start={now - 100}&end=1e12",
            f"start={now - 100}&end={'9' * 12}",
            f"start=-5&end={now}",
            f"start=%D9%A1&end={now}",
            f"start={now - 100}%20&end={now}",
            "start={utc}&end={utcend}",
        ):
            self.assertEqual(self.catchup(query=query)[0].status, 400, query)

    def test_the_log_names_no_ids_times_token_or_address(self):
        self.log_stream.seek(0)
        self.log_stream.truncate()
        self.catchup(query="start=1782928800&end=1782932400")
        line = self.log_stream.getvalue()
        self.assertIn("GET /feed/***/catchup 302", line)
        for secret in (self.TOKEN, "1782928800", "/1/7", "timeshift", "S3cret"):
            self.assertNotIn(secret, line)

    def test_without_public_url_catch_up_is_off_and_warned_about(self):
        self.without_public_url()
        text = self.built()
        self.assertEqual(text.partition("\n")[0], "#EXTM3U")
        self.assertNotIn("catchup-source", text)
        self.assertNotIn("_archive_days", text)
        self.assertEqual(self.catchup()[0].status, 404)
        db = self.env.db
        self.assertEqual(db.get_kv("playlist_stats")["catchup_off"], 1)
        self.assertEqual(db.get_kv("catchup"), {"id:decoy": 5})
        _, body = self.request("GET", "/api/overview", cookie=self.login())
        overview = json.loads(body)
        self.assertIn(
            "Catch-up is off for 1 channel because PUBLIC_URL is not set.",
            overview["feed_warnings"],
        )
        self.assertNotIn("catchup_off", overview["playlist"])

    def test_the_api_reports_the_days(self):
        cookie = self.login()
        _, body = self.request("GET", "/api/epg", cookie=cookie)
        days = {r["key"]: r["catchup"] for r in json.loads(body)["channels"]}
        self.assertEqual(days, {self.KEY: 3, "xc:tv.example:8080:8": 0, "id:decoy": 5})
        _, body = self.request("GET", f"/api/channel?key={quote(self.KEY)}", cookie=cookie)
        self.assertEqual([s["catchup_days"] for s in json.loads(body)["feed_streams"]], [3])


if __name__ == "__main__":
    unittest.main()
