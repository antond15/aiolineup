import io
import json
import unittest
from datetime import UTC, datetime

from aiolineup import m3u, xtream

SRC = {
    "url": "http://tv.example:8080/base",
    "username": "me@x",
    "password": "S3cret/p w?&",
    "account": json.dumps({"allowed_output_formats": ["m3u8", "ts"]}),
}


def reader(text: str, size: int = 3):
    """read(n) that hands out `size` characters at a time, so values straddle chunks."""
    stream = io.StringIO(text)
    return lambda n: stream.read(size)


class AddressTests(unittest.TestCase):
    def test_the_login_is_quoted_in_every_address(self):
        login = "username=me%40x&password=S3cret%2Fp%20w%3F%26"
        self.assertEqual(xtream.api_url(SRC), f"{SRC['url']}/player_api.php?{login}")
        self.assertEqual(
            xtream.api_url(SRC, "get_live_streams"),
            f"{SRC['url']}/player_api.php?{login}&action=get_live_streams",
        )
        self.assertEqual(xtream.guide_url(SRC), f"{SRC['url']}/xmltv.php?{login}")
        self.assertEqual(
            xtream.live_url(SRC, "7"),
            f"{SRC['url']}/live/me%40x/S3cret%2Fp%20w%3F%26/7.m3u8",
        )

    def test_a_live_address_is_mpeg_ts_without_hls(self):
        for account in (None, "{}", '{"allowed_output_formats": ["ts"]}'):
            self.assertTrue(xtream.live_url({**SRC, "account": account}, "7").endswith("/7.ts"))

    def test_redact_hides_the_password_in_both_forms(self):
        text = f"cannot open {xtream.api_url(SRC)} with {SRC['password']}"
        out = xtream.redact(text, SRC)
        self.assertNotIn("S3cret", out)
        self.assertEqual(out.count("***"), 2)
        for echoed in ("S3cret%2fp%20w%3f%26", "S3cret/p%20w%3F%26", "S3cret%2Fp+w%3F%26"):
            with self.subTest(echoed):
                self.assertEqual(xtream.redact(f"at /{echoed}/7", SRC), "at /***/7")


class ArchiveAddressTests(unittest.TestCase):
    SRC = {
        "url": "http://tv.example:8080/base",
        "username": "me/x?",
        "password": "S3cret%2F p w",
        "account": "{}",
        "timezone": "Europe/Prague",
    }
    LOGIN = "me%2Fx%3F/S3cret%252F%20p%20w"

    @staticmethod
    def at(*when: int) -> int:
        return int(datetime(*when, tzinfo=UTC).timestamp())

    def address(self, start: int, end: int, ext: str = "ts", **src) -> str:
        return xtream.archive_url({**self.SRC, **src}, "7", ext, start, end)

    def test_local_start_in_summer_and_winter(self):
        base = f"http://tv.example:8080/base/timeshift/{self.LOGIN}"
        summer = self.at(2026, 7, 1, 18, 0)
        self.assertEqual(self.address(summer, summer + 3600), f"{base}/60/2026-07-01:20-00/7.ts")
        winter = self.at(2026, 1, 1, 18, 0)
        self.assertEqual(self.address(winter, winter + 3600), f"{base}/60/2026-01-01:19-00/7.ts")

    def test_the_length_counts_from_the_floored_minute_and_is_bounded(self):
        start = self.at(2026, 1, 1, 18, 0, 59)
        self.assertIn("/2/2026-01-01:19-00/", self.address(start, start + 2))
        self.assertIn("/1/", self.address(start - 59, start - 58))
        self.assertIn("/2880/", self.address(start, start + 30 * 86400))

    def test_a_non_ascii_host_and_path_become_ascii(self):
        start = self.at(2026, 1, 1)
        for url, prefix in (
            ("https://télé.example/živě", "https://xn--tl-bjab.example/%C5%BEiv%C4%9B/timeshift/"),
            ("http://[2001:db8::1]:8080", "http://[2001:db8::1]:8080/timeshift/"),
        ):
            location = self.address(start, start + 60, url=url)
            self.assertTrue(location.startswith(prefix), location)
            self.assertTrue(location.isascii())

    def test_hls_only_when_mpeg_ts_is_not_allowed(self):
        for formats, ext in ((["m3u8", "ts"], "ts"), (["m3u8"], "m3u8"), ([], "ts")):
            account = json.dumps({"allowed_output_formats": formats})
            self.assertEqual(xtream.archive_ext({"account": account}), ext)


