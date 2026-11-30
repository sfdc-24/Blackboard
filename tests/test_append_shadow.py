"""Shadow governance check on the board append path.

After a row is valid and before it is written, the writer may ask a referee.
A referee that is down, slower than the 2s budget, or returns HTTP 500 must
leave the append's own output and the written row byte-for-byte identical to
a run that skips the call, and must not print the bearer token.

A referee URL whose scheme is not https is refused before a token is minted
and before any call is made. The append still succeeds.

The clock is frozen so two runs stamp the same timestamp. The only way the
written bytes can differ is if the check changes them.

No network. The referee, the metadata server, and the identity endpoint are
one local stub. The referee URL under test is https; the stub speaks http,
and the test double rewrites only that local call after the scheme check.

Run: python3 tests/test_append_shadow.py
"""
import datetime
import io
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import append as append_mod  # noqa: E402

# Obviously fake. Three segments so it is shaped like an ID token. If this
# string shows up in the append output, the check printed a credential.
ID_TOKEN = "hdr.shadowtoken.sig"
ACCESS_TOKEN = "meta-access-shadow"
CALLER = "caller@example.com"
SLOW_SECONDS = 8.0
# Above the 2s budget by enough to absorb a slow scheduler, and well under
# SLOW_SECONDS, so waiting out the stub fails this bound.
MAX_ELAPSED = 4.0

ROW_ID = "ROW-1"
SOURCE = "writer"
PAYLOAD = "BCB|v=1|id=ROW-1|phase=RESULT|from=writer|to=writer"


class _Clock:
    timezone = datetime.timezone

    class datetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 15, 12, 0, 0, 123456, tzinfo=tz)


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(self, handler):
        self.ready = threading.Event()
        self.mode = "ok"
        self.seen = []
        super().__init__(("127.0.0.1", 0), handler)

    def serve_forever(self, poll_interval=0.05):
        self.ready.set()
        super().serve_forever(poll_interval)

    def handle_error(self, request, client_address):
        return


