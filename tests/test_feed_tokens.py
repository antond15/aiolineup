import contextlib
import json
import os
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from aiolineup import backup, config, feed_tokens
from aiolineup.db import Database
from tests.helpers import TempEnv
from tests.test_web import WebCase

ENV_TOKEN = "feedtoken_0123456789"  # what TempEnv sets as FEED_TOKEN
BASE = "https://iptv.example.com"


class TokenStoreTests(unittest.TestCase):
    """A replaced token stays dead because the database row is the only thing a feed request is
    checked against, and nothing overwrites an existing row at a start."""

    def setUp(self):
        self.env = TempEnv()
        self.addCleanup(self.env.close)
        self.file = self.env.dir / "feed_token"

    def start(self, token: str = "") -> str:
        """What a start with this FEED_TOKEN leaves as the feed token."""
        with mock.patch.dict(os.environ, FEED_TOKEN=token):
            feed_tokens.ensure(self.env.db, config.load())
        return self.token()

    def token(self) -> str:
        rows = self.env.db.query("SELECT token FROM feed_tokens")
        self.assertEqual(len(rows), 1)
        return rows[0]["token"]

    def forget(self) -> None:
        with self.env.db.conn() as c:
            c.execute("DELETE FROM feed_tokens")

    def replace(self) -> str:
        row = feed_tokens.current(self.env.db)
        new = feed_tokens.replace(self.env.db, self.env.cfg, row["id"], row["created_at"])
        self.assertEqual(new, self.token())
        return new

    def test_the_first_token_comes_from_the_variable_then_the_file_then_is_generated(self):
        self.file.write_text("token_from_the_file_1\n")
        self.forget()
        self.assertEqual(self.start("token_from_the_env_1"), "token_from_the_env_1")
        self.assertFalse(self.file.exists())  # not the token in use
        self.file.write_text("token_from_the_file_1\n")
        self.forget()
        self.assertEqual(self.start(), "token_from_the_file_1")
        self.assertTrue(self.file.exists())  # an older version would still find it
        self.file.write_text("")
        for _ in ("empty file", "no file"):  # the first start deletes the empty one
            self.forget()
            self.assertRegex(self.start(), r"^[0-9a-f]{64}$")
            self.assertFalse(self.file.exists())

    def test_a_replaced_token_never_comes_back_at_a_start(self):
        self.file.write_text(ENV_TOKEN)
        new = self.replace()
        self.assertRegex(new, r"^[0-9a-f]{64}$")
        self.assertFalse(self.file.exists())
        self.assertEqual(self.start(ENV_TOKEN), new)
        self.file.write_text(ENV_TOKEN)
        self.assertEqual(self.start(), new)
        self.assertFalse(self.file.exists())  # as after a crash before the file was deleted
        self.assertIsNone(feed_tokens.match(self.env.db, ENV_TOKEN))
        self.assertIsNotNone(feed_tokens.match(self.env.db, new))

    def test_a_file_that_cannot_be_removed_does_not_undo_the_replacement(self):
        self.file.mkdir()  # unlink fails
        with self.assertLogs("aiolineup", "WARNING") as logs:
            new = self.replace()
            self.assertEqual(self.start(), new)
        self.assertNotIn(new, "".join(logs.output))

    def test_an_invalid_variable_stops_only_a_start_that_needs_it(self):
        bad = ("a" * 15, "a" * 15 + "á", "a" * 15 + "٣", "a" * 15 + "/", "a" * 8 + "\n" + "a" * 8)
        for token in bad:
            with self.subTest(token):
                self.assertEqual(self.start(token), ENV_TOKEN)
        self.forget()
        for token in bad:
            with self.subTest(token), self.assertRaisesRegex(SystemExit, "FEED_TOKEN") as caught:
                self.start(token)
            self.assertNotIn(token, str(caught.exception))
            self.assertIsNone(self.env.db.one("SELECT 1 FROM feed_tokens"))
        for token in ("aB3-" * 4, "aB3_" * 4, "_" * 16, "-" * 16):
            with self.subTest(token):
                self.assertEqual(self.start(token), token)
                self.forget()

    def test_a_replacement_differs_in_time_even_when_the_clock_goes_back(self):
        before = feed_tokens.current(self.env.db)["created_at"]
        with mock.patch.object(feed_tokens.time, "time", return_value=before - 3600):
            self.replace()
        self.assertGreater(feed_tokens.current(self.env.db)["created_at"], before)

    def test_only_the_token_the_caller_saw_is_replaced(self):
        row = feed_tokens.current(self.env.db)
        good = (row["id"], row["created_at"])
        for pair in (
            (None, None),
            (row["id"], None),
            (row["id"], row["created_at"] + 1),
            (row["id"] + 1, row["created_at"]),
            (10**400, row["created_at"]),
            (row["id"], float("nan")),
            ("1", str(row["created_at"])),
            ([], {}),
        ):
            with self.subTest(pair):
                self.assertIsNone(feed_tokens.replace(self.env.db, self.env.cfg, *pair))
        self.assertEqual(self.token(), ENV_TOKEN)
        new = feed_tokens.replace(self.env.db, self.env.cfg, *good)
        self.assertIsNone(feed_tokens.replace(self.env.db, self.env.cfg, *good))
        self.assertEqual(self.token(), new)

    def test_simultaneous_replacements_succeed_once(self):
        row = feed_tokens.current(self.env.db)
        gate = threading.Barrier(4)

        def attempt(_):
            gate.wait()
            try:
                return feed_tokens.replace(self.env.db, self.env.cfg, row["id"], row["created_at"])
            finally:
                self.env.db.close()

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(attempt, range(4))).count(None), 3)

    def test_simultaneous_first_starts_agree_on_one_token(self):
        self.forget()
        gate = threading.Barrier(4)
        with mock.patch.dict(os.environ, FEED_TOKEN=""):
            cfg = config.load()

        def start(_):
            db = Database(self.env.cfg.db_path)
            try:
                gate.wait()
                feed_tokens.ensure(db, cfg)
                return feed_tokens.current(db)["token"]
            finally:
                db.close()

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(set(pool.map(start, range(4))), {self.token()})

    def test_a_replacement_is_synced_to_the_disk(self):
        conn = self.env.db.conn()
        with feed_tokens._durable(self.env.db) as c:
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL
        with contextlib.suppress(ZeroDivisionError), feed_tokens._durable(self.env.db):
            raise ZeroDivisionError
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_a_backup_neither_holds_nor_changes_the_token(self):
        with open(self.env.dir / "b.json", "w+b") as fh:
            backup.export(self.env.db, fh)
            fh.seek(0)
            text = fh.read()
        self.assertNotIn(ENV_TOKEN.encode(), text)
        new = self.replace()
        backup.apply(self.env.engine, backup.check(json.loads(text)))
        self.assertEqual(self.token(), new)

    def test_the_database_files_are_private(self):
        path = self.env.cfg.db_path
        self.env.db.close()
        path.chmod(0o644)
        self.env.reopen()
        self.replace()
        for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
            with self.subTest(name):
                self.assertEqual(stat.S_IMODE((path.parent / name).stat().st_mode), 0o600)


