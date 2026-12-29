import errno
import functools
import os
import socket
import sqlite3
import ssl
import unittest
import zlib

from aiolineup import fetch, log_safety
from aiolineup.log_safety import failure_reason
from aiolineup.xmltv import GuideError

PACKAGE = os.path.dirname(log_safety.__file__)
MARKER = "synthetic-user:synthetic-p%2Fw?key=synthetic-key"


def at(filename: str, line: int, call):
    """A call to `call` that shows up in a traceback as `filename` at `line`.

    Relative names are placed in the package folder, except ones like "<string>".
    """
    if not filename.startswith("<"):
        filename = os.path.join(PACKAGE, filename)
    code = compile("\n" * (line - 1) + "call()", filename, "exec")
    return functools.partial(exec, code, {"call": call})


def raising(exc: BaseException):
    def call():
        raise exc

    return call


def caught(call) -> BaseException:
    try:
        call()
    except BaseException as exc:
        return exc
    raise AssertionError("nothing was raised")


def reason_at(exc: BaseException) -> str:
    return failure_reason(caught(at("engine.py", 3, raising(exc))))


class FailureReasonTests(unittest.TestCase):
    def test_errors_shown_in_the_admin_page_stay_bare(self):
        self.assertEqual(reason_at(fetch.FetchError(MARKER)), "fetch")
        self.assertEqual(reason_at(GuideError(MARKER)), "guide")

    def test_unexpected_errors_log_their_type(self):
        self.assertEqual(reason_at(RuntimeError(MARKER)), "RuntimeError at engine.py:3")
        self.assertEqual(reason_at(zlib.error(MARKER)), "zlib.error at engine.py:3")

    def test_sqlite_errors_add_their_code_when_sqlite_gave_one(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        query = functools.partial(conn.execute, "SELECT * FROM missing")
        self.assertEqual(
            failure_reason(caught(at("engine.py", 3, query))),
            "database (SQLITE_ERROR) at engine.py:3",
        )
        self.assertEqual(reason_at(sqlite3.Error(MARKER)), "database at engine.py:3")

    def test_io_errors(self):
        self.assertEqual(
            reason_at(OSError(errno.ENOSPC, MARKER, MARKER)), "I/O (ENOSPC) at engine.py:3"
        )
        for error in (socket.gaierror(errno.EPERM, MARKER), ssl.SSLError(1, MARKER)):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(reason_at(error), "I/O at engine.py:3")

    def test_an_error_that_was_never_raised_has_no_place(self):
        self.assertEqual(failure_reason(RuntimeError(MARKER)), "RuntimeError")
        self.assertEqual(failure_reason(OSError(errno.ENOSPC, MARKER)), "I/O (ENOSPC)")
        self.assertEqual(failure_reason(sqlite3.Error(MARKER)), "database")
        self.assertEqual(failure_reason(None), "unexpected")

    def test_frames_outside_the_package_have_no_place(self):
        error = caught(raising(RuntimeError(MARKER)))
        self.assertEqual(failure_reason(error), "RuntimeError")

    def test_the_caller_is_the_nearest_frame_in_another_file(self):
        call = at("db.py", 5, raising(RuntimeError()))
        call = at("db.py", 7, call)
        call = at("engine.py", 11, call)
        call = at("engine.py", 13, call)
        self.assertEqual(failure_reason(caught(call)), "RuntimeError at engine.py:11 > db.py:5")

    def test_frames_in_one_file_show_the_direct_caller(self):
        call = at("db.py", 5, raising(RuntimeError()))
        call = at("db.py", 7, call)
        call = at("db.py", 9, call)
        self.assertEqual(failure_reason(caught(call)), "RuntimeError at db.py:7 > db.py:5")

    def test_only_files_directly_in_the_package_folder_are_named(self):
        call = at(PACKAGE + "-other/sibling.py", 2, raising(RuntimeError()))
        call = at("<string>", 4, call)
        call = at("engine.py", 6, call)
        self.assertEqual(failure_reason(caught(call)), "RuntimeError at engine.py:6")

    def test_a_deep_traceback(self):
        code = compile("def deeper():\n    deeper()\ndeeper()", f"{PACKAGE}/m3u.py", "exec")
        error = caught(functools.partial(exec, code, {}))
        self.assertEqual(failure_reason(error), "RecursionError at m3u.py:2 > m3u.py:2")

    def test_the_text_causes_and_local_variables_stay_out(self):
        def call():
            secret = MARKER
            try:
                raise ValueError(secret)
            except ValueError as cause:
                raise RuntimeError(secret, MARKER) from cause

        result = failure_reason(caught(at("engine.py", 3, call)))
        self.assertEqual(result, "RuntimeError at engine.py:3")


if __name__ == "__main__":
    unittest.main()
