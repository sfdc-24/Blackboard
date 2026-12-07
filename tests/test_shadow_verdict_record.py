"""The shadow verdict has to come back as the referee's word and stay readable.

The configured gcloud path runs the check in a child. That child writes one
line on stdout. The parent prints the same line and stores it against the
row. A line that is not a verdict word is unavailable and is not copied
through. The parent stops waiting when the line does not arrive.

Run: python3 tests/test_shadow_verdict_record.py
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import append as append_mod  # noqa: E402

TOKEN = "hdr.gcloudshadowtoken.sig"
ROW_ID = "ROW-RELAY"
DIGEST = "ab" * 32


class _Stdin:
    def __init__(self, data):
        self.buffer = io.BytesIO(data)


class _MemIn:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.buf.extend(data)
        return len(data)

    def flush(self):
        return None

    def close(self):
        return None


class _BlockOut:
    """A stdout that does not yield a line until it is closed."""

    def __init__(self):
        self.closed = threading.Event()

    def readline(self, limit=-1):
        self.closed.wait(30)
        return b""

    def close(self):
        self.closed.set()


def _request():
    return {
        "referee": "https://referee.example/check",
        "source_tag": "writer",
        "row_id": ROW_ID,
        "payload_sha256": DIGEST,
    }


class InProcessRecord(unittest.TestCase):
    """The in-process check stores the referee's word against the posted row."""

    def test_record_is_the_referee_verdict_for_that_row(self):
        from tests.test_append_shadow import ShadowAppend
        host = ShadowAppend("test_shift_body_is_the_client_shift_shape")
        host.setUp()
        fd, log_path = tempfile.mkstemp(prefix="shadow-verdict-", suffix=".log")
        os.close(fd)
        os.unlink(log_path)
        previous = append_mod._SHADOW_VERDICT_LOG
        append_mod._SHADOW_VERDICT_LOG = log_path
        try:
            run = host.exercise("ok", via="config")
            line = append_mod._shadow_record(run.row)
        finally:
            append_mod._SHADOW_VERDICT_LOG = previous
            try:
                os.unlink(log_path)
            except OSError:
                pass
            host.tearDown()
        self.assertIn("verdict=allow", str(line))
        self.assertIn("ROW-1", str(line))
        self.assertNotIn("unavailable", str(line))


