import gzip
import json
import time
import unittest
from pathlib import Path
from unittest import mock

from aiolineup import engine as engine_mod
from aiolineup import fetch, updates
from tests.helpers import TempEnv


def answering(body: bytes):
    def download(url, dest: Path, **kwargs):
        dest.write_bytes(body)

    return mock.patch.object(fetch, "download_to_file", download)


class FetchLatestTests(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv()
        self.addCleanup(self.env.close)
        self.tmp = self.env.dir / "release.download"

    def latest(self, body: bytes) -> str:
        with answering(body):
            return updates.fetch_latest(self.tmp, timeout=1, allow_private=False)

    def test_reads_plain_and_gzipped_answers(self):
        body = json.dumps({"tag_name": "v1.10.0"}).encode()
        self.assertEqual(self.latest(body), "1.10.0")
        self.assertEqual(self.latest(gzip.compress(body)), "1.10.0")
        self.assertFalse(self.tmp.exists())

    def test_refuses_unusable_answers(self):
        for body in (
            b"",
            b"<html>",
            b"[]",
            b"{}",
            b'{"tag_name": 5}',
            b'{"tag_name": "v1.2.3-beta"}',
            b'{"tag_name": "1.2.3"}',  # its page is not at /v1.2.3
            b'{"tag_name": "v01.2.3"}',
            b'{"tag_name": "v1.2.3/../../x"}',
            b"\x1f\x8bbroken",
            gzip.compress(b" " * (updates.MAX_BYTES + 1)),
        ):
            with self.subTest(body=body[:40]), self.assertRaises(fetch.FetchError):
                self.latest(body)
            self.assertFalse(self.tmp.exists())

    def test_unexpected_304_is_a_failed_check(self):
        with (
            mock.patch.object(fetch, "download_to_file", side_effect=fetch.NotModified),
            self.assertRaises(fetch.FetchError),
        ):
            updates.fetch_latest(self.tmp, timeout=1, allow_private=False)


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(UPDATE_CHECK="")  # unset means on
        self.addCleanup(self.env.close)
        version = mock.patch.object(engine_mod, "__version__", "1.9.0")
        version.start()
        self.addCleanup(version.stop)

    def store(self, latest, checked_at=None):
        self.env.db.set_kv(
            "update_check", {"checked_at": checked_at or time.time(), "latest": latest}
        )

    def test_only_a_newer_release_is_an_update(self):
        self.assertIsNone(self.env.engine.available_update())
        for latest, expected in (
            ("1.10.0", "1.10.0"),  # numbers, not text
            ("1.9.0", None),
            ("1.8.9", None),
            (None, None),
        ):
            self.store(latest)
            self.assertEqual(self.env.engine.available_update(), expected, latest)

    def test_failed_check_keeps_the_last_answer_and_waits_a_day(self):
        self.store("2.0.0", checked_at=1)
        engine = self.env.reopen()
        self.assertTrue(engine._update_check_due())
        with (
            mock.patch.object(
                updates, "fetch_latest", side_effect=fetch.FetchError("synthetic-release-key")
            ),
            self.assertLogs("aiolineup", "DEBUG") as logs,
        ):
            engine.check_for_update()
        self.assertEqual(logs.output, ["WARNING:aiolineup:update check failed: fetch"])
        self.assertEqual(engine.available_update(), "2.0.0")
        self.assertFalse(engine._update_check_due())
        self.assertFalse(self.env.reopen()._update_check_due())  # a restart does not ask again

    def test_worker_checks_when_due(self):
        engine = self.env.engine
        with (
            mock.patch.object(updates, "fetch_latest", return_value="2.0.0") as asked,
            mock.patch.object(engine, "_execute"),
        ):
            engine.start()
            deadline = time.time() + 3
            while time.time() < deadline and not engine.available_update():
                time.sleep(0.02)
            engine.stop()
            engine._thread.join(3)
        self.assertEqual(engine.available_update(), "2.0.0")
        asked.assert_called_once()

    def test_failing_job_does_not_repeat_or_block_the_check(self):
        engine = self.env.engine
        locked = []

        def lookup(*args, **kwargs):
            locked.append(engine.job_lock.locked())
            return "2.0.0"

        with (
            mock.patch.object(updates, "fetch_latest", side_effect=lookup),
            mock.patch.object(engine, "_execute", side_effect=OSError("disk")) as execute,
            self.assertLogs("aiolineup", "ERROR"),
        ):
            engine.start()
            time.sleep(0.5)
            engine.stop()
            engine._thread.join(3)
        self.assertEqual(locked, [False])  # one lookup, and an import could run meanwhile
        self.assertLessEqual(execute.call_count, 2)

    def test_disabled(self):
        env = TempEnv(UPDATE_CHECK="false")
        self.addCleanup(env.close)
        env.db.set_kv("update_check", {"checked_at": 1, "latest": "9.0.0"})
        engine = env.reopen()
        self.assertFalse(engine._update_check_due())
        self.assertIsNone(engine.available_update())
