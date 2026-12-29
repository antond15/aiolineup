"""Xtream providers: their addresses and what they answer. Every answer is untrusted; nothing
here downloads, stores or logs anything."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, tzinfo
from urllib.parse import quote, quote_plus, urlsplit
from zoneinfo import ZoneInfo

from . import fetch, m3u, timezones

MAX_ACCOUNT_BYTES = 1024 * 1024  # the account answer is under 1 KiB
MAX_JSON_VALUE = 4 * 1024 * 1024  # one list entry is a few hundred bytes
# A channel's categories are repeated on each of its streams, so they are bounded: a short
# answer must not grow into gigabytes.
MAX_CATEGORY_LIST = 10_000
MAX_CATEGORY_NAME = 100
MAX_CHANNEL_CATEGORIES = 8  # what the feed sends (engine.MAX_CATEGORIES)
MAX_NAME = 200
MAX_EPG_ID = 300
MAX_LOGO = 2048
NOT_AN_ANSWER = "The server did not answer like an Xtream provider."
# What may not reach the feeds: controls, lone surrogates and what XML forbids.
_UNUSABLE_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff\U0000fffe\U0000ffff]")
_FORMAT_RE = re.compile(r"[a-z0-9]{1,8}")


def _quoted(value: str) -> str:
    return quote(value, safe="")


def api_url(src, action: str = "") -> str:
    url = (
        f"{src['url']}/player_api.php?username={_quoted(src['username'])}"
        f"&password={_quoted(src['password'])}"
    )
    return f"{url}&action={action}" if action else url


def guide_url(src) -> str:
    return (
        f"{src['url']}/xmltv.php?username={_quoted(src['username'])}"
        f"&password={_quoted(src['password'])}"
    )


def live_url(src, stream_id: str) -> str:
    """The address a player opens: HLS when the account allows it, else MPEG-TS."""
    account = json.loads(src["account"] or "{}")
    ext = "m3u8" if "m3u8" in (account.get("allowed_output_formats") or []) else "ts"
    login = f"{_quoted(src['username'])}/{_quoted(src['password'])}"
    return f"{src['url']}/live/{login}/{stream_id}.{ext}"


def archive_ext(src) -> str:
    """The catch-up container: MPEG-TS, unless the account allows HLS and not MPEG-TS."""
    formats = json.loads(src["account"] or "{}").get("allowed_output_formats") or []
    return "m3u8" if "m3u8" in formats and "ts" not in formats else "ts"


def archive_url(src, stream_id: str, ext: str, start: int, end: int) -> str:
    """The address of a past programme (`start` and `end` in Unix seconds), all ASCII. The
    provider takes its own local time to the minute and a length of up to 48 hours."""
    local = datetime.fromtimestamp(start, time_zone(src)[0]).replace(second=0, microsecond=0)
    minutes = min(2880, max(1, math.ceil((end - local.timestamp()) / 60)))
    base = urlsplit(src["url"])
    host = fetch._idna_host(base.hostname)
    if ":" in host:
        host = f"[{host}]"
    if base.port is not None:
        host = f"{host}:{base.port}"
    login = f"{_quoted(src['username'])}/{_quoted(src['password'])}"
    return (
        f"{base.scheme}://{host}{fetch._ascii_request_target(base.path)}/timeshift/{login}"
        f"/{minutes}/{local:%Y-%m-%d:%H-%M}/{stream_id}.{ext}"
    )


def time_zone(src) -> tuple[tzinfo, bool]:
    """The zone of the provider's local times, and whether it is known: the admin's own, else
    the reported one, else UTC as a guess."""
    reported = json.loads(src["account"] or "{}").get("timezone")
    name = timezones.find(src["timezone"] or reported or "")
    return (ZoneInfo(name), True) if name else (UTC, False)


def redact(text: str, src) -> str:
    """`text` without the source's password, for status columns."""
    password = src["password"]
    if not password:
        return text
    forms = {password, _quoted(password), quote(password), quote_plus(password)}
    # Longest first, and in any case: a server may echo %2F as %2f.
    pattern = "|".join(map(re.escape, sorted(forms, key=len, reverse=True)))
    return re.sub(pattern, "***", text, flags=re.IGNORECASE)


def _text(value) -> str:
    """A provider's text or number as clean text; anything else is empty."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return _UNUSABLE_RE.sub("", str(value)).strip()


def _number(value) -> int | None:
    """A whole number of 0 or more, sent as a number or as digits."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    if type(value) is int and 0 <= value < 10**18:
        return value
    return None


def _values(value) -> list:
    """A short list the provider may send as an array, a keyed object or null."""
    if isinstance(value, dict):
        return list(value.values())
    return value if isinstance(value, list) else []


