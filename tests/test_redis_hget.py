#!/usr/bin/env python3
"""hget returns one hash field whole. hgetall and get stay a 200-character preview.

A caller that json.loads each field (a call-memory note) gets nothing from the preview once
the note is longer than that quote. hget returns the stored text, still inside the key's
existing value cap. A longer field is refused and is not copied out.
"""
import importlib.util
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import redis_gov as gov  # noqa: E402
from test_redis_gov import ACL, FakeRedis, run  # noqa: E402

KEY = "conf:memory"
FIELD = "2026-10-29-1517Z.89abcdef"
SHORT_FIELD = "2026-10-28-1500Z.89abcdef"
ROOM = "conf-0123456789abcdef-89abcdef"
LONG_TEXT = "Opened on the queue.\n" + ("step stays open. " * 16) + "keep | PIPE-TAIL"
NOTE = {"at": "2026-10-29T15:17:00Z", "by": "seed", "part": 1, "room": ROOM,
        "stamp": "2026-10-29-1517Z", "text": LONG_TEXT}
SHORT = {"at": "2026-10-28T15:00:00Z", "by": "seed", "part": 1, "room": ROOM,
         "stamp": "2026-10-28-1500Z", "text": "short note"}
RAW = json.dumps(NOTE, sort_keys=True, separators=(",", ":"))
SHORT_RAW = json.dumps(SHORT, sort_keys=True, separators=(",", ":"))


