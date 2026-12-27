"""Looks up the newest published release, so the UI can say that an update is available."""

from __future__ import annotations

import json
import re
import zlib
from pathlib import Path

from . import fetch

REPO_URL = "https://github.com/antond15/aiolineup"
# GitHub leaves drafts and pre-releases out of "latest".
LATEST_URL = "https://api.github.com/repos/antond15/aiolineup/releases/latest"
CHECK_SECONDS = 24 * 3600
MAX_BYTES = 1024 * 1024  # the answer carries the release notes
TOTAL_TIMEOUT = 15  # seconds; refreshes wait for the worker meanwhile


def parse_version(text: object) -> tuple[int, ...] | None:
    """(1, 2, 3) for "1.2.3" or "v1.2.3"; None for anything else."""
    m = isinstance(text, str) and re.fullmatch(r"v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})", text)
    return tuple(int(part) for part in m.groups()) if m else None


def release_url(version: str) -> str:
    return f"{REPO_URL}/releases/tag/v{version}"


def fetch_latest(tmp: Path, *, timeout: float, allow_private: bool) -> str:
    """The newest release as "1.2.3". Raises FetchError when it cannot be read."""
    try:
        fetch.download_to_file(
            LATEST_URL,
            tmp,
            timeout=timeout,
            max_bytes=MAX_BYTES,
            allow_private=allow_private,
            total_timeout=TOTAL_TIMEOUT,
        )
        fh, reader = fetch.open_maybe_gzip(tmp, MAX_BYTES)
        with fh:
            data = json.loads(reader.read(MAX_BYTES + 1))
    except (
        fetch.NotModified,
        ValueError,
        OSError,
        EOFError,
        zlib.error,
        RecursionError,
    ) as exc:
        raise fetch.FetchError(f"Unreadable release answer: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    tag = data.get("tag_name") if isinstance(data, dict) else None
    version = ".".join(map(str, parse_version(tag) or ()))
    # Only the exact form release_url() builds, so the link always finds the release.
    if not version or tag != f"v{version}":
        raise fetch.FetchError("The latest release has no usable version.")
    return version
