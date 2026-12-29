import calendar
import errno
import gzip
import itertools
import json
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from aiolineup import fetch, xmltv
from tests.helpers import guide, write_gz

MiB = 1024 * 1024


def ts(s: str) -> str:
    return s + " +0000"


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _guide(self):
        return guide(
            {
                "Keep.us": [(ts("20260101100000"), ts("20260101110000"), "Kept show")],
                "Drop.us": [(ts("20260101100000"), ts("20260101110000"), "Dropped")] * 3,
            }
        )

    def test_plain_and_gzip_give_same_result(self):
        plain = self.dir / "g.xml"
        plain.write_text(self._guide())
        gz = write_gz(self.dir / "g.xml.gz", self._guide())
        for raw in (plain, gz):
            frag = self.dir / "frag.xml"
            r = xmltv.scan(raw, {"keep.us"}, frag, 10 * MiB)
            self.assertEqual(r.kept, 1)
            self.assertEqual(r.index["drop.us"].programmes, 3)
            self.assertEqual(r.index["keep.us"].display_name, "Keep.us name")
            root = ET.parse(frag).getroot()
            self.assertEqual([p.get("channel") for p in root], ["Keep.us"])
            self.assertEqual(root[0].findtext("desc"), "About Kept show & more")

    def test_schedule_keeps_every_channel_inside_48_hours(self):
        now = calendar.timegm((2026, 1, 1, 12, 0, 0))
        text = guide(
            {
                "A.us": [
                    (ts("20260101100000"), ts("20260101110000"), "Ended"),
                    (ts("20260101113000"), ts("20260101123000"), "On\tair\n now"),
                    (ts("20260103115900"), ts("20260103130000"), "Edge"),
                    (ts("20260103120000"), ts("20260103130000"), "Too late"),
                ],
                "B.us": [(ts("20260101120000"), ts("20260101130000"), "Other")],
                "Odd&#10;id\tx.us": [(ts("20260101120000"), ts("20260101130000"), "Odd")],
            }
        )
        raw = self.dir / "g.xml"
        raw.write_text(text, encoding="utf-8")
        sched = self.dir / "s.jsonl"
        xmltv.scan(raw, set(), self.dir / "f.xml", 10 * MiB, schedule_path=sched, now=now)
        rows = [json.loads(line) for line in sched.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r[3] for r in rows], ["On air now", "Edge", "Other", "Odd"])
        self.assertEqual(rows[0][:3], ["a.us", now - 1800, now + 1800])
        # XML turns a literal tab in an attribute into a space; &#10; stays a newline.
        self.assertEqual(rows[3][0], "odd\nid x.us")

    def test_time_span_is_kept_for_every_id_not_only_wanted_ones(self):
        raw = self.dir / "g.xml"
        raw.write_text(self._guide(), encoding="utf-8")
        for wanted in ({"keep.us"}, set()):
            res = xmltv.scan(raw, wanted, self.dir / "f.xml", 10 * MiB)
            for cid in ("keep.us", "drop.us"):
                entry = res.index[cid]
                self.assertEqual(entry.first_start, calendar.timegm((2026, 1, 1, 10, 0, 0)), cid)
                self.assertEqual(entry.last_stop, calendar.timegm((2026, 1, 1, 11, 0, 0)), cid)

    def test_scan_wraps_input_open_errors(self):
        with self.assertRaisesRegex(xmltv.GuideError, "Could not read guide"):
            xmltv.scan(self.dir / "missing.xml", set(), self.dir / "f.xml", 10 * MiB)

    def test_scan_normalizes_reversed_times_and_skips_nonpositive_schedule_rows(self):
        now = calendar.timegm((2026, 1, 1, 12, 0, 0))
        raw = self.dir / "g.xml"
        raw.write_text(
            guide(
                {
                    "A": [(ts("20260101140000"), ts("20260101130000"), "Reversed")],
                    "B": [(ts("20260101150000"), ts("20260101150000"), "Zero duration")],
                }
            )
        )
        sched = self.dir / "s.jsonl"
        result = xmltv.scan(raw, set(), self.dir / "f.xml", 10 * MiB, schedule_path=sched, now=now)
        self.assertEqual(sched.read_text(), "")
        self.assertEqual(result.index["a"].last_stop, now + 7200)

    def test_invalid_documents(self):
        cases = {
            "html": "<html><body>not found</body></html>",
            "truncated": self._guide()[:-40],
            "empty": "",
            "garbage": "\x00\x01 nope",
        }
        for name, text in cases.items():
            with self.subTest(name):
                p = self.dir / f"{name}.xml"
                p.write_text(text)
                with self.assertRaises(xmltv.GuideError):
                    xmltv.scan(p, set(), self.dir / "f.xml", 10 * MiB)

    def test_truncated_gzip(self):
        gz = write_gz(self.dir / "g.gz", self._guide())
        data = gz.read_bytes()
        gz.write_bytes(data[: len(data) // 2])
        with self.assertRaises(xmltv.GuideError):
            xmltv.scan(gz, set(), self.dir / "f.xml", 10 * MiB)

    def test_corrupt_deflate_data(self):
        gz = write_gz(self.dir / "g.gz", self._guide())
        data = bytearray(gz.read_bytes())
        for i in range(10, 40):  # keep the gzip header, garble the deflate stream
            data[i] ^= 0xFF
        gz.write_bytes(bytes(data))
        with self.assertRaises(xmltv.GuideError):
            xmltv.scan(gz, set(), self.dir / "f.xml", 10 * MiB)

    def test_decompressed_size_limit(self):
        big = guide({"A.us": [(ts("20260101100000"), ts("20260101110000"), "x" * 1000)] * 3000})
        gz = write_gz(self.dir / "big.gz", big)
        self.assertLess(gz.stat().st_size, 200_000)  # compresses extremely well
        with self.assertRaisesRegex(fetch.FetchError, "Decompressed size exceeds"):
            xmltv.scan(gz, set(), self.dir / "f.xml", 1 * MiB)

    def test_entity_expansion_bomb_is_rejected(self):
        bomb = '<?xml version="1.0"?>\n<!DOCTYPE tv [<!ENTITY a "aaaaaaaaaa">'
        prev = "a"
        for i in range(1, 10):
            bomb += f'<!ENTITY a{i} "{("&" + prev + ";") * 10}">'
            prev = f"a{i}"
        bomb += f']>\n<tv><channel id="x"><display-name>&{prev};</display-name></channel></tv>'
        p = self.dir / "bomb.xml"
        p.write_text(bomb)
        with self.assertRaises(xmltv.GuideError):
            xmltv.scan(p, set(), self.dir / "f.xml", 10 * MiB)

    def test_external_entities_not_resolved(self):
        secret = self.dir / "secret.txt"
        secret.write_text("TOPSECRET")
        doc = (
            f'<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY x SYSTEM "file://{secret}">]>'
            '<tv><channel id="c"><display-name>&x;</display-name></channel></tv>'
        )
        p = self.dir / "xxe.xml"
        p.write_text(doc)
        try:
            r = xmltv.scan(p, set(), self.dir / "f.xml", 10 * MiB)
        except xmltv.GuideError:
            return
        self.assertNotIn("TOPSECRET", r.index["c"].display_name)


class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_failed_gzip_swap_restores_plain_guide_and_cleans_up(self):
        out_xml, out_gz = self.dir / "guide.xml", self.dir / "guide.xml.gz"
        replace = xmltv.os.replace
        for existing, restore_fails in ((True, False), (False, False), (True, True)):
            with self.subTest(existing=existing, restore_fails=restore_fails):
                if existing:
                    out_xml.write_bytes(b"old XML")
                    out_gz.write_bytes(b"old gzip")
                else:
                    out_xml.unlink(missing_ok=True)
                    out_gz.unlink(missing_ok=True)

                def fail_replace(a, b, restore_fails=restore_fails):
                    if b == out_gz:
                        raise OSError("gzip swap failed")
                    if restore_fails and out_xml.exists() and out_xml.read_bytes() != b"old XML":
                        raise OSError("restore failed")
                    replace(a, b)

                with (
                    mock.patch.object(xmltv.os, "replace", fail_replace),
                    self.assertRaisesRegex(OSError, "gzip swap failed"),
                ):
                    xmltv.assemble([], {}, [], out_xml, out_gz, not_before=None, not_after=None)
                if existing and not restore_fails:
                    self.assertEqual(out_xml.read_bytes(), b"old XML")
                    self.assertEqual(out_gz.read_bytes(), b"old gzip")
                elif not existing:
                    self.assertFalse(out_xml.exists())
                self.assertEqual(
                    set(self.dir.iterdir()),
                    ({out_xml, out_gz} if not restore_fails else {out_xml}) if existing else set(),
                )

    def test_publishes_without_hard_links_and_never_leaves_a_stale_gzip(self):
        out_xml, out_gz = self.dir / "guide.xml", self.dir / "guide.xml.gz"
        previous = self.dir / "guide.xml.previous"
        replace = xmltv.os.replace
        unlink = Path.unlink
        # Some SMB and FUSE mounts answer with a plain OSError, not PermissionError.
        no_links = OSError(errno.EOPNOTSUPP, "no links")

        def keep_gzip(path, *args, **kwargs):
            if path == out_gz:
                raise OSError("remove failed")
            unlink(path, *args, **kwargs)

        for gzip_fails, remove_fails in ((False, False), (True, False), (True, True)):
            with self.subTest(gzip_fails=gzip_fails, remove_fails=remove_fails):
                out_xml.write_bytes(b"old XML")
                out_gz.write_bytes(b"old gzip")
                copied = []

                def watch_gzip(a, b, gzip_fails=gzip_fails, copied=copied):
                    if b == out_gz:
                        copied.append(previous.exists())
                        if gzip_fails:
                            raise OSError("gzip swap failed")
                    replace(a, b)

                raises = (
                    self.assertRaisesRegex(OSError, "gzip swap failed")
                    if gzip_fails
                    else nullcontext()
                )
                with (
                    mock.patch.object(xmltv.os, "link", side_effect=no_links),
                    mock.patch.object(xmltv.os, "replace", watch_gzip),
                    mock.patch.object(Path, "unlink", keep_gzip if remove_fails else unlink),
                    self.assertLogs(xmltv.log, "WARNING"),
                    raises,
                ):
                    xmltv.assemble([], {}, [], out_xml, out_gz, not_before=None, not_after=None)
                self.assertEqual(copied, [False])  # the old guide is never copied instead
                self.assertTrue(out_xml.read_bytes().endswith(b"</tv>\n"))
                if not gzip_fails:
                    self.assertEqual(gzip.decompress(out_gz.read_bytes()), out_xml.read_bytes())
                left = {out_xml} if gzip_fails and not remove_fails else {out_xml, out_gz}
                self.assertEqual(set(self.dir.iterdir()), left)

    def test_assembly_accepts_reversed_times_using_start_as_stop(self):
        raw = self.dir / "g.xml"
        raw.write_text(guide({"A": [(ts("20260101140000"), ts("20260101120000"), "Show")]}))
        stats = xmltv.assemble(
            [(1, raw)],
            {(1, "a"): ["out"]},
            [xmltv.OutputChannel("out", "A")],
            self.dir / "out.xml",
            self.dir / "out.xml.gz",
            not_before=calendar.timegm((2026, 1, 1, 13, 0, 0)),
            not_after=None,
        )
        self.assertEqual(stats.programmes, 1)

    def test_cleanup_error_preserves_swap_error_and_removes_other_files(self):
        out_xml, out_gz = self.dir / "guide.xml", self.dir / "guide.xml.gz"
        out_xml.write_bytes(b"old XML")
        out_gz.write_bytes(b"old gzip")
        replace = xmltv.os.replace
        unlink = Path.unlink

        def fail_replace(a, b):
            if b == out_gz or a.name.endswith(".previous"):
                raise OSError("swap failed")
            replace(a, b)

        def fail_unlink(path, *args, **kwargs):
            if path.name == "guide.xml.gz.tmp":
                raise OSError("cleanup failed")
            unlink(path, *args, **kwargs)

        with (
            mock.patch.object(xmltv.os, "replace", fail_replace),
            mock.patch.object(Path, "unlink", fail_unlink),
            self.assertRaisesRegex(OSError, "swap failed"),
        ):
            xmltv.assemble([], {}, [], out_xml, out_gz, not_before=None, not_after=None)
        self.assertFalse(out_xml.with_name("guide.xml.previous").exists())

    def test_published_guide_reports_success_if_rollback_link_cannot_be_removed(self):
        out_xml, out_gz = self.dir / "synthetic-guide-key.xml", self.dir / "guide.xml.gz"
        out_xml.write_bytes(b"old XML")
        previous = out_xml.with_suffix(".xml.previous")
        unlink = Path.unlink

        def fail_unlink(path, *args, **kwargs):
            if path == previous and previous.exists():
                raise OSError("synthetic-cleanup-secret")
            unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_unlink),
            self.assertLogs(xmltv.log, "DEBUG") as logs,
        ):
            stats = xmltv.assemble([], {}, [], out_xml, out_gz, not_before=None, not_after=None)
        self.assertEqual(len(logs.output), 1)
        self.assertRegex(
            logs.output[0],
            r"^WARNING:aiolineup\.xmltv:could not remove guide file: I/O at xmltv\.py:\d+$",
        )
        self.assertEqual(stats.size_bytes, out_xml.stat().st_size)
        self.assertEqual(stats.gz_size_bytes, out_gz.stat().st_size)

    def test_routes_rename_dedupe_and_window(self):
        frag1 = self.dir / "1.xml"
        frag1.write_text(
            guide(
                {
                    "rb.us": [
                        (ts("20260101100000"), ts("20260101110000"), "Show A"),
                        (
                            ts("20260101100000"),
                            ts("20260101110000"),
                            "Show A again",
                        ),  # duplicate start
                        (ts("20260101110000"), ts("20260101120000"), "Show B"),
                        (ts("20250101100000"), ts("20250101110000"), "Ancient"),
                        (ts("20300101100000"), ts("20300101110000"), "Far future"),
                    ],
                }
            )
        )
        frag2 = self.dir / "2.xml"
        frag2.write_text(
            guide({"rb.us": [(ts("20260101100000"), ts("20260101110000"), "Other source")]})
        )
        out, gz = self.dir / "epg.xml", self.dir / "epg.xml.gz"
        not_before = calendar.timegm((2025, 12, 31, 0, 0, 0))
        not_after = calendar.timegm((2026, 2, 1, 0, 0, 0))
        stats = xmltv.assemble(
            [(1, frag1), (2, frag2)],
            {(1, "rb.us"): ["RedBullTV.at@US", "RedBullTV.at@UK"]},  # source 2 not routed
            [
                xmltv.OutputChannel("RedBullTV.at@US", "Red Bull US", "https://l/x.png"),
                xmltv.OutputChannel("RedBullTV.at@UK", "Red Bull UK"),
                xmltv.OutputChannel("NoGuide.us", "No guide"),
            ],
            out,
            gz,
            not_before=not_before,
            not_after=not_after,
        )
        root = ET.parse(out).getroot()
        self.assertEqual(
            [c.get("id") for c in root.findall("channel")],
            ["RedBullTV.at@US", "RedBullTV.at@UK", "NoGuide.us"],
        )
        titles = [(p.get("channel"), p.findtext("title")) for p in root.findall("programme")]
        self.assertEqual(
            titles,
            [
                ("RedBullTV.at@US", "Show A"),
                ("RedBullTV.at@UK", "Show A"),
                ("RedBullTV.at@US", "Show B"),
                ("RedBullTV.at@UK", "Show B"),
            ],
        )
        self.assertEqual(stats.duplicates, 2)
        self.assertEqual(stats.outside_window, 2)
        self.assertTrue(gz.exists())
        self.assertFalse(list(self.dir.glob("*.tmp")))

    def test_parse_time(self):
        self.assertEqual(
            xmltv.parse_time("20260101120000 +0100"), calendar.timegm((2026, 1, 1, 11, 0, 0))
        )
        self.assertEqual(
            xmltv.parse_time("20260101120000 -02:30"), calendar.timegm((2026, 1, 1, 14, 30, 0))
        )
        self.assertEqual(xmltv.parse_time("202601011200"), calendar.timegm((2026, 1, 1, 12, 0, 0)))
        self.assertIsNone(xmltv.parse_time("garbage"))
        self.assertIsNone(xmltv.parse_time(None))