class _Stub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _read(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(n) if n else b""

    def _note(self, body):
        self.server.seen.append({
            "method": self.command,
            "path": urllib.parse.urlsplit(self.path).path,
            "authorization": self.headers.get("Authorization"),
            "flavor": self.headers.get("Metadata-Flavor"),
            "body": body,
        })

    def _reply(self, code, body):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        body = self._read()
        self._note(body)
        if self.path.split("?", 1)[0].endswith("/token"):
            self._reply(200, json.dumps({
                "access_token": ACCESS_TOKEN,
                "expires_in": 3600,
                "token_type": "Bearer",
            }))
            return
        self._reply(404, "{}")

    def do_POST(self):
        body = self._read()
        self._note(body)
        path = urllib.parse.urlsplit(self.path).path
        if path.endswith(":generateIdToken"):
            self._reply(200, json.dumps({"token": ID_TOKEN}))
            return
        if path == "/v1/shift":
            if self.server.mode == "slow":
                time.sleep(SLOW_SECONDS)
            if self.server.mode == "500":
                # Echo the credential. A correct check drops this body.
                self._reply(500, json.dumps({
                    "detail": ID_TOKEN,
                    "access": ACCESS_TOKEN,
                }))
                return
            self._reply(200, json.dumps({"verdict": "allow"}))
            return
        self._reply(404, "{}")


class _Run:
    def __init__(self, stdout, stderr, body, row, elapsed, seen, referee):
        self.stdout = stdout
        self.stderr = stderr
        self.body = body
        self.row = row
        self.elapsed = elapsed
        self.seen = seen
        self.referee = referee


class ShadowAppend(unittest.TestCase):
    def setUp(self):
        self._datetime = append_mod.datetime
        append_mod.datetime = _Clock
        self._env = {
            "GOV_REFEREE_URL": os.environ.get("GOV_REFEREE_URL"),
            "GOV_CALLER_SA": os.environ.get("GOV_CALLER_SA"),
            "BOARD_SPILL_URI": os.environ.get("BOARD_SPILL_URI"),
        }
        self.spill = tempfile.TemporaryDirectory()
        os.environ["BOARD_SPILL_URI"] = self.spill.name
        fd, self.row_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        Path(self.row_path).write_text(json.dumps({
            "row_id": ROW_ID,
            "source_tag": SOURCE,
            "payload": PAYLOAD,
        }), encoding="utf-8")
        self._argv = sys.argv
        self._check = append_mod.signature.check
        self._fetch = append_mod.fetch
        self._read_rows = append_mod.read_rows
        self._load_env = append_mod.load_env
        self._meta = append_mod._METADATA_TOKEN_URL
        self._iam = append_mod._IAM_ID_TOKEN_PREFIX
        self._open = append_mod._open

    def tearDown(self):
        append_mod.datetime = self._datetime
        append_mod.signature.check = self._check
        append_mod.fetch = self._fetch
        append_mod.read_rows = self._read_rows
        append_mod.load_env = self._load_env
        append_mod._METADATA_TOKEN_URL = self._meta
        append_mod._IAM_ID_TOKEN_PREFIX = self._iam
        append_mod._open = self._open
        sys.argv = self._argv
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.unlink(self.row_path)
        self.spill.cleanup()

    def exercise(self, mode):
        server = _Server(_Stub)
        server.mode = "500" if mode == "500" else ("slow" if mode == "slow" else "ok")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.assertTrue(server.ready.wait(2), "stub did not start")
        host, port = server.server_address
        http_base = "http://%s:%d" % (host, port)
        # Held open and not listening, so the port stays ours and connect
        # is refused for the whole call.
        held = socket.socket()
        held.bind(("127.0.0.1", 0))
        referee = None
        if mode == "down":
            referee = "https://127.0.0.1:%d" % held.getsockname()[1]
        elif mode in ("slow", "500"):
            referee = "https://%s:%d" % (host, port)
        elif mode == "cleartext":
            referee = "http://127.0.0.1:%d" % held.getsockname()[1]
        os.environ["GOV_CALLER_SA"] = CALLER
        if referee is None:
            os.environ.pop("GOV_REFEREE_URL", None)
        else:
            os.environ["GOV_REFEREE_URL"] = referee
        append_mod._METADATA_TOKEN_URL = http_base + "/metadata/token"
        append_mod._IAM_ID_TOKEN_PREFIX = http_base + "/iam/"
        sent = {}

        def fetch(url, data=None, tries=None):
            sent["body"] = json.dumps(data).encode("utf-8")
            sent["row"] = json.dumps(data["sheetRow"]).encode("utf-8")
            sent["sheet"] = list(data["sheetRow"])
            return '{"ok":true}'

        def read_rows(env, match=None):
            return {"rows": [list(sent["sheet"])]}

        append_mod.fetch = fetch
        append_mod.read_rows = read_rows
        append_mod.load_env = lambda: {
            "BUS_URL": "https://example.invalid/bus",
            "BUS_SECRET": "unused-in-this-test",
        }
        append_mod.signature.check = lambda *a, **k: []
        real_open = append_mod._open

        def open_local(req, timeout):
            # The scheme check has already accepted https. The stub is http.
            url = req.full_url
            prefix = "https://127.0.0.1:"
            if isinstance(url, str) and url.startswith(prefix):
                req.full_url = "http://127.0.0.1:" + url[len(prefix):]
            return real_open(req, timeout)

        append_mod._open = open_local
        sys.argv = ["append.py", self.row_path]
        out, err = io.StringIO(), io.StringIO()
        started = time.monotonic()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                append_mod.main()
            elapsed = time.monotonic() - started
        finally:
            append_mod._open = real_open
            server.shutdown()
            server.server_close()
            held.close()
        self.assertIn("body", sent, "append did not write")
        return _Run(
            out.getvalue().encode("utf-8"),
            err.getvalue().encode("utf-8"),
            sent["body"],
            sent["row"],
            elapsed,
            list(server.seen),
            referee,
        )

    def assert_unchanged(self, skipped, got):
        self.assertEqual(skipped.stdout, got.stdout)
        self.assertEqual(skipped.body, got.body)
        self.assertEqual(skipped.row, got.row)
        self.assertEqual(b"", skipped.stderr)
        self.assertEqual([], skipped.seen)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), got.stdout)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), got.stderr)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), got.body)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), got.row)
        self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), got.stdout)
        self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), got.stderr)
        self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), got.body)
        blob = got.stdout + got.stderr
        self.assertNotIn(CALLER.encode("utf-8"), blob)
        if got.referee:
            self.assertNotIn(got.referee.encode("utf-8"), blob)
        self.assertEqual(b"shadow-check verdict=unavailable\n", got.stderr)

    def test_down_referee_matches_a_skipped_call(self):
        skipped = self.exercise(None)
        got = self.exercise("down")
        self.assert_unchanged(skipped, got)
        self.assertLess(got.elapsed, MAX_ELAPSED)
        minted = [hit for hit in got.seen if hit["path"].endswith(":generateIdToken")]
        self.assertEqual(1, len(minted))
        self.assertEqual(got.referee, json.loads(minted[0]["body"])["audience"])
        self.assertEqual("Bearer " + ACCESS_TOKEN, minted[0]["authorization"])
        self.assertFalse(any(hit["path"] == "/v1/shift" for hit in got.seen))
        meta = [hit for hit in got.seen if hit["path"].endswith("/token")]
        self.assertEqual(1, len(meta))
        self.assertEqual("Google", meta[0]["flavor"])

    def test_slow_referee_matches_a_skipped_call(self):
        skipped = self.exercise(None)
        got = self.exercise("slow")
        self.assert_unchanged(skipped, got)
        self.assertGreaterEqual(got.elapsed, 1.0)
        self.assertLess(got.elapsed, MAX_ELAPSED)
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual("Bearer " + ID_TOKEN, shift[0]["authorization"])

    def test_http_500_matches_a_skipped_call(self):
        skipped = self.exercise(None)
        got = self.exercise("500")
        self.assert_unchanged(skipped, got)
        self.assertLess(got.elapsed, MAX_ELAPSED)
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(
            {"agent": SOURCE, "action": "board_append", "target": ROW_ID},
            json.loads(shift[0]["body"]),
        )
        self.assertEqual("Bearer " + ID_TOKEN, shift[0]["authorization"])

    def test_http_url_mints_no_token_and_makes_no_call(self):
        skipped = self.exercise(None)
        with mock.patch.object(
            append_mod, "_mint_id_token", side_effect=AssertionError("mint")
        ) as mint, mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("urlopen")
        ) as urlopen, mock.patch(
            "urllib.request.Request", side_effect=AssertionError("request")
        ) as request, mock.patch(
            "urllib.request.OpenerDirector.open", side_effect=AssertionError("open")
        ) as opened:
            got = self.exercise("cleartext")
        mint.assert_not_called()
        urlopen.assert_not_called()
        request.assert_not_called()
        opened.assert_not_called()
        self.assertTrue(got.referee.startswith("http://"))
        self.assertFalse(got.referee.startswith("https://"))
        self.assertEqual(skipped.stdout, got.stdout)
        self.assertEqual(skipped.body, got.body)
        self.assertEqual(skipped.row, got.row)
        self.assertEqual([], got.seen)
        self.assertEqual(b"shadow-check verdict=skipped\n", got.stderr)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), got.stdout + got.stderr + got.body)
        self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), got.stdout + got.stderr + got.body)


if __name__ == "__main__":
    unittest.main()