class FeedTokenApiTests(WebCase):
    def setUp(self):
        self.db = self.env.db
        with self.db.conn() as c:
            c.execute("DELETE FROM feed_tokens")
            c.execute("DELETE FROM kv WHERE key = 'settings'")
        feed_tokens.ensure(self.db, self.env.cfg)
        patch = mock.patch.object(self.server.app, "cfg", self.with_public_url())
        patch.start()
        self.addCleanup(patch.stop)
        path = self.env.engine.playlist_path
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_bytes(b"#EXTM3U\n#EXTINF:-1,One\nhttps://s/1\n")

    def with_public_url(self):
        with mock.patch.dict(os.environ, PUBLIC_URL=BASE):
            return config.load()

    def advertise(self) -> None:
        self.db.set_kv("settings", {"playlist_epg_header": True})

    def feed(self, token: str, name: str = "playlist.m3u", method: str = "GET", **headers):
        return self.request(method, f"/feed/{token}/{name}", headers=headers)

    def shown(self, cookie: str) -> dict:
        return json.loads(self.request("GET", "/api/settings", cookie=cookie)[1])["feed_token"]

    def replace(self, cookie: str | None, body, **headers):
        headers = headers or {"X-Requested-With": "aiolineup"}
        return self.request("POST", "/api/feed-token", body, headers, cookie)

    def test_replacing_needs_a_session_and_the_csrf_header(self):
        cookie = self.login()
        body = self.shown(cookie)
        self.assertEqual(self.replace(None, body)[0].status, 401)
        self.assertEqual(self.replace(cookie, body, Accept="*/*")[0].status, 403)
        resp, _ = self.replace(
            cookie, body, **{"X-Requested-With": "aiolineup", "Origin": "https://evil.example"}
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.feed(ENV_TOKEN)[0].status, 200)

    def test_the_old_links_stop_at_once_and_the_new_ones_work(self):
        cookie = self.login()
        body = self.shown(cookie)
        resp, data = self.replace(cookie, body)
        self.assertEqual(resp.status, 200)
        feeds = json.loads(data)["feeds"]
        new = feeds["playlist"].removeprefix(f"{BASE}/feed/").removesuffix("/playlist.m3u")
        self.assertRegex(new, r"^[0-9a-f]{64}$")
        for name in ("playlist.m3u", "epg.xml", "epg.xml.gz"):
            with self.subTest(name):
                self.assertEqual(self.feed(ENV_TOKEN, name)[0].status, 404)
                self.assertEqual(self.feed(new, name)[0].status, 200)
        overview = json.loads(self.request("GET", "/api/overview", cookie=cookie)[1])
        self.assertEqual(overview["feeds"], feeds)
        # The same request again (a second tab, a retry) keeps the links just handed out.
        self.assertEqual(self.replace(cookie, body)[0].status, 409)
        self.assertEqual(self.feed(new)[0].status, 200)
        logs = self.log_stream.getvalue()
        self.assertIn("POST /api/feed-token 200", logs)
        self.assertNotIn(new, logs)

    def test_settings_name_the_token_without_showing_it(self):
        _, data = self.request("GET", "/api/settings", cookie=self.login())
        self.assertNotIn(ENV_TOKEN.encode(), data)

    def test_each_reader_gets_its_own_token_in_the_playlist(self):
        self.advertise()
        other = "second_consumer_token_1"
        with self.db.conn() as c:
            c.execute("INSERT INTO feed_tokens (token, created_at) VALUES (?, 1)", (other,))
        body = self.env.engine.playlist_path.read_bytes().split(b"\n", 1)[1]
        tags = set()
        for token in (ENV_TOKEN, other):
            first = f'#EXTM3U x-tvg-url="{BASE}/feed/{token}/epg.xml"\n'.encode()
            resp, data = self.feed(token)
            self.assertEqual(data, first + body)
            self.assertEqual(resp.getheader("Cache-Control"), "private, no-cache")
            tags.add(resp.getheader("ETag"))
            head, _ = self.feed(token, method="HEAD")
            self.assertEqual(head.getheader("Content-Length"), str(len(first + body)))
        self.assertEqual(len(tags), 2)

    def test_the_guide_setting_applies_to_a_cached_playlist_at_once(self):
        resp, data = self.feed(ENV_TOKEN)
        self.assertTrue(data.startswith(b"#EXTM3U\n#EXTINF"), data[:40])
        tag = {"If-None-Match": resp.getheader("ETag")}
        self.assertEqual(self.feed(ENV_TOKEN, **tag)[0].status, 304)
        self.advertise()
        resp, data = self.feed(ENV_TOKEN, **tag)
        self.assertEqual(resp.status, 200)
        self.assertIn(b"x-tvg-url", data.split(b"\n", 1)[0])

    def test_a_token_in_an_older_playlist_file_is_never_sent(self):
        path = self.env.engine.playlist_path
        rest = "".join(f"#EXTINF:-1,Č{n}\nhttps://s/{n}\n" for n in range(40_000)).encode()
        path.write_bytes(f'#EXTM3U x-tvg-url="{BASE}/feed/leaked_token/epg.xml"\n'.encode() + rest)
        for sendfile in (True, False):
            with self.subTest(sendfile=sendfile), contextlib.ExitStack() as stack:
                if not sendfile:
                    stack.enter_context(mock.patch("socket.socket.sendfile", side_effect=OSError))
                self.assertEqual(self.feed(ENV_TOKEN)[1], b"#EXTM3U\n" + rest)

    def test_the_built_playlist_file_holds_no_token(self):
        self.advertise()
        self.env.engine.build_playlist()
        self.assertTrue(self.env.engine.playlist_path.read_bytes().startswith(b"#EXTM3U\n"))


if __name__ == "__main__":
    unittest.main()