class HistoryTests(unittest.TestCase):
    NOW = calendar.timegm((2026, 6, 30, 12, 0, 0))
    HOUR, DAY = 3600, 86400

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def stamp(self, ago):
        return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(self.NOW - ago))

    def prog(self, ago, title, length=3600):
        return (self.stamp(ago), self.stamp(ago - length), title)

    def build(self, progs, days, limits=(10**6, 10**9), window_hours=6, targets=("a", "b")):
        """One guide id feeding `targets`; `days` maps a target to its archive days."""
        frag = self.dir / "f.xml"
        frag.write_text(guide({"g": progs}))
        history = None
        if days is not None:
            history = xmltv.History(
                {k: self.NOW - v * self.DAY for k, v in days.items()}, self.NOW, *limits
            )
        stats = xmltv.assemble(
            [(1, frag)],
            {(1, "g"): list(targets)},
            [xmltv.OutputChannel(t, t.upper()) for t in targets],
            self.dir / "e.xml",
            self.dir / "e.xml.gz",
            not_before=self.NOW - window_hours * self.HOUR,
            not_after=None,
            history=history,
        )
        self.assertFalse(list(self.dir.glob("*.tmp")))
        root = ET.parse(self.dir / "e.xml").getroot()
        out = [(p.get("channel"), p.findtext("title")) for p in root.findall("programme")]
        return stats, out

    def test_each_channel_on_one_guide_id_keeps_its_own_days(self):
        progs = [
            self.prog(80 * self.HOUR, "three"),
            self.prog(30 * self.HOUR, "one"),
            self.prog(-self.HOUR, "next"),
        ]
        stats, out = self.build(progs, {"a": 1 + 1, "b": 4})
        self.assertEqual(
            out, [("a", "next"), ("b", "next"), ("a", "one"), ("b", "one"), ("b", "three")]
        )
        self.assertEqual(stats.programmes, 5)
        self.assertEqual(stats.per_channel, {"a": 2, "b": 3})
        self.assertFalse(stats.history_cut)

    def test_output_without_archive_channels_is_unchanged(self):
        progs = [self.prog(80 * self.HOUR, "old"), self.prog(-self.HOUR, "next")]
        plain, _ = self.build(progs, None)
        before = (self.dir / "e.xml").read_bytes()
        stats, _ = self.build(progs, {})
        self.assertEqual((self.dir / "e.xml").read_bytes(), before)
        self.assertEqual(stats, plain)

    def test_the_newest_days_are_kept_at_the_programme_limit(self):
        # Three per day of age and per channel, listed oldest first.
        progs = [
            self.prog(d * self.DAY + h * self.HOUR, f"d{d}h{h}")
            for d in (3, 2, 1)
            for h in (7, 3, 1)
        ]
        stats, out = self.build(progs, {"a": 30, "b": 30}, limits=(13, 10**9), window_hours=0)
        titles = {t for _, t in out}
        self.assertEqual(titles, {f"d{d}h{h}" for d in (1, 2) for h in (1, 3, 7)})
        self.assertEqual(len(out), 12)
        self.assertEqual([t[:2] for _, t in out], ["d1"] * 6 + ["d2"] * 6)  # newest day first
        self.assertTrue(stats.history_cut)

    def test_the_newest_days_are_kept_at_the_size_limit(self):
        progs = [self.prog(d * self.DAY + self.HOUR, f"d{d}") for d in (3, 2, 1)]
        full, _ = self.build(progs, {"a": 30}, targets=("a",))
        self.assertFalse(full.history_cut)
        stats, out = self.build(progs, {"a": 30}, limits=(100, full.size_bytes - 1), targets=("a",))
        self.assertEqual(out, [("a", "d1"), ("a", "d2")])
        self.assertLess(stats.size_bytes, full.size_bytes)
        self.assertTrue(stats.history_cut)
        stats, out = self.build(progs, {"a": 30}, limits=(100, full.size_bytes), targets=("a",))
        self.assertEqual(len(out), 3)
        self.assertFalse(stats.history_cut)

    def test_a_day_past_a_limit_by_itself_ends_the_history(self):
        progs = [self.prog(2 * self.DAY + h * self.HOUR, f"big{h}") for h in range(1, 4)]
        progs += [self.prog(3 * self.DAY, "older"), self.prog(self.DAY, "newer")]
        stats, out = self.build(progs, {"a": 30}, limits=(2, 10**9), targets=("a",))
        self.assertEqual(out, [("a", "newer")])
        self.assertTrue(stats.history_cut)

    def test_one_start_in_window_and_history_is_written_once(self):
        start = self.stamp(10 * self.HOUR)
        short = (start, self.stamp(9 * self.HOUR), "short")  # ended before the window
        long = (start, self.stamp(self.HOUR), "long")  # still inside it
        for progs in ([short, long], [long, short]):
            stats, out = self.build(progs, {"a": 2}, targets=("a",))
            self.assertEqual(out, [("a", "long")])
            self.assertEqual((stats.programmes, stats.duplicates), (1, 1))
            self.assertEqual(stats.per_channel, {"a": 1})

    def test_repeats_within_history_are_dropped(self):
        stats, out = self.build(
            [self.prog(self.DAY, "one"), self.prog(self.DAY, "again")], {"a": 2}, targets=("a",)
        )
        self.assertEqual(out, [("a", "one")])
        self.assertEqual(stats.duplicates, 1)

    def test_a_repeat_of_a_window_programme_takes_no_room_from_history(self):
        start = self.stamp(10 * self.HOUR)
        short = (start, self.stamp(9 * self.HOUR), "short")
        long = (start, self.stamp(self.HOUR), "long")
        older = self.prog(self.DAY, "older")
        for progs in itertools.permutations([short, long, older]):
            stats, out = self.build(list(progs), {"a": 3}, limits=(2, 10**9), targets=("a",))
            self.assertEqual(out, [("a", "long"), ("a", "older")], progs)
            self.assertEqual((stats.duplicates, stats.history_cut), (1, False), progs)

    def test_long_programmes_that_started_before_the_archive_keep_their_own_days(self):
        progs = [self.prog(d * self.DAY, f"d{d}", length=(d - 29) * self.DAY) for d in (33, 32)]
        stats, out = self.build(progs, {"a": 30}, limits=(1, 10**9), targets=("a",))
        self.assertEqual(out, [("a", "d32")])

    def test_a_cut_short_temp_record_keeps_the_last_good_guide(self):
        progs = [self.prog(self.DAY, "one")]
        self.build(progs, {"a": 2}, targets=("a",))
        good = (self.dir / "e.xml").read_bytes()
        records = xmltv._Day.records

        def truncated(day):
            day.file.truncate(5)
            return records(day)

        with mock.patch.object(xmltv._Day, "records", truncated), self.assertRaises(OSError):
            self.build(progs, {"a": 2}, targets=("a",))
        self.assertEqual((self.dir / "e.xml").read_bytes(), good)
        self.assertFalse(list(self.dir.glob("*.tmp")))

    def test_a_failed_close_still_removes_every_temp_file(self):
        init = xmltv._Day.__init__

        def failing_close(day, path):
            init(day, path)
            close = day.file.close

            def fail():
                close()
                raise OSError(errno.ENOSPC, "full")

            day.file = mock.Mock(wraps=day.file, close=fail)

        progs = [self.prog(2 * self.DAY, "two"), self.prog(self.DAY, "one")]
        with mock.patch.object(xmltv._Day, "__init__", failing_close), self.assertLogs("aiolineup"):
            _, out = self.build(progs, {"a": 3}, targets=("a",))
        self.assertEqual(len(out), 2)