def account(answer: str) -> tuple[dict, str | None]:
    """What to keep of the account answer, and why the login is refused (None: it is fine).
    Only these fields: providers repeat the username and password in `user_info`."""
    try:
        doc = json.loads(answer)
        user = doc["user_info"]
        server = doc.get("server_info")
        auth = user.get("auth")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError(NOT_AN_ANSWER) from None
    status = _text(user.get("status"))[:40]
    formats = [_text(v).lower() for v in _values(user.get("allowed_output_formats"))[:8]]
    kept = {
        "status": status or None,
        "exp_date": _number(user.get("exp_date")) or None,  # empty, null or 0 = no expiry
        "max_connections": _number(user.get("max_connections")),
        "allowed_output_formats": [f for f in formats if _FORMAT_RE.fullmatch(f)],
        "timezone": _text(server.get("timezone"))[:64] or None
        if isinstance(server, dict)
        else None,
    }
    if auth not in (1, "1"):
        return kept, "The provider refused the login."
    if status.lower() != "active":
        what = f"is {status}" if status else "has no status"
        return kept, f"The provider refused the login: the account {what}."
    return kept, None


def iter_values(read: Callable[[int], str]) -> Iterator:
    """The entries of a JSON array, or the values of a keyed object, decoded one at a time from
    a sliding buffer so memory stays flat. `null` has none. ``read(n)`` gives "" at the end."""
    decoder = json.JSONDecoder()
    buf, pos, eof = "", 0, False

    def more() -> None:
        nonlocal buf, pos, eof
        chunk = read(256 * 1024)
        eof = not chunk
        buf, pos = buf[pos:] + chunk, 0
        if len(buf) > MAX_JSON_VALUE:
            raise ValueError("A list entry is too large.")

    def peek() -> str:
        """The next character that is not white space, or "" at the end."""
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if pos < len(buf):
                return buf[pos]
            if eof:
                return ""
            more()

    def value():
        nonlocal pos
        peek()
        while True:
            try:
                obj, end = decoder.raw_decode(buf, pos)
            except json.JSONDecodeError:
                if eof:
                    raise ValueError(NOT_AN_ANSWER) from None
            else:
                if end < len(buf) or eof:  # else a number may go on in the next chunk
                    pos = end
                    return obj
            more()

    def finish() -> None:
        # Anything after the list means this is not the whole answer the provider meant.
        if peek():
            raise ValueError(NOT_AN_ANSWER)

    first = peek()
    if first == "n" and value() is None:
        return finish()
    if first not in ("[", "{"):
        raise ValueError(NOT_AN_ANSWER)
    close = "]" if first == "[" else "}"
    pos += 1
    while True:
        ch = peek()
        if ch == ",":
            pos += 1
        elif ch == close:
            pos += 1
            return finish()
        elif not ch:
            raise ValueError("The list from the provider ends early.")
        else:
            if close == "}":
                value()  # the key
                if peek() != ":":
                    raise ValueError(NOT_AN_ANSWER)
                pos += 1
            yield value()


def category_names(read: Callable[[int], str], stats: m3u.ParseStats) -> dict[str, str]:
    """Category id -> name. `;` and `|` split categories in a playlist, so they are replaced."""
    out: dict[str, str] = {}
    for item in iter_values(read):
        if isinstance(item, dict):
            cid = _text(item.get("category_id"))[:64]
            name = _text(item.get("category_name")).replace(";", ",").replace("|", " - ")
            name = name[:MAX_CATEGORY_NAME].strip()
            if cid and name and len(out) < MAX_CATEGORY_LIST:
                out[cid] = name
                continue
        stats.skipped += 1
    return out


def live_streams(
    read: Callable[[int], str], categories: dict[str, str], stats: m3u.ParseStats
) -> Iterator[tuple[int, str, dict[str, str]]]:
    """(stream id, name, playlist attributes) of each live channel. The name keeps its tags."""
    for item in iter_values(read):
        if not isinstance(item, dict):
            stats.skipped += 1
            continue
        stream_id = _number(item.get("stream_id"))
        name = _text(item.get("name"))[:MAX_NAME].strip()
        epg_id = _text(item.get("epg_channel_id"))[:MAX_EPG_ID].strip()
        if not stream_id or not (name or epg_id):
            stats.skipped += 1
            continue
        attrs = {}
        if epg_id:
            attrs["tvg-id"] = epg_id
        logo = _text(item.get("stream_icon"))
        # Web addresses only: a relative one would make the admin's browser call this app.
        if len(logo) <= MAX_LOGO and logo.lower().startswith(("http://", "https://")):
            attrs["tvg-logo"] = logo
        ids = _values(item.get("category_ids")) or [item.get("category_id")]
        names = dict.fromkeys(categories[c] for c in map(_text, ids) if c in categories)
        if names:
            attrs["group-title"] = ";".join(list(names)[:MAX_CHANNEL_CATEGORIES])
        days = _number(item.get("tv_archive_duration"))
        if _number(item.get("tv_archive")) and days:
            attrs["_archive_days"] = str(days)
        yield stream_id, name or epg_id, attrs
