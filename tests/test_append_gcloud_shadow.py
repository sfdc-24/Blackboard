"""Opt-in gcloud mint for the shadow check.

GOV_CALLER_GCLOUD=1, and only that value, mints the caller identity with
gcloud when the metadata server is unavailable. After the exact Row_ID
read-back confirms the row, a child mints and performs the shift call.
The parent reads one verdict line if it arrives within the shadow bound,
and otherwise prints pending without waiting for the child to exit. The
child then records its own answer for the row. The row is already
confirmed before the child starts. A refusal is a line,
not a held post. An ok=false body, a missed
read-back, or an exception starts no child. The child reads the request
on stdin, mints, performs the existing 2s shift call, records and writes
one verdict, and exits. A temp-dir lock younger than 60s skips that spawn
and says unreachable; an older lock is replaced. The mint itself times out
at 45s. Flag off spawns no child and does not call gcloud.

An http referee is refused before a child is started and before any mint.

The fake gcloud is a Python shim on PATH: a shebang script named gcloud on
POSIX, and gcloud.py beside a gcloud.cmd wrapper on Windows, so CreateProcess
can be given an argument list with no shell. It sleeps 5s, then writes a
stand-in token to stdout only.

Run: python3 tests/test_append_gcloud_shadow.py
"""
import hashlib
import io
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import append as append_mod  # noqa: E402