class VerdictRecord(unittest.TestCase):
    def setUp(self):
        self._log = append_mod._SHADOW_VERDICT_LOG
        self._wait = append_mod._SHADOW_CHILD_WAIT_S
        fd, self.log_path = tempfile.mkstemp(prefix="shadow-verdict-", suffix=".log")
        os.close(fd)
        os.unlink(self.log_path)
        append_mod._SHADOW_VERDICT_LOG = self.log_path
        self._lock = append_mod._shadow_lock_path()
        try:
            os.unlink(self._lock)
        except OSError:
            pass

    def tearDown(self):
        append_mod._SHADOW_VERDICT_LOG = self._log
        append_mod._SHADOW_CHILD_WAIT_S = self._wait
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        try:
            os.unlink(self.log_path)
        except OSError:
            pass

    def _child_stdout(self, posted):
        body = dict(_request())
        body["lock"] = "n"
        raw = json.dumps(body).encode("utf-8")
        buf = io.BytesIO()
        wrapper = io.TextIOWrapper(buf, encoding="ascii")
        try:
            with mock.patch.object(
                append_mod, "_shadow_post", return_value=posted
            ), mock.patch.object(
                append_mod, "_mint_shadow_token", return_value=TOKEN
            ), mock.patch.object(
                append_mod.sys, "stdin", _Stdin(raw)
            ), mock.patch.object(
                append_mod.sys, "stdout", wrapper
            ):
                append_mod._shadow_child_main()
            return buf.getvalue()
        finally:
            wrapper.detach()

    def test_a_failed_check_does_not_keep_an_older_line(self):
        with open(self.log_path, "w", encoding="utf-8") as fh:
            fh.write("row_id=ROW-1 verdict=deny\n")
        with mock.patch.object(
            append_mod, "_gov_referee", return_value="https://referee.example/check"
        ), mock.patch.object(
            append_mod, "_shadow_ask", side_effect=RuntimeError("boom")
        ):
            append_mod._shadow_check("writer", "ROW-1", "BCB|v=1")
        row = json.dumps(["ROW-1"]).encode("utf-8")
        self.assertIsNone(append_mod._shadow_record(row))

    def test_child_prints_the_referee_verdict(self):
        got = self._child_stdout("allow")
        self.assertEqual(b"shadow-check verdict=allow\n", got)
        self.assertNotIn(TOKEN.encode("ascii"), got)

    def test_child_does_not_print_a_token_shaped_verdict(self):
        got = self._child_stdout(TOKEN)
        self.assertEqual(b"shadow-check verdict=unreachable\n", got)
        self.assertNotIn(TOKEN.encode("ascii"), got)

    def _spawn(self, line, stdout_obj=None):
        seen = {}

        class Proc:
            pid = 1 << 22
            stdin = _MemIn()
            stdout = stdout_obj if stdout_obj is not None else io.BytesIO(line)

            def wait(self, timeout=None):
                return 0

            def kill(self):
                seen["killed"] = True

        def fake_popen(argv, **kwargs):
            seen["stdout"] = kwargs.get("stdout")
            seen["stderr"] = kwargs.get("stderr")
            seen["shell"] = kwargs.get("shell")
            return Proc()

        err = io.StringIO()
        with mock.patch.object(append_mod.subprocess, "Popen", fake_popen), \
                redirect_stderr(err):
            append_mod._spawn_shadow_child(_request())
        return seen, err.getvalue().encode("utf-8")

    def test_parent_relays_the_child_verdict_and_records_the_row(self):
        seen, err = self._spawn(b"shadow-check verdict=allow\n")
        self.assertIs(seen["stdout"], append_mod.subprocess.PIPE)
        self.assertIs(seen["stderr"], append_mod.subprocess.DEVNULL)
        self.assertIs(seen["shell"], False)
        self.assertEqual(b"shadow-check verdict=allow\n", err)
        row = json.dumps([ROW_ID, "2026-01-15T12:00:00.000000Z"]).encode("utf-8")
        line = append_mod._shadow_record(row)
        self.assertIn("row_id=%s" % ROW_ID, str(line))
        self.assertIn("verdict=allow", str(line))
        self.assertNotIn(TOKEN, str(line))

    def test_parent_does_not_relay_a_token_shaped_line(self):
        _seen, err = self._spawn((TOKEN + "\n").encode("ascii"))
        self.assertEqual(b"shadow-check verdict=unreachable\n", err)
        self.assertNotIn(TOKEN.encode("ascii"), err)

    def test_a_denial_is_named_refused(self):
        err = io.StringIO()
        with redirect_stderr(err):
            append_mod._report_verdict("ROW-DENY", "deny")
        self.assertEqual("shadow-check verdict=refused\n", err.getvalue())
        row = json.dumps(["ROW-DENY"]).encode("utf-8")
        self.assertIn("verdict=refused", str(append_mod._shadow_record(row)))
        self.assertNotIn("verdict=deny", str(append_mod._shadow_record(row)))

    def test_parent_does_not_wait_forever_when_the_child_writes_nothing(self):
        append_mod._SHADOW_CHILD_WAIT_S = 0.3
        started = time.monotonic()
        seen, err = self._spawn(b"", stdout_obj=_BlockOut())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertFalse(seen.get("killed"))
        self.assertEqual(b"shadow-check verdict=unreachable\n", err)
        self.assertNotIn(TOKEN.encode("ascii"), err)


if __name__ == "__main__":
    unittest.main()
