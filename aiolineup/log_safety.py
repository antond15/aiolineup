"""Fixed diagnostics for failures that can carry request or provider data."""

import errno
import socket
import sqlite3
import ssl

from . import fetch


def failure_reason(exc: BaseException | None) -> str:
    # XMLTV uses this formatter too, so resolve its exception after module loading.
    from .xmltv import GuideError

    if isinstance(exc, fetch.FetchError):
        return "fetch"
    if isinstance(exc, GuideError):
        return "guide"
    if isinstance(exc, sqlite3.Error):
        return "database"
    if isinstance(exc, (socket.gaierror, socket.herror, ssl.SSLError)):
        return "I/O"  # these exceptions use their own code spaces
    if isinstance(exc, OSError):
        name = errno.errorcode.get(exc.errno) if type(exc.errno) is int else None
        return f"I/O ({name})" if name else "I/O"
    return "unexpected"