class TimeZoneTests(unittest.TestCase):
    """Safe because every start is converted from UTC, which has one local time in any zone."""

    def zone(self, own, account) -> tuple[str, bool]:
        zone, known = xtream.time_zone({"timezone": own, "account": account})
        return str(zone), known

    def test_the_admins_own_wins_then_the_reported_one_then_utc(self):
        reported = json.dumps({"timezone": "Europe/London"})
        self.assertEqual(self.zone("Europe/Prague", reported), ("Europe/Prague", True))
        self.assertEqual(self.zone(None, reported), ("Europe/London", True))
        self.assertEqual(self.zone(None, '{"timezone": "Asia/Calcutta"}')[1], True)
        for account in (None, "{}", '{"timezone": null}', '{"timezone": "GMT+2"}'):
            with self.subTest(account):
                self.assertEqual(self.zone(None, account), ("UTC", False))
                self.assertEqual(self.zone("Europe/Prague", account), ("Europe/Prague", True))

    def test_daylight_saving(self):
        zone, _ = xtream.time_zone({"timezone": "Europe/Prague", "account": None})
        for utc, local in (((1, 1, 19), 20), ((7, 1, 18), 20), ((10, 25, 0), 2), ((10, 25, 1), 2)):
            with self.subTest(utc):
                self.assertEqual(datetime(2026, *utc, tzinfo=UTC).astimezone(zone).hour, local)


class AccountTests(unittest.TestCase):
    def answer(self, **user):
        user = {"auth": 1, "status": "Active", "username": "me", "password": "pw", **user}
        return json.dumps({"user_info": user, "server_info": {"timezone": "Europe/Prague"}})

    def test_only_the_named_fields_are_kept(self):
        kept, refusal = xtream.account(
            self.answer(
                exp_date="1800000000",
                max_connections="2",
                allowed_output_formats=["M3U8", "ts", "bad one"],
            )
        )
        self.assertIsNone(refusal)
        self.assertEqual(
            kept,
            {
                "status": "Active",
                "exp_date": 1800000000,
                "max_connections": 2,
                "allowed_output_formats": ["m3u8", "ts"],
                "timezone": "Europe/Prague",
            },
        )

    def test_no_expiry(self):
        for value in (None, "", 0, "0", "soon"):
            self.assertIsNone(xtream.account(self.answer(exp_date=value))[0]["exp_date"])

    def test_refusals(self):
        refused = ({"auth": 0}, {"auth": None}, {"status": "Expired"}, {"status": "Banned"})
        for changes in (*refused, {"status": None}, {"status": ""}):
            with self.subTest(changes):
                self.assertIn("refused", xtream.account(self.answer(**changes))[1])
        for changes in ({"auth": "1"}, {"status": "active"}):
            with self.subTest(changes):
                self.assertIsNone(xtream.account(self.answer(**changes))[1])

    def test_other_answers_are_refused_without_quoting_them(self):
        for text in ("<html>secret</html>", "[]", "{}", '{"user_info": 3}', "[" * 100_000):
            with self.subTest(text[:20]), self.assertRaisesRegex(ValueError, "did not answer"):
                xtream.account(text)