# Obviously fake. Three segments so it is shaped like an identity token.
# If this string shows up in argv, stdout, stderr, or a log, the mint leaked.
TOKEN = "hdr.gcloudshadowtoken.sig"
STDERR_MARKER = "GCLOUD-STDERR-MARKER"
CALLER = "caller@example.com"
ROW_ID = "ROW-GCLOUD-1"
SOURCE = "writer"
PAYLOAD = "BCB|v=1|id=ROW-GCLOUD-1|phase=RESULT|from=writer|to=writer"
REFEREE = "https://127.0.0.1:9/shadow"
HTTP_REFEREE = "http://127.0.0.1:9/shadow"
SLEEP_S = 5.0
# The parent must be back before the shim finishes its sleep. 4s leaves a
# second of slack for a slow scheduler and is still under the 5s sleep.
MAX_PARENT_S = 4.0
# Win32 creation flags. Present on Windows via subprocess; patched in on
# other platforms so the nt branch can be asserted here too.
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _raw_record(row_id):
    """The row's verdict file as it stands, pending included, or None."""
    try:
        with open(append_mod._verdict_path(row_id), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _drop_record(row_id):
    try:
        os.unlink(append_mod._verdict_path(row_id))
    except OSError:
        pass

SHIM = r'''
import json
import os
import sys
import time

record = os.environ.get("FAKE_GCLOUD_DIR", "")
if record:
    os.makedirs(record, exist_ok=True)
    with open(os.path.join(record, "argv.json"), "w", encoding="utf-8") as handle:
        json.dump(sys.argv, handle)
    with open(os.path.join(record, "started"), "w", encoding="utf-8") as handle:
        handle.write(repr(time.time()))
try:
    sys.stderr.write("GCLOUD-STDERR-MARKER\n")
    sys.stderr.flush()
except Exception:
    pass
time.sleep(5)
if record:
    with open(os.path.join(record, "finished"), "w", encoding="utf-8") as handle:
        handle.write(repr(time.time()))
sys.stdout.write("hdr.gcloudshadowtoken.sig\n")
sys.stdout.flush()
'''


def _install_shim(directory):
    """Put a gcloud the child can exec without a shell on PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    script = SHIM.lstrip("\n")
    py = directory / "gcloud.py"
    py.write_text(script, encoding="utf-8", newline="\n")
    if os.name == "nt":
        cmd = directory / "gcloud.cmd"
        # %* keeps each argument a separate argument. Production does not
        # execute this wrapper: it sees gcloud.py beside it and runs that
        # with the interpreter. The wrapper is here so a PATH lookup of
        # gcloud.cmd resolves inside this directory.
        cmd.write_text(
            '@echo off\r\n"%s" "%%~dp0gcloud.py" %%*\r\n' % sys.executable,
            encoding="utf-8",
        )
        return
    launcher = directory / "gcloud"
    launcher.write_text("#!%s\n%s" % (sys.executable, script), encoding="utf-8", newline="\n")
    launcher.chmod(0o755)


class _GcloudAppend(unittest.TestCase):
    def setUp(self):
        self._env = {
            key: os.environ.get(key)
            for key in (
                "GOV_CALLER_GCLOUD", "GOV_CALLER_SA", "GOV_CALLER_AGENT",
                "GOV_INSTANCE_TAG", "GOV_REFEREE_URL",
                "BOARD_SPILL_URI", "FAKE_GCLOUD_DIR", "PATH",
                "GOV_HOOK", "GOV_HOOK_CONFIG", "CLUTCH_REFEREE_URL",
                "BOARD_VERDICT_URI",
            )
        }
        # The fleet copy goes to the spill dir below and nowhere real.
        os.environ.pop("BOARD_VERDICT_URI", None)
        # A real ~/.clutch/board-hook.json or launcher env must not reach the stub runs.
        os.environ.pop("GOV_HOOK", None)
        os.environ.pop("CLUTCH_REFEREE_URL", None)
        os.environ["GOV_HOOK_CONFIG"] = os.path.join(
            tempfile.gettempdir(), "blackboard-no-such-board-hook.json")
        self._meta = append_mod._METADATA_TOKEN_URL
        self._argv = sys.argv
        self._check = append_mod.signature.check
        self._fetch = append_mod.fetch
        self._read_rows = append_mod.read_rows
        self._load_env = append_mod.load_env
        self._popen = append_mod.subprocess.Popen
        self.spill = tempfile.TemporaryDirectory()
        self.work = tempfile.TemporaryDirectory()
        os.environ["BOARD_SPILL_URI"] = self.spill.name
        self.record = Path(self.work.name) / "record"
        self.record.mkdir()
        self.bin_dir = Path(self.work.name) / "bin"
        _install_shim(self.bin_dir)
        os.environ["FAKE_GCLOUD_DIR"] = str(self.record)
        os.environ["PATH"] = str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")
        os.environ["GOV_CALLER_SA"] = CALLER
        os.environ.pop("GOV_CALLER_AGENT", None)
        os.environ.pop("GOV_INSTANCE_TAG", None)
        self._lock = append_mod._shadow_lock_path()
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        # A real child is a separate process and writes the row's record in
        # the real temp dir, so these cases read it there and clear it.
        _drop_record(ROW_ID)
        fd, self.row_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        Path(self.row_path).write_text(json.dumps({
            "row_id": ROW_ID,
            "source_tag": SOURCE,
            "payload": PAYLOAD,
        }), encoding="utf-8")
        self.calls = []
        self._files = []
        append_mod.signature.check = lambda *a, **k: []
        append_mod.load_env = lambda: {
            "BUS_URL": "https://example.invalid/bus",
            "BUS_SECRET": "unused-in-this-test",
        }
        sent = {}

        def fetch(url, data=None, tries=None):
            sent["sheet"] = list(data["sheetRow"])
            return '{"ok":true}'

        def read_rows(env, match=None):
            return {"rows": [list(sent["sheet"])]}

        append_mod.fetch = fetch
        append_mod.read_rows = read_rows
        out_path = self.record / "child-stdout"
        err_path = self.record / "child-stderr"
        real_popen = self._popen

        def recording_popen(argv, *args, **kwargs):
            snap = {
                "argv": list(argv) if isinstance(argv, (list, tuple)) else argv,
                "shell": kwargs.get("shell", False),
                "stdin": kwargs.get("stdin", None),
                "stdout": kwargs.get("stdout", None),
                "stderr": kwargs.get("stderr", None),
                "start_new_session": kwargs.get("start_new_session", False),
                "creationflags": kwargs.get("creationflags", 0),
                "written": bytearray(),
            }
            kwargs = dict(kwargs)
            # Production asks for DEVNULL. Swap in files only so a token the
            # child prints is observable. The assertion is on the requested
            # values, which were copied into snap above.
            if snap["stdout"] is subprocess.DEVNULL:
                handle = open(out_path, "wb")
                self._files.append(handle)
                kwargs["stdout"] = handle
            if snap["stderr"] is subprocess.DEVNULL:
                handle = open(err_path, "wb")
                self._files.append(handle)
                kwargs["stderr"] = handle
            proc = real_popen(argv, *args, **kwargs)
            # Recorded once it started: a spawn the OS refused (a job that
            # forbids breakaway) is retried with other flags, not a child.
            self.calls.append(snap)
            snap["proc"] = proc
            if proc.stdin is not None:
                raw_write = proc.stdin.write

                def write(data, _raw=raw_write, _buf=snap["written"]):
                    blob = data.encode("utf-8") if isinstance(data, str) else data
                    _buf.extend(blob)
                    return _raw(data)

                proc.stdin.write = write
            return proc

        append_mod.subprocess.Popen = recording_popen
        self._log = io.StringIO()
        self._handler = logging.StreamHandler(self._log)
        self._handler.setLevel(logging.DEBUG)
        self._root = logging.getLogger()
        self._root_level = self._root.level
        self._root.setLevel(logging.DEBUG)
        self._root.addHandler(self._handler)

    def tearDown(self):
        append_mod.subprocess.Popen = self._popen
        append_mod.signature.check = self._check
        append_mod.fetch = self._fetch
        append_mod.read_rows = self._read_rows
        append_mod.load_env = self._load_env
        append_mod._METADATA_TOKEN_URL = self._meta
        append_mod._clear_id_token_cache()
        sys.argv = self._argv
        self._root.removeHandler(self._handler)
        self._handler.close()
        self._root.setLevel(self._root_level)
        for proc in [call.get("proc") for call in self.calls]:
            self._stop(proc)
        for handle in self._files:
            try:
                handle.close()
            except Exception:
                pass
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        try:
            os.unlink(self.row_path)
        except OSError:
            pass
        try:
            os.unlink(self._lock)
        except OSError:
            pass
        _drop_record(ROW_ID)
        self.spill.cleanup()
        self.work.cleanup()

    def _stop(self, proc):
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass

    def _run(self):
        append_mod._clear_id_token_cache()
        sys.argv = ["append.py", self.row_path]
        out, err = io.StringIO(), io.StringIO()
        started = time.monotonic()
        with redirect_stdout(out), redirect_stderr(err):
            append_mod.main()
        return (
            time.monotonic() - started,
            time.time(),
            out.getvalue().encode("utf-8"),
            err.getvalue().encode("utf-8"),
        )

    def _close_captures(self):
        for handle in self._files:
            if not handle.closed:
                handle.close()

    def assert_token_absent(self, *blobs):
        needle = TOKEN.encode("utf-8")
        for blob in blobs:
            if isinstance(blob, str):
                blob = blob.encode("utf-8")
            self.assertNotIn(needle, blob)
        for path in self.record.rglob("*"):
            if path.is_file():
                self.assertNotIn(needle, path.read_bytes(), str(path))
        for path in Path(self.spill.name).rglob("*"):
            if path.is_file():
                self.assertNotIn(needle, path.read_bytes(), str(path))
        if os.path.isfile(self._lock):
            self.assertNotIn(needle, Path(self._lock).read_bytes(), self._lock)
        self.assertNotIn(TOKEN, self._log.getvalue())

    def test_flag_off_spawns_no_child(self):
        # Connection refused, immediately. The in-process mint must not sit
        # on a metadata host, and it must not fall through to gcloud.
        append_mod._METADATA_TOKEN_URL = "http://127.0.0.1:9/token"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        for value in (None, "", "0", "false", "yes", "true"):
            with self.subTest(value=value):
                self.calls.clear()
                if value is None:
                    os.environ.pop("GOV_CALLER_GCLOUD", None)
                else:
                    os.environ["GOV_CALLER_GCLOUD"] = value
                elapsed, _returned, out, err = self._run()
                self.assertEqual([], self.calls)
                self.assertFalse((self.record / "started").exists())
                self.assertFalse(os.path.exists(self._lock))
                self.assertLess(elapsed, MAX_PARENT_S)
                self.assertIn(b"READ-BACK OK", out)
                self.assertIn(b"shadow-check verdict=unreachable\n", err)
                self.assertNotIn(b"shadow-check verdict=skipped", err)
                self.assert_token_absent(out, err)
                self.assertNotIn(CALLER.encode("utf-8"), out + err)

    def test_flag_on_returns_before_slow_gcloud_and_leaks_no_token(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        elapsed, returned_at, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertLess(elapsed, SLEEP_S)
        self.assertIn(b"READ-BACK OK", out)
        # The mint outlasts the parent's wait: the parent says pending, not
        # unreachable, and the record says the same until the child answers.
        self.assertIn(b"shadow-check verdict=pending\n", err)
        self.assertNotIn(b"verdict=unreachable", err)
        self.assertEqual("row_id=%s verdict=pending" % ROW_ID, _raw_record(ROW_ID))
        self.assertEqual(1, len(self.calls))
        call = self.calls[0]
        child_argv = call["argv"]
        self.assertEqual(
            [sys.executable, os.path.abspath(append_mod.__file__), append_mod._SHADOW_CHILD_ARG],
            child_argv,
        )
        self.assertIs(call["stdin"], subprocess.PIPE)
        self.assertIs(call["stdout"], subprocess.PIPE)
        self.assertIs(call["stderr"], subprocess.DEVNULL)
        self.assertIs(call["shell"], False)
        if os.name == "nt":
            flags = call["creationflags"]
            # Breakaway is asked for first; a runner whose job forbids it
            # gets the plain flags on the second try. Either way, no
            # DETACHED_PROCESS. The exact order is pinned with a stand-in
            # below, in test_spawn_and_gcloud_creationflags_on_nt.
            self.assertEqual(
                flags & ~subprocess.CREATE_BREAKAWAY_FROM_JOB,
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            self.assertEqual(flags & subprocess.DETACHED_PROCESS, 0)
        else:
            self.assertTrue(call["start_new_session"])
            self.assertEqual(call["creationflags"], 0)
        written = bytes(call["written"])
        self.assertIn(REFEREE.encode("utf-8"), written)
        self.assertIn(ROW_ID.encode("utf-8"), written)
        self.assertNotIn(TOKEN.encode("utf-8"), written)
        self.assertNotIn(CALLER.encode("utf-8"), written)
        held = json.loads(written.decode("utf-8"))
        self.assertEqual(
            Path(self._lock).read_text(encoding="ascii"),
            held["lock"],
        )
        self.assertNotIn(TOKEN, held["lock"])
        joined_argv = " ".join(str(part) for part in child_argv)
        self.assertNotIn(TOKEN, joined_argv)
        self.assertNotIn(REFEREE, joined_argv)
        self.assertNotIn(ROW_ID, joined_argv)
        self.assertNotIn(CALLER, joined_argv)

        deadline = time.monotonic() + 20
        proc = call["proc"]
        while time.monotonic() < deadline:
            finished = (self.record / "finished").exists()
            if finished and proc.poll() is not None:
                break
            time.sleep(0.05)
        else:
            self.fail("fake gcloud or the shadow child did not finish")
        started = float((self.record / "started").read_text(encoding="utf-8"))
        finished_at = float((self.record / "finished").read_text(encoding="utf-8"))
        self.assertGreaterEqual(finished_at - started, SLEEP_S - 0.5)
        self.assertLess(returned_at, finished_at)
        gcloud_argv = json.loads((self.record / "argv.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [
                "auth",
                "print-identity-token",
                "--impersonate-service-account=" + CALLER,
                "--audiences=" + REFEREE,
                "--include-email",
            ],
            gcloud_argv[1:],
        )
        self.assertNotIn(TOKEN, json.dumps(gcloud_argv))
        # The child, a real separate process, recorded its own final word
        # after the parent had returned. The mint worked; the referee at
        # port 9 refuses the connection, so the check could not be made.
        # That is unavailable, and never still pending.
        final = _raw_record(ROW_ID)
        self.assertEqual("row_id=%s verdict=unavailable" % ROW_ID, final)
        self.assertEqual(
            "row_id=%s verdict=unavailable" % ROW_ID, append_mod._fleet_record(ROW_ID))
        self.assertNotIn(TOKEN, final)
        self._close_captures()
        child_err = (self.record / "child-stderr").read_bytes()
        self.assertNotIn(STDERR_MARKER.encode("utf-8"), child_err)
        self.assertNotIn(STDERR_MARKER.encode("utf-8"), err)
        self.assert_token_absent(out, err, child_err, written, json.dumps(gcloud_argv))
        self.assertNotIn(TOKEN.encode("utf-8"), joined_argv.encode("utf-8"))
        self.assertNotIn(CALLER.encode("utf-8"), out + err)
        self.assertFalse(os.path.exists(self._lock))

    def test_http_referee_is_refused_before_any_mint(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = HTTP_REFEREE
        with mock.patch.object(
            append_mod, "_mint_id_token", side_effect=AssertionError("metadata mint")
        ), mock.patch.object(
            append_mod, "_mint_id_token_gcloud", side_effect=AssertionError("gcloud mint")
        ), mock.patch.object(
            append_mod, "_metadata_server_available", side_effect=AssertionError("metadata probe")
        ):
            elapsed, _returned, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertEqual([], self.calls)
        self.assertFalse((self.record / "started").exists())
        self.assertFalse((self.record / "argv.json").exists())
        self.assertEqual(b"shadow-check verdict=skipped\n", err)
        self.assertIn(b"READ-BACK OK", out)
        self.assertTrue(HTTP_REFEREE.startswith("http://"))
        self.assertFalse(HTTP_REFEREE.startswith("https://"))
        self.assert_token_absent(out, err)
        self.assertFalse(os.path.exists(self._lock))

    def test_fresh_lock_skips_the_spawn(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        fd = os.open(self._lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"live")
        os.close(fd)
        elapsed, _returned, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertEqual([], self.calls)
        self.assertFalse((self.record / "started").exists())
        self.assertEqual(b"live", Path(self._lock).read_bytes())
        # A skipped spawn is said, never silent: Gemini HOLD on Blackboard 520 at c56f5e5c.
        # And never pending: no child was started for this post, so nothing would ever answer it.
        self.assertEqual(b"shadow-check verdict=unreachable\n", err)
        self.assertEqual("row_id=%s verdict=unreachable" % ROW_ID, _raw_record(ROW_ID))
        self.assertIn(b"READ-BACK OK", out)
        self.assert_token_absent(out, err)

    def test_a_lock_younger_than_a_slow_mint_is_still_live(self):
        # Measured: a mint takes up to 30s here. A lock that went stale at 30s
        # let a second mint start beside one still in flight.
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        fd = os.open(self._lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"live")
        os.close(fd)
        young = time.time() - 40
        os.utime(self._lock, (young, young))
        _elapsed, _returned, _out, err = self._run()
        self.assertEqual([], self.calls)
        self.assertEqual(b"live", Path(self._lock).read_bytes())
        self.assertEqual(b"shadow-check verdict=unreachable\n", err)

    def test_stale_lock_is_taken_over(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        fd = os.open(self._lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"stale")
        os.close(fd)
        stale_at = time.time() - (append_mod._GCLOUD_SHADOW_LOCK_S + 1)
        os.utime(self._lock, (stale_at, stale_at))
        elapsed, _returned, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertEqual(1, len(self.calls))
        self.assertTrue(os.path.isfile(self._lock))
        self.assertNotEqual(b"stale", Path(self._lock).read_bytes())
        self.assertGreater(os.path.getmtime(self._lock), stale_at + 30)
        self.assertNotIn(TOKEN.encode("utf-8"), Path(self._lock).read_bytes())
        self.assertIn(b"READ-BACK OK", out)
        self.assertIn(b"shadow-check verdict=pending\n", err)
        self.assert_token_absent(out, err)
        self._stop(self.calls[0]["proc"])

    def test_the_lock_outlasts_a_whole_child(self):
        # Metadata probe, mint, and shift call, each at its own cap. A lock that
        # goes stale before those are spent lets a second child start.
        self.assertGreater(
            append_mod._GCLOUD_SHADOW_LOCK_S,
            append_mod._GCLOUD_MINT_TIMEOUT_S + 2 * append_mod._SHADOW_TIMEOUT_S + 5)

    def test_mint_timeout_is_45_seconds(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            seen["kwargs"] = kwargs

            class Done:
                returncode = 0
                stdout = (TOKEN + "\n").encode("ascii")

            return Done()

        with mock.patch.object(append_mod.subprocess, "run", fake_run):
            token = append_mod._mint_id_token_gcloud(REFEREE)
        self.assertEqual(TOKEN, token)
        # Measured on a Windows laptop: 8 to 30 seconds a mint. 15 cut many off.
        self.assertEqual(45, append_mod._GCLOUD_MINT_TIMEOUT_S)
        self.assertEqual(45, seen["kwargs"]["timeout"])
        self.assertIs(seen["kwargs"]["shell"], False)
        self.assertIs(seen["kwargs"]["stderr"], subprocess.DEVNULL)
        self.assertIs(seen["kwargs"]["stdin"], subprocess.DEVNULL)
        if os.name == "nt":                                  # no console window for gcloud on Windows
            self.assertEqual(subprocess.CREATE_NO_WINDOW, seen["kwargs"].get("creationflags"))
        else:
            self.assertNotIn("creationflags", seen["kwargs"])
        self.assertNotIn(TOKEN, json.dumps(seen["argv"]))

    def test_spawn_and_gcloud_creationflags_on_nt(self):
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        captured = {}

        class _Stdin:
            def write(self, data):
                captured["written"] = data
                return len(data)

            def flush(self):
                return None

            def close(self):
                return None

        class _Proc:
            stdin = _Stdin()

        def fake_popen(argv, **kwargs):
            captured["argv"] = list(argv)
            captured["kwargs"] = kwargs
            return _Proc()

        def fake_run(argv, **kwargs):
            captured["run_argv"] = list(argv)
            captured["run_kwargs"] = kwargs

            class Done:
                returncode = 0
                stdout = (TOKEN + "\n").encode("ascii")

            return Done()

        with mock.patch.object(append_mod.os, "name", "nt"), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW, create=True,
                ), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_NEW_PROCESS_GROUP",
                    CREATE_NEW_PROCESS_GROUP, create=True,
                ), \
                mock.patch.object(
                    append_mod.subprocess, "DETACHED_PROCESS", DETACHED_PROCESS, create=True,
                ), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_BREAKAWAY_FROM_JOB",
                    CREATE_BREAKAWAY_FROM_JOB, create=True,
                ), \
                mock.patch.object(append_mod.subprocess, "Popen", fake_popen), \
                mock.patch.object(append_mod.subprocess, "run", fake_run):
            append_mod._spawn_shadow_child({
                "referee": REFEREE,
                "source_tag": SOURCE,
                "row_id": ROW_ID,
            })
            token = append_mod._mint_id_token_gcloud(REFEREE)
        flags = captured["kwargs"]["creationflags"]
        # Out of the parent's job, so a job that kills its processes when it
        # closes does not take the child (and its unrecorded answer) with it.
        self.assertEqual(
            flags, CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB)
        self.assertEqual(flags & DETACHED_PROCESS, 0)
        self.assertNotIn("start_new_session", captured["kwargs"])
        self.assertIs(captured["kwargs"]["shell"], False)
        self.assertIs(captured["kwargs"]["stdout"], subprocess.PIPE)
        self.assertIs(captured["kwargs"]["stderr"], subprocess.DEVNULL)
        self.assertEqual(TOKEN, token)
        self.assertEqual(45, captured["run_kwargs"]["timeout"])
        self.assertEqual(CREATE_NO_WINDOW, captured["run_kwargs"]["creationflags"])
        self.assertEqual(
            captured["run_kwargs"]["creationflags"] & DETACHED_PROCESS, 0,
        )
        self.assertIs(captured["run_kwargs"]["shell"], False)
        self.assertIs(captured["run_kwargs"]["stderr"], subprocess.DEVNULL)
        self.assertNotIn(TOKEN, json.dumps(captured["run_argv"]))
        self.assertTrue(os.path.isfile(self._lock))
        self.assertNotIn(TOKEN.encode("utf-8"), Path(self._lock).read_bytes())

    def test_a_job_that_forbids_breakaway_still_gets_its_child(self):
        # Windows refuses CREATE_BREAKAWAY_FROM_JOB inside a job that does not
        # allow it. The check must not be lost to that: the plain flags follow.
        tried = []

        class _Stdin:
            def write(self, data):
                return len(data)

            def flush(self):
                return None

            def close(self):
                return None

        class _Proc:
            stdin = _Stdin()

        def fake_popen(argv, **kwargs):
            tried.append(kwargs["creationflags"])
            if kwargs["creationflags"] & CREATE_BREAKAWAY_FROM_JOB:
                raise PermissionError(13, "Access is denied")
            return _Proc()

        err = io.StringIO()
        with mock.patch.object(append_mod.os, "name", "nt"), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW, create=True,
                ), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_NEW_PROCESS_GROUP",
                    CREATE_NEW_PROCESS_GROUP, create=True,
                ), \
                mock.patch.object(
                    append_mod.subprocess, "CREATE_BREAKAWAY_FROM_JOB",
                    CREATE_BREAKAWAY_FROM_JOB, create=True,
                ), \
                mock.patch.object(append_mod.subprocess, "Popen", fake_popen), \
                redirect_stderr(err):
            append_mod._spawn_shadow_child({
                "referee": REFEREE,
                "source_tag": SOURCE,
                "row_id": ROW_ID,
                "payload_sha256": "ab" * 32,
            })
        base = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        self.assertEqual([base | CREATE_BREAKAWAY_FROM_JOB, base], tried)
        # The child started, so the lock is still its own and not released.
        self.assertTrue(os.path.isfile(self._lock))

    def test_windows_prefix_prefers_gcloud_cmd_over_sdk_python(self):
        root = Path(self.work.name) / "sdk" / "bin"
        root.mkdir(parents=True)
        cmd = root / "gcloud.cmd"
        cmd.write_text("@echo off\r\n", encoding="utf-8")
        lib = root.parent / "lib" / "gcloud.py"
        lib.parent.mkdir()
        lib.write_text("raise SystemExit('sdk python')\n", encoding="utf-8")
        exe = root / "gcloud.exe"
        exe.write_text("", encoding="utf-8")

        def which(name):
            if name == "gcloud.cmd":
                return str(cmd)
            if name == "gcloud.exe":
                return str(exe)
            if name == "gcloud.py":
                return str(lib)
            return None

        with mock.patch.object(append_mod.os, "name", "nt"), \
                mock.patch.object(append_mod.shutil, "which", side_effect=which):
            prefix = append_mod._gcloud_prefix()
        self.assertEqual([str(cmd)], prefix)
        self.assertNotIn(str(lib), prefix)
        self.assertNotIn(sys.executable, prefix)

    def test_windows_prefix_keeps_the_shim_beside_the_cmd(self):
        root = Path(self.work.name) / "shimbin"
        root.mkdir()
        cmd = root / "gcloud.cmd"
        py = root / "gcloud.py"
        cmd.write_text("@echo off\r\n", encoding="utf-8")
        py.write_text("print('shim')\n", encoding="utf-8")
        lib = root.parent / "lib" / "gcloud.py"
        lib.parent.mkdir(exist_ok=True)
        lib.write_text("raise SystemExit('sdk python')\n", encoding="utf-8")

        def which(name):
            if name == "gcloud.cmd":
                return str(cmd)
            return None

        with mock.patch.object(append_mod.os, "name", "nt"), \
                mock.patch.object(append_mod.shutil, "which", side_effect=which):
            prefix = append_mod._gcloud_prefix()
        self.assertEqual([sys.executable, str(py)], prefix)

    def test_ok_false_body_spawns_no_child(self):
        # The bus answers HTTP 200 with ok:false. The row read-back can still
        # find an exact match; that must not start a child.
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        sent = {}

        def fetch(url, data=None, tries=None):
            sent["sheet"] = list(data["sheetRow"])
            return '{"ok":false,"error":"rejected"}'

        def read_rows(env, match=None):
            self.assertEqual([], self.calls)
            return {"rows": [list(sent["sheet"])]}

        append_mod.fetch = fetch
        append_mod.read_rows = read_rows
        elapsed, _returned, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertEqual([], self.calls)
        self.assertFalse((self.record / "started").exists())
        self.assertFalse(os.path.exists(self._lock))
        self.assertIn(b"APPEND response: {\"ok\":false", out)
        self.assertIn(b"READ-BACK OK", out)
        self.assert_token_absent(out, err)

    def test_readback_miss_spawns_no_child(self):
        # ok:true is not proof. Three reads that never see the Row_ID must
        # leave the child unstarted.
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE

        def fetch(url, data=None, tries=None):
            return '{"ok":true}'

        def read_rows(env, match=None):
            self.assertEqual([], self.calls)
            return {"rows": []}

        append_mod.fetch = fetch
        append_mod.read_rows = read_rows
        append_mod._clear_id_token_cache()
        sys.argv = ["append.py", self.row_path]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                append_mod.main()
        output = out.getvalue().encode("utf-8")
        self.assertEqual(1, caught.exception.code)
        self.assertEqual([], self.calls)
        self.assertFalse((self.record / "started").exists())
        self.assertFalse(os.path.exists(self._lock))
        self.assertIn(b"READ-BACK FAILED", output)
        self.assertNotIn(b"READ-BACK OK", output)
        self.assert_token_absent(output, err.getvalue().encode("utf-8"))

    def test_confirmed_row_spawns_one_child(self):
        # A miss, then one exact Row_ID match. The child starts once, after
        # that match, and not on the miss that came first.
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        sent = {}
        reads = {"n": 0}

        def fetch(url, data=None, tries=None):
            sent["sheet"] = list(data["sheetRow"])
            return '{"ok":true}'

        def read_rows(env, match=None):
            self.assertEqual([], self.calls)
            reads["n"] += 1
            if reads["n"] == 1:
                return {"rows": []}
            return {"rows": [list(sent["sheet"])]}

        append_mod.fetch = fetch
        append_mod.read_rows = read_rows
        elapsed, _returned, out, err = self._run()
        self.assertLess(elapsed, MAX_PARENT_S)
        self.assertIn(b"shadow-check verdict=pending\n", err)
        self.assertEqual(2, reads["n"])
        self.assertEqual(1, len(self.calls))
        self.assertEqual(
            [sys.executable, os.path.abspath(append_mod.__file__), append_mod._SHADOW_CHILD_ARG],
            self.calls[0]["argv"],
        )
        self.assertIs(self.calls[0]["shell"], False)
        self.assertIn(b"read-back attempt 1: row_id not found yet", out)
        self.assertIn(b"READ-BACK OK", out)
        self.assert_token_absent(out, err)
        self._stop(self.calls[0]["proc"])

    def _set_instance_tag(self, tag):
        if tag is None:
            os.environ.pop("GOV_INSTANCE_TAG", None)
        else:
            os.environ["GOV_INSTANCE_TAG"] = tag

    def _replay_child(self, raw):
        """Run the child on the parent's stdin bytes and return the posted body."""
        seen = {}

        def fake_open(req, timeout):
            seen["body"] = req.data
            seen["url"] = req.full_url
            return 200, b'{"verdict":"allow"}'

        class _Stdin:
            def __init__(self, data):
                self.buffer = io.BytesIO(data)

        with mock.patch.object(
            append_mod, "_mint_shadow_token", return_value=TOKEN
        ), mock.patch.object(
            append_mod, "_open", side_effect=fake_open
        ), mock.patch.object(
            append_mod.sys, "stdin", _Stdin(raw)
        ), redirect_stdout(io.StringIO()):
            append_mod._shadow_child_main()
        self.assertTrue(str(seen["url"]).endswith("/v1/shift"))
        return json.loads(seen["body"].decode("utf-8"))

    def test_child_posts_the_request_for_each_instance_tag(self):
        # The parent hashes the row payload and the child posts that digest.
        # Own tag is true, a different tag is false, unset or blank omits the key.
        os.environ["GOV_CALLER_GCLOUD"] = "1"
        os.environ["GOV_REFEREE_URL"] = REFEREE
        digest = hashlib.sha256(PAYLOAD.encode("utf-8")).hexdigest()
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
                self._set_instance_tag(tag)
                self.calls.clear()
                try:
                    os.unlink(self._lock)
                except OSError:
                    pass
                elapsed, _returned, out, err = self._run()
                self.assertLess(elapsed, MAX_PARENT_S)
                self.assertEqual(1, len(self.calls))
                self.assertIn(b"READ-BACK OK", out)
                written = bytes(self.calls[0]["written"])
                self._stop(self.calls[0].get("proc"))
                held = json.loads(written.decode("utf-8"))
                self.assertEqual(digest, held["payload_sha256"])
                self.assertNotIn(PAYLOAD, written.decode("utf-8"))
                posted = self._replay_child(written)
                try:
                    os.unlink(self._lock)
                except OSError:
                    pass
                self.assertEqual(_child_body(digest, matches), posted)
                self.assertEqual(
                    ["agent", "action", "target", "payload_sha256", "context"],
                    list(posted["request"].keys()),
                )
                if matches is None:
                    self.assertEqual({"actor": SOURCE}, posted["request"]["context"])
                else:
                    self.assertEqual(
                        {"actor": SOURCE, "sender_tag_matches_instance": matches},
                        posted["request"]["context"],
                    )
                self.assert_token_absent(out, err, written)

    def test_child_refuses_a_payload_sha256_that_is_not_64_lowercase_hex(self):
        bad = (
            None,
            "",
            "abc",
            "A" * 64,
            "g" * 64,
            "0" * 63,
            "0" * 65,
            "0" * 63 + "\n",
            True,
            0,
        )

        class _Stdin:
            def __init__(self, data):
                self.buffer = io.BytesIO(data)

        for value in bad:
            with self.subTest(value=value):
                self.calls.clear()
                body = {
                    "referee": REFEREE,
                    "source_tag": SOURCE,
                    "row_id": ROW_ID,
                }
                if value is not None:
                    body["payload_sha256"] = value
                err = io.StringIO()
                # The child swallows exceptions. A recorder is what shows a mint,
                # a gcloud spawn, or a post that the refusal failed to stop.
                hit = []

                def note(name):
                    def _(*_a, **_k):
                        hit.append(name)
                        raise AssertionError(name)
                    return _

                with mock.patch.object(
                    append_mod, "_mint_shadow_token", side_effect=note("mint")
                ), mock.patch.object(
                    append_mod, "_mint_id_token_gcloud", side_effect=note("gcloud")
                ), mock.patch.object(
                    append_mod, "_shadow_post", side_effect=note("post")
                ), mock.patch.object(
                    append_mod, "_open", side_effect=note("open")
                ), mock.patch.object(
                    append_mod.subprocess, "run", side_effect=note("run")
                ), mock.patch.object(
                    append_mod.subprocess, "Popen", side_effect=note("spawn")
                ), mock.patch.object(
                    append_mod.sys, "stdin", _Stdin(json.dumps(body).encode("utf-8"))
                ), redirect_stdout(io.StringIO()), redirect_stderr(err):
                    append_mod._shadow_child_main()
                self.assertEqual(
                    "shadow-check refused payload_sha256\n", err.getvalue())
                self.assertEqual([], hit)
                self.assertEqual([], self.calls)


def _child_body(digest, matches):
    """The body the child posts. The request object is exactly five keys."""
    context = {"actor": SOURCE}
    if matches is not None:
        context["sender_tag_matches_instance"] = matches
    return {
        "request": {
            "agent": "board-append",
            "action": "append_board_row",
            "target": ROW_ID,
            "payload_sha256": digest,
            "context": context,
        },
        "room": "fleet",
        "epoch": "0",
    }


if __name__ == "__main__":
    unittest.main()
