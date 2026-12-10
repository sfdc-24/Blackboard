#!/usr/bin/env python3
"""scripts/handoff_watch.py: every handoff is watched from both ends, every post is read back.

The gate: the Dec 9 2026 afternoon replayed from the real board (tests/fixtures/handoff_watch_dec9.json,
routing fields only, no text). Three finished items sat unread for 40 to 110 minutes that afternoon
while the Codex watchdog reported nothing overdue, because it only watches asks sent TO Codex. This
watch must flag all three; the test that applies the old watchdog's rule shows why it could not.

Offline: the board is never read. Run: python tests/test_handoff_watch.py
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import handoff_watch as hw  # noqa: E402
import sent_log  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "handoff_watch_dec9.json"
SENT_FIXTURE = REPO / "tests" / "fixtures" / "handoff_watch_dec9_sent.tsv"

# The three finished items that sat unread on Dec 9, and the receiver row that finally picked each up.
C6_DONE = "GROK-DONE-C6-HOUSE-20261209T175902Z"
F1C_REBUILD = "CODEX-RESULT-F1C-DECK-PATH-562AF35F-20261209T1846Z"
HOLD_996 = "CODEX-RESULT-REVIEW-996-2752F9C5-20261209T1910Z"
THE_THREE = {C6_DONE, F1C_REBUILD, HOLD_996}
PICKED_UP = {
    C6_DONE: ("REVIEW-ASK-1000-2FADA264-20261209T1948Z", 110),
    F1C_REBUILD: ("REVIEW-ASK-999-562AF35F-20261209T1946Z", 60),
    HOLD_996: ("REVIEW-ASK-996-757215f2-20261209T1945Z", 40),
}
# The same rule finds nine more results that afternoon with no reply row from their receiver at
# 19:45Z: six Gemini PASS verdicts, two Codex deliverables and one more Gemini PASS. Nobody noticed
# them; they are real by the rule, so the replay asserts them too rather than pretending to three.
ALSO_UNANSWERED_1945 = {
    "GEMINI-RESULT-CONF-993-DDE42276-20261209T1651Z",
    "GEMINI-RESULT-CONF-994-407FC169-20261209T1656Z",
    "GEMINI-RESULT-CONF-995-F2C3B238-20261209T1700Z",
    "GEMINI-RESULT-CONF-993-CE2DDBB3-20261209T1736Z",
    "GEMINI-RESULT-CONF-990-82BB7A36-20261209T1743Z",
    "GEMINI-RESULT-CONF-990-9F6656C3-20261209T1748Z",
    "CODEX-RESULT-FULL-LOAD-READY-LISTS-20261209T1907Z",
    "CODEX-RESULT-ACCEPTANCE-OFFLINE-REPLAY-20261209T1915Z",
    "GEMINI-RESULT-CONF-997-14737D4F-20261209T1928Z",
}
LATE_BY_1945 = {
    "GROK-DONE-C5-WORDING-20261209T164845Z",
    "CODEX-DONE-F8B-PROACTIVE-CHART-CE2DDBB3-20261209",
    "CODEX-RESULT-F1C-SHARE-BEFORE-BUILD-20261209T1830Z",
    "CODEX-RESULT-F1C-SHARE-BEFORE-BUILD-20261209T1805Z",
}
# The 996 re-ask as the poster wrote it (lower-case hex from git) and as it was retyped for the check.
ASK_996_AS_POSTED = "REVIEW-ASK-996-757215f2-20261209T1945Z"
ASK_996_AS_RETYPED = "REVIEW-ASK-996-757215F2-20261209T1945Z"

AT_1945 = datetime(2026, 12, 9, 19, 45, tzinfo=timezone.utc)
AT_2130 = datetime(2026, 12, 9, 21, 30, tzinfo=timezone.utc)
T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def at(minute):
    return T0 + timedelta(minutes=minute)


def row(rid, minute, frm, to, phase="RESULT", klass="", answers="", verdict=""):
    return {"id": rid, "ts": at(minute), "from": frm, "to": to, "phase": phase, "class": klass,
            "answers": answers, "verdict": verdict, "row_id": ""}


def states(items, state):
    return {(i["receiver"], i["id"]) for i in items if i["state"] == state}


def run_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = hw.main(argv)
    return rc, out.getvalue()


def codex_watch_asks(rows, now, hours=3.0):
    """The ask selection of the Dec 8 Codex watchdog, copied rule for rule: only asks FROM a Claude
    instance TO Codex are ever examined, so nothing addressed to anyone else can be overdue."""
    codex_names = ("chatgpt-codex-desktop", "codex")
    askers = ("claude-code-cli", "claude-mobile")
    since = now - timedelta(hours=hours)
    out = []
    for r in rows:
        if not (since < r["ts"] <= now):
            continue
        to, rid = r["to"], r["id"]
        if (r["from"] in askers and r["phase"] in ("OPEN", "ASK") and any(c in to.split(",") for c in codex_names)
                and (r["class"] == "ORDER" or rid.startswith(("REVIEW-ASK", "ORDER", "CHASE")))):
            out.append(rid)
    return out


class Dec9Replay(unittest.TestCase):
    """The machine gate: the real afternoon, replayed."""

    @classmethod
    def setUpClass(cls):
        cls.rows = hw.load_rows_file(str(FIXTURE))

    def test_the_fixture_carries_routing_fields_only(self):
        import json
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertGreater(len(raw), 200)
        allowed = {"id", "ts", "from", "to", "phase", "class", "answers", "verdict"}
        for item in raw:
            self.assertLessEqual(set(item), allowed, item.get("id"))

    def test_at_1945z_the_three_unread_results_are_flagged_to_their_receiver(self):
        items = hw.check_handoffs(self.rows, AT_1945)
        flagged = states(items, "UNANSWERED")
        for rid in THE_THREE:
            self.assertIn(("claude-code-cli", rid), flagged)
        ages = {i["id"]: round(i["age_min"]) for i in items if i["state"] == "UNANSWERED"}
        self.assertEqual(ages[C6_DONE], 106)
        self.assertEqual(ages[F1C_REBUILD], 58)
        self.assertEqual(ages[HOLD_996], 40)

    def test_at_1945z_the_flagged_set_is_exact(self):
        items = hw.check_handoffs(self.rows, AT_1945)
        self.assertEqual({rid for _, rid in states(items, "UNANSWERED")}, THE_THREE | ALSO_UNANSWERED_1945)
        self.assertEqual({rid for _, rid in states(items, "LATE")}, LATE_BY_1945)
        self.assertEqual({who for who, _ in states(items, "UNANSWERED")}, {"claude-code-cli"})

    def test_the_old_watchdog_rule_never_looks_at_them(self):
        asks = codex_watch_asks(self.rows, AT_1945)
        self.assertIn("REVIEW-ASK-996-2752F9C5-20261209T1923Z", asks)  # it does see asks TO Codex
        flagged_now = {rid for _, rid in states(hw.check_handoffs(self.rows, AT_1945), "UNANSWERED")}
        self.assertEqual(set(asks) & flagged_now, set())
        self.assertEqual(set(asks) & THE_THREE, set())

    def test_by_2130z_each_of_the_three_was_picked_up_late_by_its_receiver(self):
        items = {i["id"]: i for i in hw.check_handoffs(self.rows, AT_2130, hours=5)}
        for rid, (reply, lag) in PICKED_UP.items():
            self.assertEqual(items[rid]["state"], "LATE", rid)
            self.assertEqual(items[rid]["reply_id"], reply)
            self.assertEqual(round(items[rid]["lag_min"]), lag)

    def test_every_agent_is_a_receiver_not_only_codex(self):
        items = hw.check_handoffs(self.rows, AT_2130, hours=5, receiver="codex")
        self.assertEqual({rid for _, rid in states(items, "UNANSWERED")},
                         {"GEMINI-RESULT-CONF-1001-F343C816-20261209T2017Z",
                          "GEMINI-RESULT-CONF-1004-8C4BAA52-20261209T2113Z"})
        self.assertEqual({who for who, _ in states(items, "UNANSWERED")}, {"chatgpt-codex-desktop"})

    def test_the_cli_replay_exits_1_and_names_receiver_id_and_age(self):
        rc, out = run_main(["--rows-file", str(FIXTURE), "--at", "2026-12-09T19:45:00Z"])
        self.assertEqual(rc, 1)
        self.assertIn("UNANSWERED claude-code-cli %s 106 min" % C6_DONE, out)
        self.assertIn("UNANSWERED claude-code-cli %s 58 min" % F1C_REBUILD, out)
        self.assertIn("UNANSWERED claude-code-cli %s 40 min" % HOLD_996, out)

    def test_the_996_reask_as_posted_is_on_the_board(self):
        """It was judged missing at 19:57Z and posted again. The board holds it at 19:45:08Z: the check
        searched for an upper-case copy of a lower-case id. The poster's own id reads back."""
        sent = sent_log.read_sent(str(SENT_FIXTURE))
        self.assertEqual([rid for _, rid in sent][0], ASK_996_AS_POSTED)
        self.assertEqual(hw.check_sent(sent, self.rows, datetime(2026, 12, 9, 20, 5, tzinfo=timezone.utc)), [])
        rc, out = run_main(["--rows-file", str(FIXTURE), "--at", "2026-12-09T20:05:00Z",
                            "--sent-log", str(SENT_FIXTURE)])
        self.assertIn("2 posts logged, 0 missing", out)

    def test_a_retyped_id_is_missing_and_the_line_names_the_row_really_written(self):
        sent = [(datetime(2026, 12, 9, 19, 45, 21, tzinfo=timezone.utc), ASK_996_AS_RETYPED)]
        missing = hw.check_sent(sent, self.rows, datetime(2026, 12, 9, 19, 57, tzinfo=timezone.utc))
        self.assertEqual([m["id"] for m in missing], [ASK_996_AS_RETYPED])
        self.assertEqual(missing[0]["case_twin"], ASK_996_AS_POSTED)


