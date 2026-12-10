"""The shadow verdict has to come back as the referee's word and stay readable.

The configured gcloud path runs the check in a child. That child stores its
answer against the row and writes one line on stdout. The parent prints the
same line. A line that is not a verdict word is unreachable and is not
copied through. The parent stops waiting when the line does not arrive and
says pending; the child's own record is what a reader finds afterwards.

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
from contextlib import redirect_stderr, redirect_stdout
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
        # Still working is pending, not unreachable: the child answers later.
        self.assertEqual(b"shadow-check verdict=pending\n", err)
        self.assertEqual("pending", append_mod._recorded_word(ROW_ID))
        self.assertNotIn(TOKEN.encode("ascii"), err)

    def test_a_child_that_closes_its_line_unwritten_is_unreachable(self):
        # It exited without an answer: failed outright, and nothing is coming.
        _seen, err = self._spawn(b"")
        self.assertEqual(b"shadow-check verdict=unreachable\n", err)
        self.assertEqual("unreachable", append_mod._recorded_word(ROW_ID))


class _Tee:
    """The child's stdout: the real pipe to the parent, and a copy for the test."""

    def __init__(self, raw):
        self.raw = raw
        self.copy = bytearray()

    def write(self, data):
        self.copy.extend(data)
        return self.raw.write(data)

    def flush(self):
        self.raw.flush()


