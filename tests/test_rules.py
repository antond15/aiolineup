import unittest

from aiolineup import rules

BASE = {"kind": "xtream", "name": "P", "url": "http://h:8080", "username": "u", "password": "p"}


class XtreamAddressTests(unittest.TestCase):
    def test_pasted_addresses(self):
        cases = {
            "http://H.example:8080": ("http://h.example:8080", {}),
            " https://h/ ": ("https://h", {}),
            "http://h/a/B/": ("http://h/a/B", {}),
            "http://[2001:DB8::1]:80/x": ("http://[2001:db8::1]:80/x", {}),
            "http://h/player_api.php": ("http://h", {}),
            "http://h/player_api.php?": ("http://h", {}),
            "http://h/xmltv.php?username=&password=": ("http://h", {}),
            "http://h/get.php/player_api.php?username=u": ("http://h", {"username": "u"}),
            "http://h/live": ("http://h/live", {}),
            "http://h/x/get.php?username=me&password=a%2Bb%26c&type=m3u_plus&output=ts": (
                "http://h/x",
                {"username": "me", "password": "a+b&c"},
            ),
            "http://h/PLAYER_API.php?username=u&password=p&action=get_live_streams": (
                "http://h",
                {"username": "u", "password": "p"},
            ),
        }
        for url, expected in cases.items():
            with self.subTest(url):
                self.assertEqual(rules.xtream_address(url), expected)

    def test_refused_addresses_never_name_the_secret(self):
        for url in (
            "http://h/?password=SECRET",
            "http://h?",
            "http://h/live.php?username=u&password=SECRET",
            "http://h/get.php?username=u&password=SECRET&token=SECRET",
            "http://h/get.php?username=u&password=SECRET&password=SECRET",
            "http://h/get.php?username=u&password=SEC#RET",
            "http://h/get.php?username=u&password=SECRET%ff",
            "http://h/#SECRET",
            "http://u:SECRET@h/",
            "http://u:SECRET\uff20h/",  # a full-width @
            "http://[a:SECRET]/",
            "http://h/live/u/SECRET/12.m3u8",
            "http://h/x/Live/u/SECRET",
            "http://h/u/SECRET/12",
            "http://h/u/SECRET/12.ts",
            "http://h/playlist/u/SECRET/m3u_plus",
            "http://h/SECRET\x7f",
            "http://h/SECRET\ufffe",
            "ftp://h/SECRET",
        ):
            with self.subTest(ascii(url)):
                with self.assertRaises(ValueError) as cm:
                    rules.xtream_address(url)
                self.assertNotIn("SEC", str(cm.exception))

    def test_provider_key(self):
        for url, key in {
            "http://h": "h",
            "http://h:80": "h",
            "https://h:443/x": "h/x",
            "http://h:443": "h:443",
            "https://h:80": "h:80",
            "http://h:8080/a/B": "h:8080/a/B",
            "http://[::1]:81": "[::1]:81",
        }.items():
            with self.subTest(url):
                self.assertEqual(rules.provider_key(rules.xtream_address(url)[0]), key)
                self.assertTrue(rules.valid_provider_key(key))

    def test_whatever_is_stored_is_accepted_again(self):
        """A backup is checked with the same rules, so a stored value must pass unchanged."""
        for url in (
            "http://h/" + "a" * 2039,  # 2048 characters, the longest address
            "http://h/get.php/get.php/player_api.php?username=u&password=p",
            "http://h//get.php//",
        ):
            with self.subTest(url[:60]):
                base, _ = rules.xtream_address(url)
                self.assertEqual(rules.xtream_address(base), (base, {}))
                self.assertTrue(rules.valid_provider_key(rules.provider_key(base)))


class XtreamFieldsTests(unittest.TestCase):
    def edit(self, **data) -> dict:
        return rules.source_fields(data, True, "xtream")

    def test_new_source(self):
        self.assertEqual(
            rules.source_fields({**BASE, "username": " u ", "password": " p "}, False),
            {
                "name": "P",
                "url": "http://h:8080",
                "kind": "xtream",
                "username": "u",
                "password": " p ",  # a password is kept exactly
                "use_guide": 1,
                "provider_key": "h:8080",
            },
        )
        pasted = "http://h/get.php?username=u2&password=p2&type=m3u"
        fields = rules.source_fields({"kind": "xtream", "name": "P", "url": pasted}, False)
        self.assertEqual(
            (fields["url"], fields["username"], fields["password"]), ("http://h", "u2", "p2")
        )

    def test_new_source_needs_a_whole_login(self):
        for change in (
            {"username": ""},
            {"username": " "},
            {"username": None},
            {"password": ""},
            {"password": None},
            {"password": 0},
            {"password": "SEC\x00RET"},
            {"password": "SECRET\ud800"},
            {"password": "SECRET" * 50},
            {"use_guide": 1},
            {"use_guide": None},
        ):
            with self.subTest(change=ascii(change)), self.assertRaises(ValueError) as cm:
                rules.source_fields({**BASE, **change}, False)
            self.assertNotIn("SEC", str(cm.exception))

    def test_edit_keeps_what_is_left_out(self):
        self.assertEqual(self.edit(name="N"), {"name": "N"})
        self.assertEqual(self.edit(password=""), {})
        self.assertEqual(self.edit(password=None), {})
        self.assertEqual(self.edit(password="new"), {"password": "new"})
        self.assertEqual(self.edit(use_guide=False), {"use_guide": 0})
        self.assertEqual(self.edit(url="http://new"), {"url": "http://new"})  # no provider_key
        with self.assertRaises(ValueError):
            self.edit(username="")

    def test_a_pasted_login_wins_over_the_fields(self):
        url = "http://h/get.php?username=new&password=newp"
        self.assertEqual(
            self.edit(url=url, username="old", password=""),
            {"url": "http://h", "username": "new", "password": "newp"},
        )

    def test_time_zone(self):
        self.assertEqual(self.edit(timezone="europe/prague"), {"timezone": "Europe/Prague"})
        for empty in ("", None):
            self.assertEqual(self.edit(timezone=empty), {"timezone": None})
        for bad in ("Europe/Nowhere", "../x", 5, True, "\ud800", "x" * 65, " " * 65):
            with (
                self.subTest(ascii(bad)),
                self.assertRaisesRegex(ValueError, "Time zone|time zone"),
            ):
                self.edit(timezone=bad)
        fields = rules.source_fields({**BASE, "timezone": "UTC"}, False)
        self.assertEqual(fields["timezone"], "UTC")

    def test_other_kinds_take_no_login_and_keep_their_address(self):
        url = "http://h/get.php?username=u&password=p"
        data = {"kind": "m3u", "name": "N", "url": url, "username": "x", "password": "y"}
        self.assertEqual(rules.source_fields(data, False), {"name": "N", "url": url, "kind": "m3u"})
        self.assertEqual(rules.source_fields({"password": "y", "timezone": "UTC"}, True, "m3u"), {})


if __name__ == "__main__":
    unittest.main()