class BothEnds(unittest.TestCase):

    def check(self, rows, now_minute=60, **kw):
        return hw.check_handoffs(rows, at(now_minute), **kw)

    def test_answered_in_time_is_not_flagged(self):
        rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CLAUDE-RECEIVED-X", 14, "claude-code-cli", "chatgpt-codex-desktop", "RESULT", "ACK",
                    answers="CODEX-RESULT-X-20261209T1200Z")]
        items = self.check(rows)
        self.assertEqual([i["state"] for i in items], ["ANSWERED"])
        rc, out = self.main_on(rows)
        self.assertEqual(rc, 0)

    def test_a_late_reply_is_late_not_answered(self):
        rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("REVIEW-ASK-X", 16, "claude-code-cli", "gemini", "ASK", "REVIEW",
                    answers="CODEX-RESULT-X-20261209T1200Z")]
        items = self.check(rows)
        self.assertEqual([(i["state"], round(i["lag_min"])) for i in items], [("LATE", 16)])

    def test_no_reply_after_15_minutes_is_unanswered(self):
        rows = [row("GROK-DONE-C9-20261209T120000Z", 0, "grok", "claude-code-cli", "DONE")]
        self.assertEqual([i["state"] for i in self.check(rows, 16)], ["UNANSWERED"])
        rc, out = self.main_on(rows, 16)
        self.assertEqual(rc, 1)
        self.assertIn("UNANSWERED claude-code-cli GROK-DONE-C9-20261209T120000Z 16 min", out)

    def test_inside_its_15_minutes_a_handoff_is_still_waiting(self):
        rows = [row("GROK-DONE-C9-20261209T120000Z", 0, "grok", "claude-code-cli", "DONE")]
        self.assertEqual([i["state"] for i in self.check(rows, 14)], ["WAITING"])
        self.assertEqual(self.main_on(rows, 14)[0], 0)

    def test_a_reply_from_a_non_receiver_does_not_count(self):
        rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("GEMINI-ACK-X", 5, "gemini", "chatgpt-codex-desktop", "ACK",
                    answers="CODEX-RESULT-X-20261209T1200Z")]
        self.assertEqual(states(self.check(rows), "UNANSWERED"),
                         {("claude-code-cli", "CODEX-RESULT-X-20261209T1200Z")})

    def test_a_reply_that_names_another_row_does_not_count(self):
        rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CLAUDE-RECEIVED-Y", 5, "claude-code-cli", "chatgpt-codex-desktop", "RESULT", "ACK",
                    answers="CODEX-RESULT-Y-20261209T1200Z")]
        self.assertEqual(len(states(self.check(rows), "UNANSWERED")), 1)

    def test_each_receiver_owes_its_own_reply(self):
        rows = [row("GEMINI-RESULT-CONF-1-20261209T1200Z", 0, "gemini", "chatgpt-codex-desktop;claude-code-cli",
                    klass="CONFIRMATION", verdict="PASS"),
                row("CODEX-ACK-1", 3, "chatgpt-codex-desktop", "gemini", "ACK",
                    answers="GEMINI-RESULT-CONF-1-20261209T1200Z")]
        items = self.check(rows)
        self.assertEqual(states(items, "ANSWERED"), {("chatgpt-codex-desktop", "GEMINI-RESULT-CONF-1-20261209T1200Z")})
        self.assertEqual(states(items, "UNANSWERED"), {("claude-code-cli", "GEMINI-RESULT-CONF-1-20261209T1200Z")})

    def test_the_trailing_stamp_is_ignored_when_matching(self):
        for answer in ("CODEX-RESULT-X-20261209T1200Z",            # full id
                       "CODEX-RESULT-X",                           # without its stamp
                       "CODEX-RESULT-X-20261209T1205Z-20261209T1206Z",  # re-stamped
                       "OTHER-1, CODEX-RESULT-X ;OTHER-2"):        # one of several
            rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                    row("CLAUDE-RECEIVED-X", 5, "claude-code-cli", "chatgpt-codex-desktop", "ACK", answers=answer)]
            self.assertEqual([i["state"] for i in self.check(rows)], ["ANSWERED"], answer)
        rows = [row("CODEX-RESULT-X-20261209T1200Z", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CLAUDE-RECEIVED-X", 5, "claude-code-cli", "chatgpt-codex-desktop", "ACK",
                    answers="CODEX-RESULT-X-2")]
        self.assertEqual([i["state"] for i in self.check(rows)], ["UNANSWERED"])

    def test_aliases_fold_on_both_ends(self):
        rows = [row("CLAUDE-RESULT-Z-20261209T1200Z", 0, "claude-code-cli", "codex,gemini-vscode"),
                row("CODEX-ACK-Z", 2, "chatgpt-codex-desktop", "claude-code-cli", "ACK",
                    answers="CLAUDE-RESULT-Z-20261209T1200Z"),
                row("GEMINI-ACK-Z", 3, "gemini", "claude-code-cli", "ACK", answers="CLAUDE-RESULT-Z")]
        self.assertEqual(states(self.check(rows), "ANSWERED"),
                         {("chatgpt-codex-desktop", "CLAUDE-RESULT-Z-20261209T1200Z"),
                          ("gemini", "CLAUDE-RESULT-Z-20261209T1200Z")})

    def test_rows_to_the_owner_or_to_all_are_out_of_scope(self):
        rows = [row("CODEX-RESULT-A", 0, "chatgpt-codex-desktop", "all"),
                row("CODEX-RESULT-B", 0, "chatgpt-codex-desktop", "ALL"),
                row("CODEX-RESULT-C", 0, "chatgpt-codex-desktop", "claude-mobile"),
                row("CODEX-RESULT-D", 0, "chatgpt-codex-desktop", "owner"),
                row("CODEX-RESULT-E", 0, "chatgpt-codex-desktop", "claude-code-cli,claude-mobile,ALL")]
        items = self.check(rows)
        self.assertEqual(states(items, "UNANSWERED"), {("claude-code-cli", "CODEX-RESULT-E")})

    def test_a_note_to_self_is_out_of_scope(self):
        rows = [row("CLAUDE-CLI-PL-1", 0, "claude-code-cli", "claude-code-cli", "RESULT", "NOTE"),
                row("RELEASE-GUARD-1", 0, "claude-code-cli", "claude-code-cli,codex", "RESULT", "STATUS"),
                row("CLAUDE-DONE-SELF", 0, "claude-code-cli", "claude-code-cli", "DONE")]
        self.assertEqual(self.check(rows), [])

    def test_what_counts_as_finished_work(self):
        yes = [{"phase": "RESULT"}, {"phase": "DONE"}, {"phase": "RESULT", "class": "BUILD"},
               {"phase": "RESULT", "class": "STATUS", "verdict": "HOLD"}, {"class": "REVIEW_RESULT"},
               {"phase": "ASK", "class": "PASS"}, {"phase": "result", "class": "review"}]
        no = [{"phase": "RESULT", "class": c} for c in ("NOTE", "STATUS", "ACK", "WORKING", "TASK")]
        no += [{"phase": p} for p in ("ACK", "ASK", "OPEN", "ESTIMATE", "ESTIMATE_DONE", "REVIEW", "")]
        for f in yes:
            self.assertTrue(hw.delivers(f), f)
        for f in no:
            self.assertFalse(hw.delivers(f), f)

    def test_the_receiver_filter(self):
        rows = [row("CODEX-RESULT-X", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CLAUDE-RESULT-Y", 0, "claude-code-cli", "grok")]
        self.assertEqual(states(self.check(rows, receiver="grok"), "UNANSWERED"), {("grok", "CLAUDE-RESULT-Y")})
        self.assertEqual(states(self.check(rows, receiver="cursor"), "UNANSWERED"), {("grok", "CLAUDE-RESULT-Y")})

    def test_the_window_and_the_replay_instant(self):
        rows = [row("CODEX-RESULT-OLD", 0, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CODEX-RESULT-NEW", 200, "chatgpt-codex-desktop", "claude-code-cli"),
                row("CODEX-RESULT-FUTURE", 300, "chatgpt-codex-desktop", "claude-code-cli")]
        self.assertEqual({i["id"] for i in self.check(rows, 240, hours=3)}, {"CODEX-RESULT-NEW"})

    def main_on(self, rows, now_minute=60, extra=()):
        with mock.patch.object(hw, "read_board_rows", return_value=rows):
            return run_main(["--at", at(now_minute).strftime("%Y-%m-%dT%H:%M:%SZ")] + list(extra))


class Unreadable(unittest.TestCase):

    def test_a_board_read_that_raises_exits_2(self):
        for exc in (RuntimeError("HTTP 404"), SystemExit("bus never returned rows"), OSError("timed out")):
            with mock.patch.object(hw, "read_board_rows", side_effect=exc):
                rc, out = run_main([])
            self.assertEqual(rc, 2, exc)
            self.assertIn("BOARD UNREADABLE", out)

    def test_an_unreadable_rows_file_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            bad = os.path.join(d, "rows.json")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("<html>not rows</html>")
            self.assertEqual(run_main(["--rows-file", bad])[0], 2)
            self.assertEqual(run_main(["--rows-file", os.path.join(d, "absent.json")])[0], 2)

    def test_a_named_sent_log_that_is_missing_or_unreadable_exits_2_not_ok(self):
        # Codex HOLD on 290ff7cb: a missing --sent-log read as empty printed "0 posts logged" and OK.
        with tempfile.TemporaryDirectory() as d, mock.patch.object(hw, "read_board_rows", return_value=[]):
            for bad in (os.path.join(d, "absent.tsv"), d):
                rc, out = run_main(["--sent-log", bad])
                self.assertEqual(rc, 2, out)
                self.assertIn("SENT LOG UNREADABLE", out)
                self.assertNotIn("OK:", out)
            empty = os.path.join(d, "sent.tsv")
            open(empty, "w", encoding="utf-8").close()
            rc, out = run_main(["--sent-log", empty])
            self.assertEqual(rc, 0, "an empty log that exists is readable: nothing was sent")
            self.assertIn("0 posts logged", out)

    def test_a_sheet_row_becomes_the_watch_fields(self):
        cells = ["uuid-1", "2026-12-09T19:45:08.336715Z", "claude-code-cli", "ALL", "APPEND",
                 "BCB|v=1|id=REVIEW-ASK-1|phase=ASK|class=REVIEW|from=claude-code-cli|to=chatgpt-codex-desktop"
                 "|answers=A-1;A-2|text=x=y"]
        r = hw.board_row(cells)
        self.assertEqual((r["id"], r["row_id"], r["to"], r["answers"]),
                         ("REVIEW-ASK-1", "uuid-1", "chatgpt-codex-desktop", "A-1;A-2"))
        self.assertIsNone(hw.board_row(["x", "Open", "a", "b", "c", "BCB|id=Z"]))
        bare = hw.board_row(["ROW-9", "2026-12-09T19:45:08Z", "grok", "claude-code-cli", "APPEND", ""])
        self.assertEqual((bare["id"], bare["from"], bare["to"]), ("ROW-9", "grok", "claude-code-cli"))


class ReadBack(unittest.TestCase):

    def setUp(self):
        self.board = [row("REVIEW-ASK-1-20261209T1200Z", 0, "claude-code-cli", "chatgpt-codex-desktop", "ASK")]

    def test_a_logged_post_absent_after_5_minutes_is_missing(self):
        sent = [(at(0), "REVIEW-ASK-2-20261209T1200Z")]
        missing = hw.check_sent(sent, self.board, at(6))
        self.assertEqual([m["id"] for m in missing], ["REVIEW-ASK-2-20261209T1200Z"])
        self.assertIsNone(missing[0]["case_twin"])

    def test_inside_5_minutes_absence_is_not_yet_missing(self):
        self.assertEqual(hw.check_sent([(at(0), "REVIEW-ASK-2")], self.board, at(5)), [])

    def test_a_logged_post_that_is_on_the_board_is_fine(self):
        self.assertEqual(hw.check_sent([(at(0), "REVIEW-ASK-1-20261209T1200Z")], self.board, at(30)), [])

    def test_the_cli_flags_a_missing_post(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "sent.tsv")
            sent_log.record_sent("REVIEW-ASK-1-20261209T1200Z", log, at(0))
            sent_log.record_sent("REVIEW-ASK-2-20261209T1201Z", log, at(1))
            with mock.patch.object(hw, "read_board_rows", return_value=self.board):
                rc, out = run_main(["--at", at(10).strftime("%Y-%m-%dT%H:%M:%SZ"), "--sent-log", log])
        self.assertEqual(rc, 1)
        self.assertIn("MISSING REVIEW-ASK-2-20261209T1201Z logged as sent 9 min ago, not on the board", out)
        self.assertNotIn("MISSING REVIEW-ASK-1", out)

    def test_the_writer_appends_one_lf_line_with_the_exact_id(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "sent.tsv")
            sent_log.record_sent("REVIEW-ASK-996-757215f2-20261209T1945Z", log,
                                 datetime(2026, 12, 9, 19, 45, 21, tzinfo=timezone.utc))
            sent_log.record_sent("ROW-2", log, datetime(2026, 12, 9, 19, 46, 0))
            with open(log, "ab") as fh:
                fh.write(b"not a line\n\tno-time\n")
            with open(log, "rb") as fh:
                data = fh.read()
            self.assertTrue(data.startswith(b"2026-12-09T19:45:21Z\tREVIEW-ASK-996-757215f2-20261209T1945Z\n"))
            self.assertNotIn(b"\r", data)
            got = sent_log.read_sent(log)
        self.assertEqual([rid for _, rid in got], ["REVIEW-ASK-996-757215f2-20261209T1945Z", "ROW-2"])
        for bad in ("", "  ", "two words"):
            with self.assertRaises(ValueError):
                sent_log.record_sent(bad, os.devnull)

    def test_the_default_path_is_outside_the_checkout_unless_set(self):
        with mock.patch.dict(os.environ, {sent_log.ENV_VAR: ""}):
            self.assertFalse(sent_log.default_path().startswith(str(REPO)))
        with mock.patch.dict(os.environ, {sent_log.ENV_VAR: "/x/sent.tsv"}):
            self.assertEqual(sent_log.default_path(), "/x/sent.tsv")


if __name__ == "__main__":
    unittest.main()
