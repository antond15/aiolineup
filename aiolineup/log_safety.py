"""Failure descriptions for failures that can carry request or provider data.

Only the category or error type and the place in this package's code are reported. An
exception's text, arguments and local variables are never read.
"""

import errno
import os
import socket
import sqlite3
import ssl

from . import fetch

_PACKAGE_DIR = os.path.dirname(__file__)


def failure_reason(exc: BaseException | None) -> str:
    # XMLTV uses this formatter too, so resolve its exception after module loading.
    from .xmltv import GuideError

    if exc is None:
        return "unexpected"
    # The admin page shows the reason for these two.
    if isinstance(exc, fetch.FetchError):
        return "fetch"
    if isinstance(exc, GuideError):
        return "guide"
    return _category(exc) + _place(exc)


def _category(exc: BaseException) -> str:
    if isinstance(exc, sqlite3.Error):
        # Errors raised by Python's own sqlite3 code carry no SQLite code.
        code = getattr(exc, "sqlite_errorname", None)
        if isinstance(code, str) and code.startswith("SQLITE_"):
            return f"database ({code})"
        return "database"
    if isinstance(exc, (socket.gaierror, socket.herror, ssl.SSLError)):
        return "I/O"  # these exceptions use their own code spaces
    if isinstance(exc, OSError):
        name = errno.errorcode.get(exc.errno) if type(exc.errno) is int else None
        return f"I/O ({name})" if name else "I/O"
    kind = type(exc)
    # A bare "error" (zlib.error) says nothing without its module.
    if kind.__name__ in ("error", "Error"):
        return f"{kind.__module__}.{kind.__name__}"
    return kind.__name__


def _place(exc: BaseException) -> str:
    """` at caller > place` from this package's frames, or nothing if there are none."""
    frames = []
    tb = exc.__traceback__
    while tb is not None:
        folder, name = os.path.split(tb.tb_frame.f_code.co_filename)
        if folder == _PACKAGE_DIR:
            frames.append((name, tb.tb_lineno))
        tb = tb.tb_next
    if not frames:
        return ""
    *earlier, (name, line) = frames
    place = f"{name}:{line}"
    if not earlier:
        return f" at {place}"
    # Prefer a caller from another file: a helper calling a helper hides who asked.
    caller, caller_line = next((f for f in reversed(earlier) if f[0] != name), earlier[-1])
    return f" at {caller}:{caller_line} > {place}"
