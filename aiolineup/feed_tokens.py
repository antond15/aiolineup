"""The secrets in the feed URLs. The database owns them: one row per consumer, for now one row."""

from __future__ import annotations

import hmac
import logging
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import Config
from .db import Database
from .log_safety import failure_reason

log = logging.getLogger("aiolineup")

_FORMAT = re.compile(r"[A-Za-z0-9_-]{16,}")


@contextmanager
def _durable(db: Database) -> Iterator[sqlite3.Connection]:
    """A write that is on the disk when it returns. Other writes may be lost in a power cut
    (synchronous=NORMAL), which here would bring a replaced token back."""
    conn = db.conn()
    conn.execute("PRAGMA synchronous=FULL")
    try:
        with conn as c:
            yield c
    finally:
        conn.execute("PRAGMA synchronous=NORMAL")


def _file(cfg: Config) -> Path:
    """Where versions up to schema 8 kept a generated token."""
    return cfg.data_dir / "feed_token"


def _initial(cfg: Config) -> str:
    token = cfg.feed_token
    if not token and _file(cfg).exists():
        token = _file(cfg).read_text().strip()
    token = token or secrets.token_hex(32)
    if not _FORMAT.fullmatch(token):
        raise SystemExit("FEED_TOKEN must be at least 16 characters of [A-Za-z0-9_-].")
    return token


def ensure(db: Database, cfg: Config) -> None:
    """Give a database without a token its first one: FEED_TOKEN on a new install or at the
    upgrade to schema 9. An existing token always wins, so nothing can undo a replacement."""
    with _durable(db) as c:
        if not c.execute("SELECT 1 FROM feed_tokens").fetchone():
            c.execute(
                "INSERT INTO feed_tokens (token, created_at) VALUES (?, ?)",
                (_initial(cfg), time.time()),
            )
    _drop_replaced_file(db, cfg)


def _drop_replaced_file(db: Database, cfg: Config) -> None:
    """Delete the old file once its token is replaced, or a lost database would bring that token
    back. Until then an older version still finds it. Also run at a start, after a crash."""
    try:
        path = _file(cfg)
        if path.exists() and not match(db, path.read_text().strip()):
            path.unlink()
    except (OSError, UnicodeError) as exc:
        log.warning("could not remove the old feed_token file: %s", failure_reason(exc))


def current(db: Database) -> sqlite3.Row:
    """The token of the links shown in the UI."""
    row = db.one("SELECT id, token, created_at FROM feed_tokens ORDER BY id")
    if row is None:
        raise RuntimeError("the database has no feed token")
    return row


def match(db: Database, given: str) -> sqlite3.Row | None:
    """The row this token belongs to. Every row is compared, in constant time."""
    found = None
    for row in db.query("SELECT id, token FROM feed_tokens"):
        if hmac.compare_digest(given.encode(), row["token"].encode()):
            found = row
    return found


def replace(db: Database, cfg: Config, token_id: object, created_at: object) -> str | None:
    """Replace the token the caller saw and return the new one; the old one is refused from the
    commit on. None when it was already replaced, so a repeated request cannot kill links just
    handed out."""
    token = secrets.token_hex(32)
    with _durable(db) as c:
        # Compared here, not in SQL: the values come from a request and may not fit SQLite.
        rows = c.execute("SELECT id, created_at FROM feed_tokens").fetchall()
        if not any((r["id"], r["created_at"]) == (token_id, created_at) for r in rows):
            return None
        # Always later than the old time, even after a clock change: it tells the tokens apart.
        now = max(time.time(), math.nextafter(created_at, math.inf))
        c.execute(
            "UPDATE feed_tokens SET token = ?, created_at = ? WHERE id = ?",
            (token, now, token_id),
        )
    _drop_replaced_file(db, cfg)
    log.info("feed token replaced")
    return token
