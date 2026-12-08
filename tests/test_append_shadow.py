"""Shadow governance check on the board append path.

After a row is valid and before it is written, the writer may ask a referee.
A referee that is down, slower than the 2s budget, or returns HTTP 500,
400, or 403 must leave the append's own output and the written row
byte-for-byte identical to a run that skips the call, and must not print
the bearer token. 400 and 403 are logged as verdict=refused. A down,
slow, or HTTP 500 referee is logged as verdict=unreachable. The append
still lands. The verdict does not hold, skip, queue, or retry it.

A referee URL whose scheme is not https is refused before a token is minted
and before any call is made. The append still succeeds.

The ID token is minted once per process and kept in memory until five minutes
before it expires. The 2s cap covers the HTTP call. A mint that sleeps past
that bound must not hold the append.

The clock is frozen so two runs stamp the same timestamp. The only way the
written bytes can differ is if the check changes them.

No network. The referee, the metadata server, and the identity endpoint are
one local stub. The referee URL under test is https; the stub speaks http,
and the test double rewrites only that local call after the scheme check.
This file does not shell out to gcloud, so it does not need a Windows shim.

Run: python3 tests/test_append_shadow.py
"""
import base64
import datetime
import hashlib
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
# What a post on a box with NO referee prints (Blackboard 520, finding 1). This used to be b"", and every
# "matches a skipped call" case below took that silence as its reference: the suite was green BECAUSE of
# the gap, since a post nobody checked was indistinguishable from one that was. A skip now says so. The
# owner's off switch, GOV_HOOK=0, is a different thing and still prints nothing.
UNCHECKED_LINE = b"shadow-check verdict=unchecked\n"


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
            if self.server.mode == "slow-mint":
                time.sleep(SLOW_SECONDS)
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
            if self.server.mode in ("400", "403"):
                self._reply(int(self.server.mode), json.dumps({"error": "refused"}))
                return
            if self.server.mode == "deny":
                # A referee that answers cleanly and REFUSES the row. Not an error: a
                # 200 with a refusing verdict. The check is shadow, so this must change
                # the verdict line and nothing else.
                self._reply(200, json.dumps({"verdict": "deny"}))
                return
            self._reply(200, json.dumps({"verdict": "allow"}))
            return
        self._reply(404, "{}")


