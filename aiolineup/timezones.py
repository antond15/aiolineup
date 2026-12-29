"""Time zone names: what the admin types or a provider reports, matched to a zone this system
knows."""

from __future__ import annotations

import zoneinfo
from functools import cache
from pathlib import Path

# Entries of the zone database that name no place or offset.
_NOT_ZONES = {"Factory", "localtime"}


@cache
def _catalogue() -> dict[str, str]:
    """Lowercase name -> the name ZoneInfo opens. The image's tzdata package leaves out the
    older names (Europe/Kiev, Asia/Calcutta, US/Eastern), which providers still send. Its text
    copy of the database lists them as links: `L Europe/Kyiv Europe/Kiev`."""
    known = {n.lower(): n for n in zoneinfo.available_timezones() - _NOT_ZONES}
    for folder in zoneinfo.TZPATH:
        try:
            text = Path(folder, "tzdata.zi").read_text(encoding="utf-8")
        except OSError:
            continue
        links = (line.split() for line in text.splitlines() if line.startswith("L "))
        older = {alias.lower(): known.get(target.lower()) for _, target, alias in links}
        return {k: v for k, v in older.items() if v} | known
    return known


def names() -> list[str]:
    """The current names, for suggestions. Not Etc/GMT+2 and the like: it means UTC-2."""
    return sorted(n for n in set(_catalogue().values()) if not n.startswith("Etc/"))


def find(name: str) -> str | None:
    """The zone `name` means, ignoring case and with spaces for underscores; an older name
    gives its current one."""
    return _catalogue().get(name.strip().replace(" ", "_").lower())