class ListTests(unittest.TestCase):
    def values(self, text):
        return list(xtream.iter_values(reader(text)))

    def test_arrays_keyed_objects_and_null(self):
        items = [{"a": "x" * 20}, 12345, "t", None]
        self.assertEqual(self.values(json.dumps(items)), items)
        keyed = {str(i): v for i, v in enumerate(items)}
        self.assertEqual(self.values(" " + json.dumps(keyed, indent=2)), items)
        for text in ("null", "[]", "{}", " [ ] "):
            self.assertEqual(self.values(text), [])

    def test_anything_else_is_an_error(self):
        for text in ("", "<html>", "3", '"a"', "[{}", '{"a" 1}', "[{]"):
            with self.subTest(text), self.assertRaises(ValueError):
                self.values(text)

    def test_an_endless_entry_is_refused(self):
        with self.assertRaisesRegex(ValueError, "too large"):
            list(xtream.iter_values(reader('["' + "a" * (5 << 20), 1 << 18)))

    def test_categories(self):
        stats = m3u.ParseStats()
        text = json.dumps(
            [
                {"category_id": "1", "category_name": "A;B|C"},
                {"category_id": 2, "category_name": " News\n"},
                {"category_id": "3"},
                "junk",
            ]
        )
        self.assertEqual(xtream.category_names(reader(text), stats), {"1": "A,B - C", "2": "News"})
        self.assertEqual(stats.skipped, 2)

    def test_live_streams(self):
        stats = m3u.ParseStats()
        names = {"1": "Films", "2": "HD"}
        items = [
            {
                "stream_id": 10,
                "name": "FilmBox [CZ]",
                "stream_icon": "http://i/x.png",
                "epg_channel_id": "FilmBox.cz",
                "category_id": "2",
                "category_ids": [1, 2, 9],
                "tv_archive": 1,
                "tv_archive_duration": "3",
            },
            {"stream_id": "11", "name": "Bad\x00 \ud800name", "category_id": "2"},
            {"stream_id": 12, "name": "", "epg_channel_id": "e.cz", "tv_archive_duration": 3},
            {"stream_id": 13, "name": "Off", "tv_archive": "0", "tv_archive_duration": 5},
            {"stream_id": 0, "name": "zero"},
            {"stream_id": "1.5", "name": "half"},
            {"stream_id": True, "name": "bool"},
            {"stream_id": 14},
            None,
        ]
        out = list(xtream.live_streams(reader(json.dumps(items)), names, stats))
        self.assertEqual(
            out,
            [
                (
                    10,
                    "FilmBox [CZ]",
                    {
                        "tvg-id": "FilmBox.cz",
                        "tvg-logo": "http://i/x.png",
                        "group-title": "Films;HD",
                        "_archive_days": "3",
                    },
                ),
                (11, "Bad name", {"group-title": "HD"}),
                (12, "e.cz", {"tvg-id": "e.cz"}),
                (13, "Off", {}),
            ],
        )
        self.assertEqual(stats.skipped, 5)

    def test_nothing_may_follow_the_list(self):
        for text in ("[] x", "[1][2]", '{"a": 1}}', "null null", "[1] <html>"):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "did not answer"):
                list(xtream.iter_values(reader(text)))
        self.assertEqual(list(xtream.iter_values(reader("[1]  \n"))), [1])

    def test_long_fields_are_bounded_and_logos_are_web_addresses(self):
        stats = m3u.ParseStats()
        cats = [{"category_id": n, "category_name": f"{n}" + "c" * 500} for n in range(20)]
        names = xtream.category_names(reader(json.dumps(cats), 1 << 16), stats)
        item = {
            "stream_id": 1,
            "name": "n" * 5000,
            "epg_channel_id": "e" * 5000,
            "category_ids": list(range(20)),
        }
        logos = ["/api/x", "javascript:alert(1)", "http://i/" + "x" * 3000, "HTTPS://i/x.png"]
        items = [{**item, "stream_icon": logo} for logo in logos]
        out = list(xtream.live_streams(reader(json.dumps(items), 1 << 16), names, stats))
        self.assertEqual([a.get("tvg-logo") for _, _, a in out], [None] * 3 + [logos[-1]])
        _, name, attrs = out[0]
        self.assertEqual((len(name), len(attrs["tvg-id"])), (200, 300))
        groups = attrs["group-title"].split(";")
        self.assertEqual((len(groups), {len(g) for g in groups}), (8, {100}))


if __name__ == "__main__":
    unittest.main()