def _bridge_op():
    spec = importlib.util.spec_from_file_location(
        "redis_tool_bridge_op", ROOT / "cloud" / "redis-tool-bridge" / "op.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parsed(fields):
    """json.loads each field. A cut preview is not JSON, so it is skipped."""
    notes = []
    for name in sorted(fields):
        try:
            notes.append(json.loads(fields[name]))
        except ValueError:
            continue
    return notes


def read_fields(conn, who, key):
    """Names from the preview read, then each field whole. The preview dict is returned too."""
    listed = run(conn, who, "hgetall", key)
    whole = {}
    for name in listed["value"]:
        got = run(conn, who, "hget", key, field=name)
        whole[name] = got["value"]
    return listed["value"], whole


class WholeFieldRead(unittest.TestCase):
    def setUp(self):
        self.assertGreater(len(RAW), gov.PREVIEW_CHARS)
        self.assertLessEqual(len(RAW.encode("utf-8")), gov.value_cap(ACL, KEY))
        self.assertLessEqual(len(SHORT_RAW), gov.PREVIEW_CHARS)
        self.conn = FakeRedis()
        self.conn.hset(KEY, FIELD, RAW)
        self.conn.hset(KEY, SHORT_FIELD, SHORT_RAW)
        self.conn.hset(KEY, "status", "green")

    def test_a_long_note_round_trips_whole_and_parses(self):
        preview, whole = read_fields(self.conn, "grok", KEY)
        self.assertEqual([SHORT], parsed(preview))
        self.assertEqual([SHORT, NOTE], parsed(whole))
        self.assertEqual(RAW, whole[FIELD])
        self.assertIn("keep | PIPE-TAIL", json.loads(whole[FIELD])["text"])
        self.assertIn("\n", json.loads(whole[FIELD])["text"])
        got = run(self.conn, "grok", "hget", KEY, field=FIELD)
        self.assertEqual(RAW, got["value"])
        self.assertTrue(got["found"])
        self.assertEqual(FIELD, got["field"])
        entry = self.conn.audit()[-1]
        self.assertEqual("hget", entry["op"])
        self.assertEqual(FIELD, entry["field"])
        self.assertEqual("", entry["old"])
        self.assertEqual("", entry["new"])
        self.assertNotIn("PIPE-TAIL", "".join(entry.values()))

    def test_previews_stay_cut_for_every_other_read(self):
        preview, _whole = read_fields(self.conn, "grok", KEY)
        self.assertEqual(gov.preview(RAW), preview[FIELD])
        self.assertTrue(preview[FIELD].endswith("..."))
        self.assertNotIn("PIPE-TAIL", preview[FIELD])
        self.assertEqual(SHORT_RAW, preview[SHORT_FIELD])
        self.assertEqual("green", preview["status"])
        self.assertEqual("green", run(self.conn, "grok", "hget", KEY, field="status")["value"])
        self.conn.set("fleet:note", RAW)
        self.assertEqual(gov.preview(RAW), run(self.conn, "grok", "get", "fleet:note")["value"])
        private = run(self.conn, "grok", "hget", KEY, field=FIELD)
        shown = gov.board_safe(private)
        self.assertEqual(RAW, private["value"])
        self.assertEqual(gov.preview(RAW), shown["value"])
        self.assertNotIn("|", shown["value"])
        self.assertNotIn("PIPE-TAIL", gov.summarise(shown))
        line = gov.summarise(gov.board_safe({"ok": True, "op": "hget", "key": KEY, "value": RAW}))
        self.assertNotIn("|", line)
        self.assertNotIn("\n", line)

    def test_a_value_over_the_cap_is_refused_and_the_preview_stays(self):
        cap = gov.value_cap(ACL, KEY)
        self.assertEqual(ACL["max_value_bytes"], cap)
        over = "z" * (cap + 1)
        self.conn.hset(KEY, "big", over)
        fetched = []

        def hget(key, field):
            fetched.append(field)
            return FakeRedis.hget(self.conn, key, field)

        self.conn.hget = hget
        got = run(self.conn, "grok", "hget", KEY, field="big")
        self.assertFalse(got["ok"])
        self.assertEqual("the value is over %d bytes" % cap, got["refused"])
        self.assertNotIn("value", got)
        self.assertEqual([], fetched)
        self.assertNotIn("z" * 40, repr(got))
        self.assertNotIn("z" * 40, "".join(self.conn.audit()[-1].values()))
        self.assertEqual(gov.preview(over), run(self.conn, "grok", "hgetall", KEY)["value"]["big"])
        exact = "e" * cap
        self.assertTrue(run(self.conn, "grok", "hset", "fleet:h", field="n", val=exact)["ok"])
        self.assertEqual(exact, run(self.conn, "grok", "hget", "fleet:h", field="n")["value"])
        self.assertFalse(run(self.conn, "grok", "hset", "fleet:h", field="n", val=over)["ok"])

    def test_a_tighter_prefix_cap_is_the_one_already_in_the_access_list(self):
        key = "conf:persona:sample"
        cap = gov.value_cap(ACL, key)
        self.assertEqual(512, cap)
        self.assertLess(cap, ACL["max_value_bytes"])
        self.conn.hset(key, "n", "p" * (cap + 1))
        got = run(self.conn, "grok", "hget", key, field="n")
        self.assertEqual("the value is over %d bytes" % cap, got["refused"])
        exact = "p" * cap
        self.assertTrue(run(self.conn, "grok", "hset", key, field="n", val=exact)["ok"])
        self.assertEqual(exact, run(self.conn, "grok", "hget", key, field="n")["value"])

    def test_hget_uses_the_same_allowlist_as_the_other_reads(self):
        self.assertIn("hget", gov.OPS_READ)
        self.assertFalse(run(self.conn, "milestones-sync", "hget", KEY, field=FIELD)["ok"])
        self.assertIn("may not read", run(self.conn, "milestones-sync", "hget", KEY, field=FIELD)["refused"])
        self.assertFalse(run(self.conn, "grok", "hget", KEY)["ok"])
        self.assertIn("field", run(self.conn, "grok", "hget", KEY)["refused"])
        missing = run(self.conn, "grok", "hget", KEY, field="missing")
        self.assertTrue(missing["ok"])
        self.assertFalse(missing["found"])
        self.assertEqual("", missing["value"])
        lane = run(self.conn, "claude-code-cli", "hget", "lane:build", field="event")
        self.assertFalse(lane["ok"])
        self.assertIn("role lane", lane["refused"])
        self.assertNotIn("lane:build", self.conn.data)

    def test_bytes_round_trip_and_bad_bytes_are_refused_without_being_quoted(self):
        class BytesRedis(FakeRedis):
            def hget(self, key, field):
                value = super().hget(key, field)
                return None if value is None else value.encode("utf-8")

        conn = BytesRedis()
        conn.hset(KEY, FIELD, RAW)
        self.assertEqual(RAW, run(conn, "grok", "hget", KEY, field=FIELD)["value"])

        class Bad(FakeRedis):
            def hstrlen(self, key, field):
                return 4

            def hget(self, key, field):
                return b"\xff\xfe\xfd\xfc"

        got = run(Bad(), "grok", "hget", KEY, field=FIELD)
        self.assertEqual("the value is not UTF-8", got["refused"])
        self.assertNotIn("xff", repr(got).lower())


class TheBridgeServesTheWholeField(unittest.TestCase):
    def test_a_fleet_read_of_one_field_returns_the_note_and_is_a_read(self):
        bridge = _bridge_op()
        self.assertEqual(tuple(gov.OPS_READ), bridge.READS)
        self.assertIn("hget", bridge.READS)
        conn = FakeRedis()
        conn.hset(KEY, FIELD, RAW)
        logs = []
        status, body = bridge.handle(
            "reader@example.com",
            json.dumps({"op": "hget", "key": KEY, "field": FIELD, "expect": "grok"}).encode(),
            lambda: conn, logs.append, callers={"reader@example.com": "grok"}, gov=gov, acl=ACL)
        self.assertEqual(200, status, body)
        self.assertEqual(RAW, body["value"])
        self.assertEqual([NOTE], parsed({FIELD: body["value"]}))
        self.assertTrue(all("PIPE-TAIL" not in line for line in logs))
        shown = gov.board_safe(body)
        self.assertEqual(gov.preview(RAW), shown["value"])
        self.assertEqual(RAW, body["value"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
