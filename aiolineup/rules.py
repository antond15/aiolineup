"""Input rules the admin API and the backup import share. Each function returns the cleaned
value or raises ValueError with the message the API shows."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import fetch, timezones
from .db import DEFAULT_SETTINGS
from .engine import MAX_CATEGORIES

# Characters an own name or logo may not hold: controls (the playlist strips them, so the feeds
# would differ) and what XML 1.0 forbids (one would make the whole guide unreadable).
UNSAFE_TEXT_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff\U0000fffe\U0000ffff]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

# Addresses providers hand out, and the query parameters they carry.
_XTREAM_FILES = ("player_api.php", "get.php", "xmltv.php")
_XTREAM_PARAMS = {"username", "password", "type", "output", "action"}
# The path of a channel or playlist address, which holds the login: /live/U/P/ID.ts, /U/P/ID.
_XTREAM_LOGIN_PATH_RE = re.compile(
    r"/(live|movie|series|timeshift|playlist)/[^/]+/[^/]+|/[^/]+/[^/]+/\d+(\.\w+)?$", re.IGNORECASE
)


def _require_text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text.")
    if _SURROGATE_RE.search(value):
        raise ValueError(f"{what} contains a character that cannot be stored.")
    return value


def xtream_address(url: str) -> tuple[str, dict[str, str]]:
    """The base address of an Xtream server and the login found in `url`. A pasted
    player_api.php, get.php or xmltv.php address is cut to its base; any other query is
    refused, since it could hold a secret that would be stored and shown with the address."""
    url = fetch.validate_url(url)
    if UNSAFE_TEXT_RE.search(url):
        raise ValueError("The server address contains a character feeds cannot carry.")
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    login: dict[str, str] = {}
    if "#" in url:  # a raw # in a pasted password would cut the login short unnoticed
        raise ValueError("The server address cannot contain #. Type the login in its fields.")
    base = path
    while base.rpartition("/")[2].lower() in _XTREAM_FILES:  # so a stored base is never cut again
        base = base.rpartition("/")[0].rstrip("/")
    if base != path:
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True, errors="strict")
        except ValueError:
            raise ValueError("The login in the address is not valid text.") from None
        names = [key for key, _ in pairs]
        if len(set(names)) != len(names) or not _XTREAM_PARAMS.issuperset(names):
            raise ValueError(
                "The server address has parameters AIOLineup does not know. Enter the server"
                " address alone, and the login in its fields."
            )
        login = {k: v for k, v in pairs if k in ("username", "password") and v}
    elif "?" in url:
        raise ValueError(
            "The server address cannot have a query. Enter the server address alone, and the"
            " login in its fields."
        )
    if _XTREAM_LOGIN_PATH_RE.search(base):
        raise ValueError(
            "This looks like a channel or playlist address, which holds the login. Enter the"
            " server address alone, and the login in its fields."
        )
    return f"{parts.scheme}://{_host(parts)}{base}", login


def _host(parts, default_port: int | None = None) -> str:
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return host if parts.port in (None, default_port) else f"{host}:{parts.port}"


def provider_key(base: str) -> str:
    """Names the provider in its channels' keys: host, port unless default, base path. Set
    when the source is added and kept on edits, so a new address keeps the admin's picks."""
    parts = urlsplit(base)
    return _host(parts, 443 if parts.scheme == "https" else 80) + parts.path


def valid_provider_key(key: str) -> bool:
    """Is `key` what provider_key gives for some address?"""
    for scheme in ("http", "https"):  # one at a time: the longest http address has no https twin
        try:
            if provider_key(xtream_address(f"{scheme}://{key}")[0]) == key:
                return True
        except ValueError:
            pass
    return False


def _login_text(value: Any, what: str) -> str:
    # The value never goes into the message: it may be the password.
    text = _require_text(value, what)
    if not 1 <= len(text) <= 255 or UNSAFE_TEXT_RE.search(text):
        raise ValueError(f"{what} must be 1-255 characters, without control characters.")
    return text


def time_zone(value: Any) -> str | None:
    """The admin's own time zone for a provider; empty or null = what the provider reports."""
    if value is None or value == "":
        return None
    value = _require_text(value, "Time zone")
    # Measured before anything copies it: a backup file can bring megabytes of text.
    name = timezones.find(value) if len(value) <= 64 else None
    if name is None:
        raise ValueError("This time zone is not known. Enter one such as Europe/Prague.")
    return name


def _xtream_fields(data: dict, partial: bool, url: str | None) -> dict:
    """The login, guide switch, time zone and base address of an xtream source. A login in a
    pasted address wins over the fields (an edit form still holds the old one)."""
    fields: dict[str, Any] = {}
    login = {k: data[k] for k in ("username", "password") if data.get(k) not in (None, "")}
    if url is not None:
        fields["url"], pasted = xtream_address(url)
        login |= pasted
        if not partial:
            fields["provider_key"] = provider_key(fields["url"])
    if isinstance(login.get("username"), str):
        login["username"] = login["username"].strip()
    if "username" in login or "username" in data or not partial:
        fields["username"] = _login_text(login.get("username", ""), "Username")
    if "password" in login or not partial:  # on an edit an empty one keeps the stored one
        fields["password"] = _login_text(login.get("password", ""), "Password")
    if "use_guide" in data or not partial:
        use_guide = data.get("use_guide", True)
        if type(use_guide) is not bool:
            raise ValueError("Use guide must be true or false.")
        fields["use_guide"] = 1 if use_guide else 0
    if "timezone" in data:
        fields["timezone"] = time_zone(data["timezone"])
    return fields


