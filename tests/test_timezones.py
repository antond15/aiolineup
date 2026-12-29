import tempfile
import unittest
import zoneinfo
from pathlib import Path
from unittest import mock

from aiolineup import timezones


class FindTests(unittest.TestCase):
    def test_current_names(self):
        for typed in ("Europe/Prague", " europe/prague ", "EUROPE/PRAGUE"):
            self.assertEqual(timezones.find(typed), "Europe/Prague")
        self.assertEqual(timezones.find("America/New York"), "America/New_York")
        self.assertEqual(timezones.find("utc"), "UTC")

    def test_older_names_work_without_their_files(self):
        """Safe because the image's tzdata has no file for these, only the text copy."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "tzdata.zi").write_text(
                "# version x\nR d 1916 o - Jun 14 23s 1 S\nZ Europe/Kyiv 2:2:4 - LMT 1880\n"
                "L Europe/Kyiv Europe/Kiev\nL Gone/Zone Old/Zone\n"
            )
            timezones._catalogue.cache_clear()
            self.addCleanup(timezones._catalogue.cache_clear)
            with (
                mock.patch.object(zoneinfo, "TZPATH", ("/nonexistent", tmp)),
                mock.patch.object(zoneinfo, "available_timezones", lambda: {"Europe/Kyiv"}),
            ):
                self.assertEqual(timezones.find("europe/kiev"), "Europe/Kyiv")
                self.assertIsNone(timezones.find("Old/Zone"))  # leads to no known zone
                self.assertEqual(timezones.names(), ["Europe/Kyiv"])

    def test_anything_else_is_unknown(self):
        for name in ("", " ", "../Europe/Prague", "/etc/passwd", "Europe", "a\0b", "+02:00"):
            with self.subTest(name):
                self.assertIsNone(timezones.find(name))
        for name in ("localtime", "Factory"):  # the server's own zone is not the provider's
            self.assertIsNone(timezones.find(name))

    def test_every_name_opens(self):
        names = timezones.names()
        self.assertIn("Europe/Prague", names)
        self.assertIn("UTC", names)
        self.assertEqual(names, sorted(names))
        self.assertNotIn("Etc/GMT+2", names)
        self.assertEqual(timezones.find("Etc/GMT+2"), "Etc/GMT+2")  # a provider may send it
        for name in set(timezones._catalogue().values()):
            zoneinfo.ZoneInfo(name)


if __name__ == "__main__":
    unittest.main()
