"""Extended M3U parsing, channel identity and playlist rendering."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

# key="value" | key='value' | key=value
_ATTR_RE = re.compile(r"""([A-Za-z0-9_][\w.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"',]+))""")
# Status / quality tags iptv-org appends to names: "(1080p)", "[Geo-blocked]", "[Not 24/7]"
_TAG_RE = re.compile(r"\s*(\(\s*\d{3,4}[pi]\s*\)|\[[^\]]*\])\s*", re.I)
_WS_RE = re.compile(r"\s+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Legal in a playlist but forbidden in XML 1.0: one would make the whole guide unreadable.
_NOT_XML_RE = re.compile(r"[\ufffe\uffff]")
# Directive lines that belong to the following stream entry.
_DIRECTIVE_PREFIXES = ("#EXTVLCOPT", "#KODIPROP", "#EXTHTTP", "#EXTGRP")
_ARCHIVE_ATTRS = ("catchup-days", "timeshift", "tvg-rec")
_CATCHUP_KINDS = frozenset(
    "default append shift timeshift flussonic flussonic-hls flussonic-ts fs xc".split()
)
# What AIOStreams and Kodi assume for a catch-up type that names no number of days.
_DEFAULT_ARCHIVE_DAYS = 5


@dataclass
class Entry:
    """One stream line from a playlist, with everything needed to re-emit it."""

    title: str
    url: str
    duration: str = "-1"
    attrs: dict[str, str] = field(default_factory=dict)  # original order, original key case
    directives: list[str] = field(default_factory=list)

    def attr(self, name: str) -> str:
        return _ci(self.attrs, name.lower())

    @property
    def tvg_id(self) -> str:
        return self.attr("tvg-id")

    @property
    def group(self) -> str:
        group = self.attr("group-title")
        if not group:
            for line in self.directives:
                if line.upper().startswith("#EXTGRP:"):
                    return line.split(":", 1)[1].strip()
        return group


@dataclass
class ParseStats:
    """Counters a streaming parse fills in as its entries are consumed."""

    skipped: int = 0  # malformed lines / stream URLs without #EXTINF


def _split_extinf(body: str) -> tuple[str, str]:
    """Split '<duration> <attrs>,<title>' at the first comma outside quotes."""
    quote = ""
    for i, ch in enumerate(body):
        if ch in "\"'" and (not quote or quote == ch):
            quote = "" if quote else ch
        elif ch == "," and not quote:
            return body[:i], body[i + 1 :]
    return body, ""


def parse_extinf(line: str) -> tuple[str, dict[str, str], str]:
    body = line[len("#EXTINF:") :].strip()
    head, title = _split_extinf(body)
    head = head.strip()
    duration_match = re.match(r"^-?\d+(?:\.\d+)?", head)
    duration = duration_match.group(0) if duration_match else "-1"
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(head[duration_match.end() if duration_match else 0 :]):
        value = (
            m.group(2)
            if m.group(2) is not None
            else m.group(3)
            if m.group(3) is not None
            else m.group(4)
        )
        attrs.setdefault(m.group(1), _CTRL_RE.sub("", value))
    return duration, attrs, _CTRL_RE.sub("", title).strip()


def _ci(attrs: dict[str, str], name: str) -> str:
    for key, value in attrs.items():
        if key.lower() == name:
            return value.strip()
    return ""


def positive_days(value: str | None) -> int:
    """A number of days with any decimals cut, or 0 if it is not a positive number."""
    try:
        number = float(value or "")
    except ValueError:
        return 0
    return int(number) if math.isfinite(number) and number > 0 else 0


def archive_days(attrs: dict[str, str]) -> int:
    """How many days back a playlist entry says its stream can play (0 = no catch-up)."""
    for name in _ARCHIVE_ATTRS:
        if days := positive_days(_ci(attrs, name)):
            return days
    kind = _ci(attrs, "catchup") or _ci(attrs, "catchup-type")
    return _DEFAULT_ARCHIVE_DAYS if kind.lower() in _CATCHUP_KINDS else 0


def parse(lines: Iterable[str], stats: ParseStats | None = None) -> Iterator[Entry]:
    """Yield the entries of a playlist one at a time, so a large file never sits in memory.

    ``stats`` (if given) is updated while the generator runs and is final once it is exhausted.
    """
    stats = stats if stats is not None else ParseStats()
    pending: tuple[str, dict[str, str], str] | None = None
    directives: list[str] = []
    first = True

    for raw in lines:
        if first:
            first = False
            raw = raw.removeprefix("\ufeff")
        line = raw.strip()
        if not line:
            continue
        upper = line[:12].upper()
        if upper.startswith("#EXTINF:"):
            if pending is not None:
                stats.skipped += 1  # previous EXTINF never got a URL
            pending = parse_extinf(line)
            directives = []
            continue
        if line.startswith("#"):
            if pending is not None and upper.startswith(_DIRECTIVE_PREFIXES):
                directives.append(_CTRL_RE.sub("", line))
            continue
        # A stream URL line.
        if pending is None or _CTRL_RE.search(line):
            stats.skipped += 1
            pending = None
            directives = []
            continue
        duration, attrs, title = pending
        name = title or _ci(attrs, "tvg-name")
        if not name and not _ci(attrs, "tvg-id"):
            stats.skipped += 1
        else:
            yield Entry(title=name, url=line, duration=duration, attrs=attrs, directives=directives)
        pending = None
        directives = []

    if pending is not None:
        stats.skipped += 1


# ---------------------------------------------------------------- identity


def clean_name(name: str) -> str:
    """Display name without iptv-org quality/status tags."""
    cleaned = _WS_RE.sub(" ", _TAG_RE.sub(" ", name)).strip()
    return cleaned or name.strip()


def channel_name(entry: Entry) -> str:
    """The name a channel's first stream gives it in the catalogue."""
    return clean_name(entry.title or entry.attr("tvg-name") or entry.tvg_id)


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return _WS_RE.sub(" ", value).strip().casefold()


def channel_key(entry: Entry) -> str:
    """Stable identity used for selections.

    With a tvg-id the id is authoritative. Without one we fall back to the cleaned
    name. Both are compared ignoring case and accents: the same name across
    playlists is the same channel, but similar names never are.
    """
    tvg_id = entry.tvg_id
    if tvg_id:
        return "id:" + fold(tvg_id)
    return "name:" + fold(clean_name(entry.title or entry.attr("tvg-name")))


def split_tvg_id(tvg_id: str) -> tuple[str, str]:
    """iptv-org ids look like 'RedBullTV.at@SD' -> ('RedBullTV.at', 'SD')."""
    base, _, feed = tvg_id.partition("@")
    return base, feed


def country_from_id(tvg_id: str, case: Callable[[str], str] = str.upper) -> str:
    base, _ = split_tvg_id(tvg_id)
    if "." in base:
        suffix = base.rsplit(".", 1)[1]
        if len(suffix) == 2 and suffix.isalpha():
            return case(suffix)
    return ""


def categories(group: str) -> list[str]:
    out = []
    for part in re.split(r"[;|]", group or ""):
        part = part.strip()
        if part and part.lower() not in ("undefined", "other") and part not in out:
            out.append(part)
    return out


# ---------------------------------------------------------------- rendering


def xml_safe(value: str) -> str:
    """Playlist text without the characters XML forbids; the parser already drops controls."""
    return _NOT_XML_RE.sub("", value)


def attr_value(value: str) -> str:
    """An attribute value as render_entry writes it (control characters and what XML forbids
    out, `"` as `'`)."""
    return xml_safe(_CTRL_RE.sub("", value)).replace('"', "'")


def render_entry(
    title: str,
    url: str,
    attrs: dict[str, str],
    directives: list[str],
    duration: str = "-1",
) -> str:
    parts = [f"#EXTINF:{duration}"]
    for key, value in attrs.items():
        parts.append(f' {key}="{attr_value(value)}"')
    title = _CTRL_RE.sub("", title).strip()
    lines = ["".join(parts) + "," + title]
    lines.extend(_CTRL_RE.sub("", d) for d in directives)
    lines.append(_CTRL_RE.sub("", url))
    return "\n".join(lines) + "\n"


def stream_signature(url: str, directives: list[str]) -> tuple[str, tuple[str, ...]]:
    """Two entries are duplicates only if URL *and* request directives match.

    #EXTGRP is a category, not a request directive, and the feed drops it, so it is ignored.
    """
    return url.strip(), tuple(
        sorted(d.strip() for d in directives if not d.upper().startswith("#EXTGRP"))
    )


def signature_key(url: str, directives: list[str]) -> str:
    """stream_signature as one text value: the stored and API identity of a stream."""
    url, directives = stream_signature(url, directives)
    return json.dumps([url, list(directives)], ensure_ascii=False, separators=(",", ":"))