class MemoryTests(unittest.TestCase):
    """Peak memory must not grow with guide size (guards against tree-building regressions)."""

    def test_large_guide_constant_memory(self):
        import tracemalloc

        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            gz = d / "large.xml.gz"
            import gzip

            with gzip.open(gz, "wt", encoding="utf-8") as fh:
                fh.write("<tv>\n")
                for c in range(2000):
                    fh.write(
                        f'<channel id="c{c}.us"><display-name>Channel {c}</display-name></channel>\n'
                    )
                now = calendar.timegm((2026, 1, 1, 12, 0, 0))

                def stamp(t):  # real XMLTV timestamps, so schedule rows are written too
                    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))

                for i in range(24_000):  # ~40 MiB decompressed, all inside the schedule window
                    fh.write(
                        f'<programme start="{stamp(now + i)}" stop="{stamp(now + i + 1)}" channel="c{i % 2000}.us">'
                        f"<title>{f'Programme {i} '.ljust(200, 'x')}</title>"
                        f"<desc>{'lorem ipsum ' * 120}</desc></programme>\n"
                    )
                fh.write("</tv>\n")
            tracemalloc.start()
            try:
                r = xmltv.scan(
                    gz,
                    {"c1.us"},
                    d / "frag.xml",
                    1024 * MiB,
                    schedule_path=d / "sched.jsonl",
                    now=now,
                )
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertGreater(r.decompressed_bytes, 35 * MiB)
            self.assertEqual(r.kept, 12)
            with open(d / "sched.jsonl", encoding="utf-8") as sched:
                self.assertEqual(sum(1 for _ in sched), 24_000)
            # The scan itself needs about 1 MiB; anything kept per programme shows well above 4.
            self.assertLess(peak, 4 * MiB, f"peak traced memory {peak / MiB:.1f} MiB")