def source_fields(data: dict, partial: bool, kind: str | None = None) -> dict:
    """The columns of a source from the fields the API takes: name, url, kind, enabled,
    priority and, for an xtream source, the login, guide switch and time zone. With `partial` a
    field left out is left out of the result, and `kind` is the kind of the source being edited."""
    fields: dict[str, Any] = {}
    if "name" in data or not partial:
        raw_name = data.get("name")
        name = "" if raw_name is None else _require_text(raw_name, "Name").strip()
        if not 1 <= len(name) <= 100:
            raise ValueError("Name must be 1-100 characters.")
        fields["name"] = name
    if "url" in data or not partial:
        raw_url = data.get("url")
        url = "" if raw_url is None else _require_text(raw_url, "URL")
        fields["url"] = fetch.validate_url(url)
    if "kind" in data or not partial:
        kind = data.get("kind")
        if kind not in ("m3u", "xmltv", "xtream"):
            raise ValueError("Kind must be m3u, xmltv or xtream.")
        fields["kind"] = kind
    if "enabled" in data:
        if type(data["enabled"]) is not bool:
            raise ValueError("Enabled must be true or false.")
        fields["enabled"] = 1 if data["enabled"] else 0
    if "priority" in data:
        if type(data["priority"]) is not int:
            raise ValueError("Priority must be a whole number.")
        fields["priority"] = max(0, min(10000, data["priority"]))
    if kind == "xtream":
        fields |= _xtream_fields(data, partial, fields.get("url"))
    return fields


def categories(value: Any) -> list[str]:
    """A channel's own category list (1 to MAX_CATEGORIES items)."""
    if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
        raise ValueError("Categories must be a list of text, or null.")
    value = [c.strip() for c in value]
    if not 1 <= len(value) <= MAX_CATEGORIES:
        raise ValueError(f"A channel takes 1 to {MAX_CATEGORIES} categories.")
    for category in value:
        if not 1 <= len(category) <= 60:
            raise ValueError("Each category must be 1-60 characters.")
        if _SURROGATE_RE.search(category):
            raise ValueError("A category contains a character that cannot be stored.")
        # ; and | split a category in the feed and the source parser; a quote would
        # reach the feed as ' (m3u.attr_value), so the app and feed would differ.
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in category) or re.search(r'[;|"]', category):
            raise ValueError('A category cannot contain ; | " or control characters.')
    return value


def edit_name(value: Any) -> str:
    """An own channel name; "" resets it."""
    if value is not None and not isinstance(value, str):
        raise ValueError("Name must be text or null.")
    name = (value or "").strip()
    if len(name) > 200 or UNSAFE_TEXT_RE.search(name):
        raise ValueError("Name must be at most 200 characters, without control characters.")
    return name


def edit_logo(value: Any, *, https_only: bool = True) -> str:
    """An own channel logo URL; "" resets it. https only unless ``https_only`` is off (a
    backup may carry an older http one)."""
    if value is not None and not isinstance(value, str):
        raise ValueError("Logo must be a URL or null.")
    logo = (value or "").strip()
    if logo:
        try:
            fetch.validate_url(logo)
        except ValueError as exc:
            raise ValueError(f"Logo: {exc}") from None
        if https_only and not logo.lower().startswith("https://"):
            raise ValueError("Logo must be an https:// URL.")
        if '"' in logo:  # the playlist writes " as ', so the feed would differ
            raise ValueError('Logo URL cannot contain ".')
        if UNSAFE_TEXT_RE.search(logo):
            raise ValueError("Logo URL contains a character feeds cannot carry.")
    return logo


def epg_id(value: Any) -> str:
    """A guide id of a manual mapping; "" means no guide for the channel."""
    text = _require_text(value, "Guide id").strip()
    if len(text) > 300 or any(ord(ch) < 32 for ch in text):
        raise ValueError("Invalid guide id.")
    return text


def setting(key: str, value: Any) -> Any:
    """One setting's cleaned value; an unknown key is refused."""
    if key not in DEFAULT_SETTINGS:
        raise ValueError(f"Unknown setting {key}.")
    default = DEFAULT_SETTINGS[key]
    if isinstance(default, bool):
        if type(value) is not bool:
            raise ValueError(f"{key} must be true or false.")
        return value
    if isinstance(default, int):
        if type(value) is not int:
            raise ValueError(f"{key} must be a whole number.")
        return max(0, min(168 if key == "epg_past_hours" else 60, value))
    text = _require_text(value, key)
    try:
        return fetch.validate_url(text)
    except ValueError as exc:
        raise ValueError(f"{key}: {exc}") from None