class _LateChild:
    """A stand-in for the child PROCESS, running the real child CODE.

    subprocess gives the parent a real pipe, so this does too: the parent's
    bounded read is the real one, on a real file descriptor. The child side
    is the real _shadow_child_main in a thread, started when the parent
    closes its stdin, as a real child starts work once the request is in.
    Only the mint and the referee call are stand-ins, set by each case.
    """

    pid = 1 << 22

    def __init__(self):
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb")
        self.out = _Tee(os.fdopen(write_fd, "wb"))
        self.stdin = self
        self.request = bytearray()
        self.thread = None

    def write(self, data):
        self.request.extend(data)
        return len(data)

    def flush(self):
        return None

    def close(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def _run(self):
        try:
            append_mod._shadow_child_main(io.BytesIO(bytes(self.request)), self.out)
        finally:
            try:
                self.out.raw.close()
            except OSError:
                pass

    def finish(self, test):
        test.assertIsNotNone(self.thread, "the child was never started")
        self.thread.join(15)
        test.assertFalse(self.thread.is_alive(), "the child did not finish")

    def kill(self):
        return None

    def wait(self, timeout=None):
        return 0


class ALateAnswerIsStillRecorded(unittest.TestCase):
    """The gcloud child answers after the parent has gone, and the answer is kept.

    Measured on a Windows laptop: a mint took 8 to 30 seconds, the parent
    waited 2, and every post was stored as unreachable because the child
    only ever told the parent. Here the mint takes longer than the parent's
    wait, as it does there, and the cases ask what a reader finds: pending
    while the child works, then the child's own answer, and never an older
    child's answer over a newer one.
    """

    MINT_S = 1.2
    WAIT_S = 0.3

    def setUp(self):
        self._dir = append_mod._SHADOW_VERDICT_DIR
        self._wait = append_mod._SHADOW_CHILD_WAIT_S
        self._uri = os.environ.get("BOARD_VERDICT_URI")
        self.box = tempfile.mkdtemp(prefix="shadow-late-")
        self.fleet = tempfile.mkdtemp(prefix="shadow-late-fleet-")
        append_mod._SHADOW_VERDICT_DIR = self.box
        append_mod._SHADOW_CHILD_WAIT_S = self.WAIT_S
        os.environ["BOARD_VERDICT_URI"] = self.fleet
        self._lock = append_mod._shadow_lock_path()
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.thread is not None:
                child.thread.join(15)
            try:
                child.stdout.close()
            except OSError:
                pass
        append_mod._SHADOW_VERDICT_DIR = self._dir
        append_mod._SHADOW_CHILD_WAIT_S = self._wait
        if self._uri is None:
            os.environ.pop("BOARD_VERDICT_URI", None)
        else:
            os.environ["BOARD_VERDICT_URI"] = self._uri
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        shutil.rmtree(self.box, ignore_errors=True)
        shutil.rmtree(self.fleet, ignore_errors=True)

    def _stand_ins(self, mint, answer="allow"):
        """The mint and the referee call. The token reaches the call and nothing else."""
        seen = {}

        def slow_mint(referee):
            time.sleep(self.MINT_S)
            return mint() if callable(mint) else mint

        def post(referee, source_tag, row_id, deadline, token, payload_sha256):
            seen["token"] = token
            return answer

        return seen, (
            mock.patch.object(append_mod, "_mint_shadow_token", side_effect=slow_mint),
            mock.patch.object(append_mod, "_shadow_post", side_effect=post),
        )

    def _parent(self, child):
        """One parent post that starts `child`. Returns (seconds, stderr bytes)."""
        self.children.append(child)
        err = io.StringIO()
        with mock.patch.object(
                append_mod.subprocess, "Popen", lambda argv, **kwargs: child), \
                redirect_stderr(err):
            started = time.monotonic()
            append_mod._spawn_shadow_child(_request())
            elapsed = time.monotonic() - started
        return elapsed, err.getvalue().encode("utf-8")

    def _reader(self):
        """What scripts/post_verdict.py prints for the row, run as a reader would."""
        import post_verdict
        out = io.StringIO()
        with redirect_stdout(out):
            post_verdict.main([ROW_ID])
        return out.getvalue()

    def assert_no_token_anywhere(self, *blobs):
        needle = TOKEN.encode("ascii")
        for blob in blobs:
            self.assertNotIn(needle, bytes(blob))
        for root in (self.box, self.fleet):
            for name, data in _files_under(root):
                self.assertNotIn(needle, data, name)
                self.assertNotIn(needle, name.encode("utf-8"), name)
        if os.path.isfile(self._lock):
            with open(self._lock, "rb") as fh:
                self.assertNotIn(needle, fh.read())

    def test_a_mint_slower_than_the_wait_leaves_pending_then_the_answer(self):
        """(a) and (d) and (e): pending from the parent, then the referee's own word."""
        seen, patches = self._stand_ins(TOKEN, answer="allow")
        child = _LateChild()
        with patches[0], patches[1]:
            elapsed, err = self._parent(child)
            # (d) The parent is back within its bound, long before the mint ends.
            self.assertLess(elapsed, self.WAIT_S + 0.6)
            self.assertLess(elapsed, self.MINT_S)
            # (a) It says pending, and the record says pending: not unreachable.
            self.assertEqual(b"shadow-check verdict=pending\n", err)
            self.assertEqual("pending", append_mod._recorded_word(ROW_ID))
            self.assertIsNone(append_mod._shadow_record([ROW_ID]))
            self.assertIsNone(append_mod._fleet_record(ROW_ID))
            child.finish(self)
        # (a) The child stored the referee's answer itself, here and in the fleet copy.
        self.assertEqual("allow", append_mod._recorded_word(ROW_ID))
        self.assertEqual("row_id=%s verdict=allow" % ROW_ID,
                         append_mod._shadow_record([ROW_ID]))
        self.assertEqual("row_id=%s verdict=allow" % ROW_ID, append_mod._fleet_record(ROW_ID))
        shown = self._reader()
        self.assertIn("local: row_id=%s verdict=allow" % ROW_ID, shown)
        self.assertIn("fleet: row_id=%s verdict=allow" % ROW_ID, shown)
        # The token went to the referee call and nowhere else.
        self.assertEqual(TOKEN, seen["token"])
        self.assertEqual(b"shadow-check verdict=allow\n", bytes(child.out.copy))
        self.assert_no_token_anywhere(err, child.out.copy, shown.encode("utf-8"))
        # The child let go of the single-flight lock it was handed.
        self.assertFalse(os.path.exists(self._lock))

    def test_a_failed_mint_leaves_unavailable_never_pending(self):
        """(b) No token, or a mint that raises: the record ends as unavailable."""

        def raises():
            raise RuntimeError("id token unavailable")

        for name, mint in (("no-token", None), ("raises", raises)):
            with self.subTest(mint=name):
                shutil.rmtree(self.box, ignore_errors=True)
                os.makedirs(self.box, exist_ok=True)
                seen, patches = self._stand_ins(mint)
                child = _LateChild()
                with patches[0], patches[1]:
                    _elapsed, err = self._parent(child)
                    self.assertEqual(b"shadow-check verdict=pending\n", err)
                    child.finish(self)
                self.assertNotIn("token", seen, "the referee was called with no token")
                self.assertEqual("unavailable", append_mod._recorded_word(ROW_ID))
                self.assertEqual("row_id=%s verdict=unavailable" % ROW_ID,
                                 append_mod._shadow_record([ROW_ID]))
                self.assertEqual("row_id=%s verdict=unavailable" % ROW_ID,
                                 append_mod._fleet_record(ROW_ID))
                self.assertIn("local: row_id=%s verdict=unavailable" % ROW_ID, self._reader())
                self.assertEqual(b"shadow-check verdict=unavailable\n", bytes(child.out.copy))
                self.assert_no_token_anywhere(err, child.out.copy)

    def test_an_older_child_does_not_overwrite_a_later_posts_verdict(self):
        """(c) A later post of the same row, skipped by the live lock, keeps its word."""
        _seen, patches = self._stand_ins(TOKEN, answer="allow")
        older = _LateChild()
        with patches[0], patches[1]:
            _elapsed, err = self._parent(older)
            self.assertEqual(b"shadow-check verdict=pending\n", err)
            # The later post finds the older child's lock: no child of its own,
            # so it says unreachable, a final word, and not pending.
            later = io.StringIO()
            with mock.patch.object(
                    append_mod.subprocess, "Popen",
                    side_effect=AssertionError("a second child while the lock is live")), \
                    redirect_stderr(later):
                append_mod._spawn_shadow_child(_request())
            self.assertEqual("shadow-check verdict=unreachable\n", later.getvalue())
            self.assertEqual("unreachable", append_mod._recorded_word(ROW_ID))
            older.finish(self)
        # The older child's answer arrived after the later post's word, and lost.
        self.assertEqual("unreachable", append_mod._recorded_word(ROW_ID))
        self.assertEqual("row_id=%s verdict=unreachable" % ROW_ID,
                         append_mod._fleet_record(ROW_ID))
        # It still answered its own parent's pipe; only the record is not its to change.
        self.assertEqual(b"shadow-check verdict=allow\n", bytes(older.out.copy))

    def test_an_older_child_does_not_overwrite_a_later_in_process_check(self):
        """(c) The same, when the later post was checked in process and refused."""
        _seen, patches = self._stand_ins(TOKEN, answer="allow")
        older = _LateChild()
        with patches[0], patches[1]:
            self._parent(older)
            append_mod._begin_verdict(ROW_ID)
            with redirect_stderr(io.StringIO()):
                append_mod._report_verdict(ROW_ID, "deny")
            older.finish(self)
        self.assertEqual("refused", append_mod._recorded_word(ROW_ID))
        self.assertEqual("row_id=%s verdict=refused" % ROW_ID, append_mod._fleet_record(ROW_ID))

    def test_a_referee_answering_a_reserved_word_is_unreachable_in_the_record(self):
        """The child keeps "unavailable" for its own failures only, never from a referee."""
        for answer in ("unavailable", "pending", TOKEN):
            with self.subTest(answer=answer):
                shutil.rmtree(self.box, ignore_errors=True)
                os.makedirs(self.box, exist_ok=True)
                _seen, patches = self._stand_ins(TOKEN, answer=answer)
                child = _LateChild()
                with patches[0], patches[1]:
                    self._parent(child)
                    child.finish(self)
                self.assertEqual("unreachable", append_mod._recorded_word(ROW_ID))
                self.assert_no_token_anywhere(child.out.copy)


def _files_under(root):
    for base, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(base, name)
            with open(path, "rb") as fh:
                yield path, fh.read()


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
