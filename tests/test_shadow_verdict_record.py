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
import shutil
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
        box = tempfile.mkdtemp(prefix="shadow-verdict-")
        previous = append_mod._SHADOW_VERDICT_DIR
        append_mod._SHADOW_VERDICT_DIR = box
        try:
            run = host.exercise("ok", via="config")
            line = append_mod._shadow_record(run.row)
        finally:
            append_mod._SHADOW_VERDICT_DIR = previous
            shutil.rmtree(box, ignore_errors=True)
            host.tearDown()
        self.assertIn("verdict=allow", str(line))
        self.assertIn("ROW-1", str(line))
        self.assertNotIn("unavailable", str(line))


class VerdictRecord(unittest.TestCase):
    def setUp(self):
        self._dir = append_mod._SHADOW_VERDICT_DIR
        self._wait = append_mod._SHADOW_CHILD_WAIT_S
        self.box = tempfile.mkdtemp(prefix="shadow-verdict-")
        append_mod._SHADOW_VERDICT_DIR = self.box
        self._lock = append_mod._shadow_lock_path()
        try:
            os.unlink(self._lock)
        except OSError:
            pass

    def tearDown(self):
        append_mod._SHADOW_VERDICT_DIR = self._dir
        append_mod._SHADOW_CHILD_WAIT_S = self._wait
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        shutil.rmtree(self.box, ignore_errors=True)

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
        with open(append_mod._verdict_path("ROW-1"), "w", encoding="utf-8") as fh:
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


class TheCheckRunsAfterThePost(unittest.TestCase):
    """The referee is not asked until the row is on the board.

    A bounded, fail-open check still makes every post wait for the referee.
    The ruling is that the check never holds a post, so the ask has to come
    after the append and after the read-back that confirms it.
    """

    def test_the_referee_is_not_asked_before_the_row_goes_out(self):
        from tests.test_append_shadow import ShadowAppend
        host = ShadowAppend("test_shift_body_is_the_client_shift_shape")
        host.setUp()
        try:
            run = host.exercise("ok", via="config")
        finally:
            host.tearDown()
        # The check did run...
        self.assertIn(b"shadow-check verdict=", run.stderr)
        self.assertTrue(
            [hit for hit in run.seen if hit["path"] == "/v1/shift"],
            "the referee was never asked, so this case proves nothing")
        # ...and not one referee request, the token mint included, had been
        # answered when the row was sent.
        self.assertEqual(
            0, run.seen_at_append,
            "the referee was asked before the post: the check is holding posts")

    def test_a_slow_referee_does_not_delay_the_post(self):
        from tests.test_append_shadow import ShadowAppend
        host = ShadowAppend("test_shift_body_is_the_client_shift_shape")
        host.setUp()
        try:
            run = host.exercise("slow", via="config")
        finally:
            host.tearDown()
        self.assertEqual(
            0, run.seen_at_append,
            "a slow referee was asked before the post went out")


class ConcurrentRecords(unittest.TestCase):
    """Two checks at once keep both records.

    The log used to be kept tidy by reading it, dropping a row's old lines
    and writing the rest back. Two appends overlapping meant the second read
    the file before the first had written, and its rewrite dropped the first
    line. A verdict log that loses records cannot show that every post was
    checked.
    """

    def setUp(self):
        self._dir = append_mod._SHADOW_VERDICT_DIR
        self.box = tempfile.mkdtemp(prefix="shadow-concurrent-")
        append_mod._SHADOW_VERDICT_DIR = self.box

    def tearDown(self):
        append_mod._SHADOW_VERDICT_DIR = self._dir
        shutil.rmtree(self.box, ignore_errors=True)

    def test_no_record_is_lost_when_checks_overlap(self):
        rows = ["ROW-CONCURRENT-%03d" % n for n in range(40)]
        start = threading.Event()

        def record(row_id):
            start.wait(5)
            append_mod._begin_verdict(row_id)
            append_mod._report_verdict(row_id, "allow")

        workers = [threading.Thread(target=record, args=(row_id,), daemon=True)
                   for row_id in rows]
        for worker in workers:
            worker.start()
        start.set()
        for worker in workers:
            worker.join(30)
        missing = [row_id for row_id in rows
                   if not append_mod._shadow_record(json.dumps([row_id]).encode("utf-8"))]
        self.assertEqual([], missing, "records were lost while checks overlapped")


class TheRecordCarriesNoSensitiveText(unittest.TestCase):
    """The row id is the caller's text, and this file outlives the process."""

    def setUp(self):
        self._dir = append_mod._SHADOW_VERDICT_DIR
        self.box = tempfile.mkdtemp(prefix="shadow-private-")
        append_mod._SHADOW_VERDICT_DIR = self.box

    def tearDown(self):
        append_mod._SHADOW_VERDICT_DIR = self._dir
        shutil.rmtree(self.box, ignore_errors=True)

    def _stored(self):
        """Every byte this check left on disk, the file names included.

        A name is as durable as a line, and the row id is what names the
        file, so an id in a name is the same leak as an id in a line.
        """
        out = []
        for name in sorted(os.listdir(self.box)):
            out.append(name)
            with open(os.path.join(self.box, name), "r", encoding="utf-8") as fh:
                out.append(fh.read())
        return "\n".join(out)

    def test_a_row_id_carrying_an_address_is_not_written_as_it_stands(self):
        """Each id is checked against its OWN text, not a list of bad words.

        Asserting that no dot is stored would pass or fail on the file
        extension and say nothing about the id, which is how a privacy case
        turns green while leaking. These fragments come from the ids below.
        """
        cases = (
            ("ROW-someone@example.com", ("@", "someone", "example")),
            ("ROW Authorization: Bearer hdr.body.sig",
             ("authorization", "bearer", "hdr.body")),
            ("hdr.gcloudshadowtoken.sig", ("gcloudshadowtoken",)),
            ("ROW-https://referee.internal/check", ("://", "referee", "internal")),
        )
        for row_id, fragments in cases:
            with self.subTest(row_id=row_id):
                try:
                    append_mod._report_verdict(row_id, "allow")
                    stored = self._stored().lower()
                    for fragment in fragments:
                        self.assertNotIn(
                            fragment, stored,
                            "%r reached the durable record" % fragment)
                    # And the record is still findable for that row.
                    line = append_mod._shadow_record(json.dumps([row_id]).encode("utf-8"))
                    self.assertIn("verdict=allow", str(line))
                finally:
                    shutil.rmtree(self.box, ignore_errors=True)
                    os.makedirs(self.box, exist_ok=True)

    def test_a_board_shaped_id_is_still_written_in_full(self):
        row_id = "REVIEW-ASK-CONF935-73DEE294-20261207T0357Z"
        append_mod._report_verdict(row_id, "allow")
        self.assertIn(row_id, self._stored())


class AnUnfinishedCheckIsNotAVerdict(unittest.TestCase):
    """Pending is this file's own word and cannot come from a referee."""

    def test_a_referee_answer_of_pending_is_not_accepted(self):
        self.assertEqual("unreachable", append_mod._verdict_for_caller("pending"))
        self.assertEqual("unreachable", append_mod._verdict_for_caller("unavailable"))


if __name__ == "__main__":
    unittest.main()