class _Run:
    def __init__(self, stdout, stderr, body, row, elapsed, seen, referee,
                 seen_at_append=0):
        # Referee requests already answered when the append was sent.
        self.seen_at_append = seen_at_append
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
            "GOV_CALLER_AGENT": os.environ.get("GOV_CALLER_AGENT"),
            "GOV_INSTANCE_TAG": os.environ.get("GOV_INSTANCE_TAG"),
            "BOARD_SPILL_URI": os.environ.get("BOARD_SPILL_URI"),
            "GOV_HOOK": os.environ.get("GOV_HOOK"),
            "GOV_HOOK_CONFIG": os.environ.get("GOV_HOOK_CONFIG"),
            "CLUTCH_REFEREE_URL": os.environ.get("CLUTCH_REFEREE_URL"),
        }
        # A real ~/.clutch/board-hook.json or launcher env must not reach the stub runs.
        os.environ.pop("GOV_HOOK", None)
        os.environ.pop("CLUTCH_REFEREE_URL", None)
        os.environ["GOV_HOOK_CONFIG"] = os.path.join(
            tempfile.gettempdir(), "blackboard-no-such-board-hook.json")
        os.environ.pop("GOV_CALLER_AGENT", None)
        os.environ.pop("GOV_INSTANCE_TAG", None)
        self.spill = tempfile.TemporaryDirectory()
        os.environ["BOARD_SPILL_URI"] = self.spill.name
        self.hook_config = os.path.join(self.spill.name, "board-hook.json")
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
        append_mod._clear_id_token_cache()

    def tearDown(self):
        append_mod.datetime = self._datetime
        append_mod.signature.check = self._check
        append_mod.fetch = self._fetch
        append_mod.read_rows = self._read_rows
        append_mod.load_env = self._load_env
        append_mod._METADATA_TOKEN_URL = self._meta
        append_mod._IAM_ID_TOKEN_PREFIX = self._iam
        append_mod._open = self._open
        append_mod._clear_id_token_cache()
        sys.argv = self._argv
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.unlink(self.row_path)
        self.spill.cleanup()

    def exercise(self, mode, calls=1, via="env", row=None):
        append_mod._clear_id_token_cache()
        server = _Server(_Stub)
        server.mode = mode if mode in (
            "500", "400", "403", "slow", "slow-mint", "deny") else "ok"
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
        elif mode in ("slow", "500", "400", "403", "ok", "slow-mint", "deny"):
            referee = "https://%s:%d" % (host, port)
        elif mode == "cleartext":
            referee = "http://127.0.0.1:%d" % held.getsockname()[1]
        if row is not None:
            Path(self.row_path).write_text(json.dumps(row), encoding="utf-8")
        if via == "env":
            os.environ["GOV_CALLER_SA"] = CALLER
            if referee is None:
                os.environ.pop("GOV_REFEREE_URL", None)
            else:
                os.environ["GOV_REFEREE_URL"] = referee
        else:
            # Default on: nothing exported. The local config file names the
            # caller, and the referee comes from that file ("config") or from
            # the release launcher's CLUTCH_REFEREE_URL ("clutch").
            os.environ.pop("GOV_REFEREE_URL", None)
            os.environ.pop("GOV_CALLER_SA", None)
            cfg = {"caller_sa": CALLER}
            if via == "config" and referee is not None:
                cfg["referee_url"] = referee
            if via == "clutch" and referee is not None:
                os.environ["CLUTCH_REFEREE_URL"] = referee
            Path(self.hook_config).write_text(json.dumps(cfg), encoding="utf-8")
            os.environ["GOV_HOOK_CONFIG"] = self.hook_config
        append_mod._METADATA_TOKEN_URL = http_base + "/metadata/token"
        append_mod._IAM_ID_TOKEN_PREFIX = http_base + "/iam/"
        sent = {}

        def fetch(url, data=None, tries=None):
            # How many referee requests had been answered by the moment the
            # row went out. Zero is the contract: the check runs after the
            # post, so nothing the referee does can delay a post.
            sent["seen_at_append"] = len(server.seen)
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
                for _ in range(calls):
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
            sent.get("seen_at_append", 0),
        )

    def assert_unchanged(self, skipped, got, verdict=b"unreachable"):
        self.assertEqual(skipped.stdout, got.stdout)
        self.assertEqual(skipped.body, got.body)
        self.assertEqual(skipped.row, got.row)
        self.assertEqual(UNCHECKED_LINE, skipped.stderr)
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
        self.assertEqual(b"shadow-check verdict=" + verdict + b"\n", got.stderr)
        self.assert_token_not_on_disk()

    def assert_token_not_on_disk(self):
        for path in Path(self.spill.name).rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(ID_TOKEN.encode("utf-8"), data)
                self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), data)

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
        self.assertEqual(_shift_body(), json.loads(shift[0]["body"]))
        self.assertEqual("Bearer " + ID_TOKEN, shift[0]["authorization"])

    def test_shift_body_is_the_client_shift_shape(self):
        got = self.exercise("ok")
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(_shift_body(), json.loads(shift[0]["body"]))
        self.assertEqual(b"shadow-check verdict=allow\n", got.stderr)

    def test_gov_caller_agent_overrides_the_mapped_agent(self):
        os.environ["GOV_CALLER_AGENT"] = "desk-writer"
        got = self.exercise("ok")
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(_shift_body("desk-writer"), json.loads(shift[0]["body"]))

    def test_request_body_for_own_wrong_and_blank_instance_tag(self):
        # GOV_INSTANCE_TAG == source_tag is true. A different tag is false.
        # Unset or blank omits the key, so context is empty.
        cases = (
            ("own", SOURCE, True),
            ("wrong", "other-instance", False),
            ("padded", SOURCE + " ", False),
            ("unset", None, None),
            ("blank", "", None),
            ("blank-ws", "   ", None),
        )
        for name, tag, matches in cases:
            with self.subTest(name=name):
                if tag is None:
                    os.environ.pop("GOV_INSTANCE_TAG", None)
                else:
                    os.environ["GOV_INSTANCE_TAG"] = tag
                got = self.exercise("ok")
                shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
                self.assertEqual(1, len(shift))
                body = json.loads(shift[0]["body"])
                self.assertEqual(_shift_body(matches=matches), body)
                self.assertEqual(
                    ["agent", "action", "target", "payload_sha256", "context"],
                    list(body["request"].keys()),
                )
                if matches is None:
                    self.assertEqual({"actor": SOURCE}, body["request"]["context"])
                else:
                    self.assertEqual(
                        {"actor": SOURCE, "sender_tag_matches_instance": matches},
                        body["request"]["context"],
                    )

    # --- Default on, the off switch, and the sender as actor ---------------

    def use_config(self, cfg):
        """Write the local hook config. cfg is a dict, or raw text for a broken file."""
        text = cfg if isinstance(cfg, str) else json.dumps(cfg)
        Path(self.hook_config).write_text(text, encoding="utf-8")
        os.environ["GOV_HOOK_CONFIG"] = self.hook_config
        os.environ.pop("GOV_REFEREE_URL", None)
        os.environ.pop("GOV_CALLER_SA", None)

    def test_default_on_when_the_local_config_names_referee_and_caller(self):
        got = self.exercise("ok", via="config")
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(_shift_body(), json.loads(shift[0]["body"]))
        self.assertEqual(b"shadow-check verdict=allow\n", got.stderr)
        blob = got.stdout + got.stderr
        self.assertNotIn(got.referee.encode("utf-8"), blob)
        self.assertNotIn(CALLER.encode("utf-8"), blob)
        self.assertNotIn(ID_TOKEN.encode("utf-8"), blob)

    def test_default_on_with_the_release_launcher_referee_url(self):
        got = self.exercise("ok", via="clutch")
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(b"shadow-check verdict=allow\n", got.stderr)

    def test_no_config_and_no_env_says_unchecked(self):
        """Was test_no_config_and_no_env_is_a_silent_skip, which pinned the gap itself (Blackboard 520)."""
        got = self.exercise(None, via="config")
        self.assertEqual([], got.seen)
        self.assertEqual(UNCHECKED_LINE, got.stderr)

    def test_a_discovered_referee_without_a_caller_stays_silent(self):
        self.use_config({"referee_url": "https://127.0.0.1:9"})
        self.assertEqual("", append_mod._gov_referee())
        self.use_config({})
        os.environ["CLUTCH_REFEREE_URL"] = "https://127.0.0.1:9"
        self.assertEqual("", append_mod._gov_referee())
        self.use_config({"caller_sa": CALLER})
        self.assertEqual("https://127.0.0.1:9", append_mod._gov_referee())

    def test_off_switch_beats_the_config_and_an_explicit_url(self):
        skipped = self.exercise(None)
        for value in ("0", "off", "FALSE", " no "):
            for via in ("config", "env"):
                with self.subTest(value=value, via=via):
                    os.environ["GOV_HOOK"] = value
                    got = self.exercise("ok", via=via)
                    self.assertEqual([], got.seen)
                    self.assertEqual(b"", got.stderr)
                    self.assertEqual(skipped.stdout, got.stdout)
                    self.assertEqual(skipped.row, got.row)
        os.environ["GOV_HOOK"] = "1"
        got = self.exercise("ok", via="config")
        self.assertEqual(1, len([h for h in got.seen if h["path"] == "/v1/shift"]))

    def test_default_on_fails_open_when_the_referee_is_down_slow_or_500(self):
        skipped = self.exercise(None)
        for mode in ("down", "slow", "500"):
            with self.subTest(mode=mode):
                got = self.exercise(mode, via="config")
                self.assert_unchanged(skipped, got)
                self.assertLess(got.elapsed, MAX_ELAPSED)

    def test_default_on_fails_open_when_the_mint_raises(self):
        skipped = self.exercise(None)
        with mock.patch.object(append_mod, "_mint_id_token",
                               side_effect=RuntimeError("boom")):
            got = self.exercise("ok", via="config")
        self.assert_unchanged(skipped, got)
        self.assertEqual([], [h for h in got.seen if h["path"] == "/v1/shift"])

    def test_a_broken_config_file_is_off_and_silent(self):
        broken = (
            "not json",
            "[1, 2]",
            json.dumps({"referee_url": 5, "caller_sa": 7}),
            json.dumps({"referee_url": "https://127.0.0.1:9", "caller_sa": CALLER,
                        "pad": "a" * 5000}),
        )
        for text in broken:
            with self.subTest(text=text[:24]):
                self.use_config(text)
                self.assertEqual("", append_mod._gov_referee())
                self.assertFalse(append_mod._gcloud_caller_requested())

    def test_the_sender_tag_rides_as_actor_and_agent_stays_the_caller(self):
        row = {"row_id": ROW_ID, "source_tag": "codex", "payload": PAYLOAD}
        got = self.exercise("ok", via="config", row=row)
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        request = json.loads(shift[0]["body"])["request"]
        self.assertEqual("board-append", request["agent"])
        self.assertEqual({"actor": "codex"}, request["context"])

    def test_actor_is_left_out_for_a_blank_or_overlong_tag(self):
        self.assertEqual({}, append_mod._shadow_context(""))
        self.assertEqual({}, append_mod._shadow_context("   "))
        self.assertEqual({}, append_mod._shadow_context("x" * 129))
        self.assertEqual({"actor": "x" * 128}, append_mod._shadow_context("x" * 128))

    def test_config_switches_fill_in_only_what_the_environment_leaves_unset(self):
        self.use_config({
            "caller_sa": CALLER, "caller_gcloud": True,
            "instance_tag": SOURCE, "caller_agent": "desk-writer",
        })
        with mock.patch.dict(os.environ, {"GOV_CALLER_GCLOUD": ""}):
            self.assertTrue(append_mod._gcloud_caller_requested())
        with mock.patch.dict(os.environ, {"GOV_CALLER_GCLOUD": "0"}):
            self.assertFalse(append_mod._gcloud_caller_requested())
        self.assertEqual(CALLER, append_mod._gov("GOV_CALLER_SA"))
        self.assertEqual("desk-writer", append_mod._shadow_caller_agent())
        self.assertEqual({"actor": SOURCE, "sender_tag_matches_instance": True},
                         append_mod._shadow_context(SOURCE))
        os.environ["GOV_INSTANCE_TAG"] = "other"
        self.assertEqual({"actor": SOURCE, "sender_tag_matches_instance": False},
                         append_mod._shadow_context(SOURCE))

    def test_http_400_matches_a_skipped_call(self):
        skipped = self.exercise(None)
        got = self.exercise("400")
        self.assert_unchanged(skipped, got, verdict=b"refused")
        self.assertLess(got.elapsed, MAX_ELAPSED)
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(_shift_body(), json.loads(shift[0]["body"]))

    def test_http_403_matches_a_skipped_call(self):
        skipped = self.exercise(None)
        got = self.exercise("403")
        self.assert_unchanged(skipped, got, verdict=b"refused")
        self.assertLess(got.elapsed, MAX_ELAPSED)
        shift = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift))
        self.assertEqual(_shift_body(), json.loads(shift[0]["body"]))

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
        self.assert_token_not_on_disk()

    def test_token_minted_once_across_two_appends(self):
        skipped = self.exercise(None)
        got = self.exercise("ok", calls=2)
        self.assertEqual(skipped.body, got.body)
        self.assertEqual(skipped.row, got.row)
        minted = [hit for hit in got.seen if hit["path"].endswith(":generateIdToken")]
        meta = [hit for hit in got.seen if hit["path"].endswith("/token")]
        shifts = [hit for hit in got.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(minted))
        self.assertEqual(1, len(meta))
        self.assertEqual(2, len(shifts))
        self.assertEqual("Bearer " + ID_TOKEN, shifts[0]["authorization"])
        self.assertEqual(shifts[0]["authorization"], shifts[1]["authorization"])
        self.assertEqual(b"shadow-check verdict=allow\n" * 2, got.stderr)
        blob = got.stdout + got.stderr + got.body + got.row
        self.assertNotIn(ID_TOKEN.encode("utf-8"), blob)
        self.assertNotIn(ACCESS_TOKEN.encode("utf-8"), blob)
        self.assert_token_not_on_disk()
        self.assertLess(got.elapsed, MAX_ELAPSED)

    def test_slow_mint_does_not_delay_the_append_past_the_cap(self):
        skipped = self.exercise(None)
        got = self.exercise("slow-mint")
        self.assert_unchanged(skipped, got)
        self.assertGreaterEqual(got.elapsed, 1.0)
        self.assertLess(got.elapsed, MAX_ELAPSED)
        self.assertLess(got.elapsed, SLOW_SECONDS)
        self.assertFalse(any(hit["path"] == "/v1/shift" for hit in got.seen))
        self.assertTrue(any(hit["path"].endswith("/token") for hit in got.seen))

    def test_cached_token_refreshes_five_minutes_early(self):
        account, audience = "caller@example.com", "https://referee.example/check"
        append_mod._cache_id_token(account, audience, ID_TOKEN)
        key = (account, audience)
        self.assertEqual(ID_TOKEN, append_mod._cached_id_token(account, audience))
        _token, expires = append_mod._id_token_cache[key]
        self.assertAlmostEqual(
            append_mod._ID_TOKEN_LIFETIME_S, expires - time.monotonic(), delta=2.0)
        # Inside the five-minute window the entry is dropped and the next
        # append must mint again.
        append_mod._id_token_cache[key] = (
            ID_TOKEN, time.monotonic() + append_mod._ID_TOKEN_REFRESH_EARLY_S - 1)
        self.assertIsNone(append_mod._cached_id_token(account, audience))
        self.assertNotIn(key, append_mod._id_token_cache)
        # Just outside that window it is still the cached token.
        append_mod._cache_id_token(account, audience, ID_TOKEN)
        append_mod._id_token_cache[key] = (
            ID_TOKEN, time.monotonic() + append_mod._ID_TOKEN_REFRESH_EARLY_S + 5)
        self.assertEqual(ID_TOKEN, append_mod._cached_id_token(account, audience))
        # A token that already expires inside the window is not stored.
        soon = _token_expiring_in(4 * 60)
        append_mod._clear_id_token_cache()
        append_mod._cache_id_token(account, audience, soon)
        self.assertNotIn(key, append_mod._id_token_cache)
        # exp sooner than an hour bounds the cache; a missing exp is an hour.
        half_hour = _token_expiring_in(30 * 60)
        append_mod._cache_id_token(account, audience, half_hour)
        _stored, half_expires = append_mod._id_token_cache[key]
        self.assertAlmostEqual(30 * 60, half_expires - time.monotonic(), delta=2.0)
        self.assertEqual(half_hour, append_mod._cached_id_token(account, audience))
        self.assertEqual(
            append_mod._ID_TOKEN_LIFETIME_S,
            append_mod._id_token_lifetime(ID_TOKEN, time.time()))
        self.assertEqual(
            append_mod._ID_TOKEN_LIFETIME_S,
            append_mod._id_token_lifetime(_token_expiring_in(3 * 3600), time.time()))


def _shift_body(agent="board-append", matches=None):
    """The Client.shift body. The request object is exactly five keys.

    matches is True or False for sender_tag_matches_instance. None omits the
    key, which is the unset or blank GOV_INSTANCE_TAG case.
    """
    context = {"actor": SOURCE}
    if matches is not None:
        context["sender_tag_matches_instance"] = matches
    return {
        "request": {
            "agent": agent,
            "action": "append_board_row",
            "target": ROW_ID,
            "payload_sha256": hashlib.sha256(PAYLOAD.encode("utf-8")).hexdigest(),
            "context": context,
        },
        "room": "fleet",
        "epoch": "0",
    }


def _token_expiring_in(seconds):
    """A shaped stand-in token whose exp is `seconds` from now. Not a credential."""
    def enc(raw):
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    payload = enc(json.dumps({"exp": time.time() + seconds}).encode("utf-8"))
    header = enc(b'{"alg":"none"}')
    return "%s.%s.sig" % (header, payload)


if __name__ == "__main__":
    unittest.main()