class DisplayNameTests(unittest.TestCase):
    def names(self, channels):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            xmltv.assemble(
                [], {}, channels, d / "e.xml", d / "e.xml.gz", not_before=None, not_after=None
            )
            root = ET.parse(d / "e.xml").getroot()
            return [c.findtext("display-name") for c in root.findall("channel")]

    def assert_unique_lookups(self, channels, shown):
        keys = [xmltv.name_key(n) for n in shown]
        self.assertEqual(len(set(keys)), len(keys))
        for ch, k in zip(channels, keys, strict=True):
            others = {xmltv.lookup_key(o.name) for o in channels if o is not ch}
            self.assertNotIn(k, others)

    def test_colliding_names_get_the_id_and_the_rest_stay(self):
        chans = [
            xmltv.OutputChannel("a", "Nova"),
            xmltv.OutputChannel("b", "NOVA_"),
            xmltv.OutputChannel("c", "Prima"),
        ]
        shown = self.names(chans)
        self.assertEqual(shown, ["Nova (a)", "NOVA_ (b)", "Prima"])
        self.assert_unique_lookups(chans, shown)

    def test_generated_suffix_never_collides_with_another_name(self):
        chans = [
            xmltv.OutputChannel("a", "Nova"),
            xmltv.OutputChannel("b", "Nova"),
            xmltv.OutputChannel("z", "Nova (a)"),
        ]
        self.assert_unique_lookups(chans, self.names(chans))

    def test_javascript_whitespace_and_long_titles_count_as_collisions(self):
        chans = [
            xmltv.OutputChannel("a", "News﻿HD"),
            xmltv.OutputChannel("b", "News HD"),
            xmltv.OutputChannel("c", "x" * 256),
            xmltv.OutputChannel("d", "x" * 256 + "X"),
        ]
        shown = self.names(chans)
        self.assertNotEqual(xmltv.name_key(shown[0]), xmltv.name_key(shown[1]))
        # AIOStreams matches on the first 256 characters, so these two collide as well.
        self.assert_unique_lookups(chans, shown)
        self.assertTrue(shown[2].endswith(" (c)"), shown[2][-10:])


if __name__ == "__main__":
    unittest.main()
