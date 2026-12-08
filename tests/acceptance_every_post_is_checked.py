"""THE GATE for "every board post is checked by the referee", as a runnable file.

The acceptance criteria are written by someone other than the builder and reach the builder and the
reviewer at the same time, runnable, before the round starts.

    py -3.14 tests/acceptance_every_post_is_checked.py     (from the repo root; prints a table)

It is deliberately NOT named test_* yet. Case A3 fails on the tree as it stands, so discovery must
leave this file alone until the build makes it pass. Renaming it to test_* and citing it in the
regression pack is the LAST step of this work, not the first.

WHAT IS ALREADY TRUE, measured on this tree, not assumed:

  - The shadow referee check in scripts/append.py is on by default and reads its settings from
    ~/.clutch/board-hook.json when nothing is exported.
  - The copy that actually runs is the one the board helper drives, which on Dec 7 2026 at 01:00Z
    was level with origin/main and carried both the default-on hook and context.actor. A gate in
    the tree is not the gate that runs, so this was checked against the copy that executes.
  - On a box whose config names a referee and a caller, with GOV_HOOK unset, the hook arms. Cases
    A1 and A2 below pass today and are here to stay passing, not to be built.

WHAT IS NOT TRUE YET, and is the whole point of this work:

  - No post can be SHOWN to have been checked. The verdict is one line on stderr. Where
    GOV_CALLER_GCLOUD is on, the check runs in a detached child whose stdout and stderr are
    discarded, so the verdict reaches nobody. A real post on Dec 7 at 01:04Z produced no verdict
    line anywhere a reader can reach.
  - So "every post is checked" rests on code reading alone. A flags-on run proves nothing until the
    log shows it ran. Case A3 is that proof, and A3 is the case that fails.

The harness is tests/test_append_shadow.py's own: ShadowAppend.exercise() drives append_mod.main()
against a local stub referee, with modes "ok", "down", "slow", "500", "400", "403", "cleartext" and
"slow-mint", and via "env", "config" or "clutch". It is reused rather than rebuilt, so these cases
run the real append path and not a model of it. Only the clock, the bus and the referee are ours.

If a case here passes while a post is still going unchecked, the case is wrong. Say so.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts", ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests.test_append_shadow import ROW_ID, SOURCE, ShadowAppend, append_mod  # noqa: E402

VERDICT = b"shadow-check verdict="

# Whether a refused post is HELD or only logged is now settled: it is only logged. The check stays
# shadow and fail-open, and there is no hold mode. B1 therefore stops reporting AWAITING SCOPE and
# becomes a real case that pins the decision down: a refusing verdict changes the verdict line and
# nothing else. Flipping this back to False would be a scope change, not a fix.
ENFORCEMENT_DECIDED = True
# What was decided. B1 asserts this, so a later build that adds holding turns B1 red.
HOLDING_IS_IN_SCOPE = False


class EveryPostIsChecked(ShadowAppend):
    """A1 to A3: the three things this work actually promises."""

    def shift_of(self, run):
        """The one referee decision in a run.

        run.seen is every request the stub answered, the token mint included, so a case that counts
        it whole is counting the wrong thing. Only /v1/shift is the referee being asked.
        """
        shift = [hit for hit in run.seen if hit["path"] == "/v1/shift"]
        self.assertEqual(1, len(shift), "the referee was not asked exactly once")
        return json.loads(shift[0]["body"])

    def test_a1_a_post_is_checked_with_nothing_exported(self):
        """A1. Default on. The config file alone arms the hook, as a fresh box has it."""
        run = self.exercise("ok", via="config")
        self.assertIn(VERDICT, run.stderr, "no verdict: the hook did not run")
        self.shift_of(run)

    def test_a2_the_verdict_names_the_agent_that_sent_the_row(self):
        """A2. Checked is per sender, not per machine: the sender rides as context.actor.

        Without this, one verdict cannot be told from another and "every post" is unprovable even
        when the check does run.
        """
        body = self.shift_of(self.exercise("ok", via="config"))
        # The five-key request object holds the context; it is not at the top level.
        context = (body.get("request") or {}).get("context") or {}
        self.assertIn("actor", context, "the verdict does not name the sender")
        self.assertTrue(str(context["actor"]).strip(), "actor is blank")

    def test_a3_the_verdict_is_recorded_where_a_reader_can_reach_it(self):
        """A3. THE FAILING CASE, and the reason this work exists.

        A verdict on the stderr of a detached child is not a record. After a post there must be a
        durable line naming the row and its verdict, readable later the way the row read-back is.
        The builder chooses where it lands; this case only insists that it lands somewhere and
        names the row it belongs to.
        """
        run = self.exercise("ok", via="config")
        recorded = getattr(append_mod, "_shadow_record", None)
        self.assertIsNotNone(
            recorded,
            "nothing records the verdict durably, so no post can be shown as checked")
        line = recorded(run.row) if callable(recorded) else None
        self.assertTrue(line, "the record is empty for a row that was just checked")
        self.assertIn("verdict=", str(line))


class TheHookStillCannotHurtACall(ShadowAppend):
    """A4 to A6: what must NOT change. Latency and uptime come first on a live call."""

    def test_a4_a_down_or_slow_referee_never_holds_the_append(self):
        """A4. Fail-open, measured against a skipped call rather than hoped for."""
        for mode in ("down", "slow", "500"):
            with self.subTest(mode=mode):
                run = self.exercise(mode, via="config")
                self.assertIn(VERDICT, run.stderr, "a failure must still be one verdict line")
                self.assertLess(run.elapsed, 6.0, "the append waited on the referee")

    def test_a5_the_off_switch_wins(self):
        """A5. GOV_HOOK=0 silences the check even with a referee configured."""
        os.environ["GOV_HOOK"] = "0"
        try:
            run = self.exercise("ok", via="config")
        finally:
            os.environ.pop("GOV_HOOK", None)
        self.assertNotIn(VERDICT, run.stderr)
        self.assertEqual([], run.seen, "the referee was asked with the hook off")

    def test_a6_no_secret_is_printed_by_any_of_it(self):
        """A6. This repository is public. A verdict line may name a row; never a token or a URL.

        WIDENED Dec 7 2026, on the reviewer's finding. A3 asked for a durable record and got one,
        and this case went on reading only stdout and stderr. The record is the one piece of this
        that outlives the process, so a secret reaching it is worse than one on a terminal, not
        better: a terminal scrolls away. A6 now holds the record to the same bar, and the row id
        is part of that, because the id is the caller's text and lands in the record verbatim.
        """
        run = self.exercise("ok", via="config")
        record = str(append_mod._shadow_record(run.row) or "")
        self.assertTrue(record, "no record to check: A3 and A6 cannot both be honest here")
        for blob in (run.stdout, run.stderr, record.encode("utf-8")):
            text = blob.decode("utf-8", "replace").lower()
            for word in ("bearer", "authorization", "id_token", "private_key", "secret"):
                self.assertNotIn(word, text, "a secret-shaped word reached the output")
        self.assertNotIn("://", record, "a URL reached the durable record")
        # And a row id that carries something, because an id of ROW-1 proves nothing about an id
        # that was pasted together by a caller.
        loaded = self.exercise("ok", via="config", row={
            "row_id": "ROW-owner@example.com-20261207T0400Z",
            "source_tag": "writer",
            "payload": "BCB|v=1|id=ROW-owner@example.com-20261207T0400Z|text=hello",
        })
        kept = str(append_mod._shadow_record(loaded.row) or "")
        self.assertTrue(kept, "the record cannot be found for this row, so it was not recorded")
        for fragment in ("@", "owner", "example.com"):
            self.assertNotIn(
                fragment, kept, "%r reached the durable record" % fragment)


class TheThreeGapsAreClosed(ShadowAppend):
    """A7 to A9: Blackboard 520's three findings, each pinned so its return turns a case red.

    Written after review found the suite green while three holes stayed open. For finding 1 the suite was
    green BECAUSE of the hole: tests/test_append_shadow.py pinned a box with no referee as silent
    (test_no_config_and_no_env_is_a_silent_skip), and assert_unchanged, the reference every "fails open"
    case compares against, defined a skipped call as one with empty stderr. Every class here inherits
    those cases. Both now state the opposite contract: a skip says unchecked.
    """

    def test_a7_a_box_with_no_referee_says_so_on_every_post(self):
        """A7. No referee named, hook not switched off: the post says UNCHECKED, on stderr and in the record.

        Before the fix this path returned with no line and no record, so an unchecked post looked exactly
        like a checked one to every reader.
        """
        run = self.exercise("none", via="config")       # the config names a caller and no referee
        self.assertIn(b"shadow-check verdict=unchecked", run.stderr,
                      "a post nobody checked went out with no word saying so")
        self.assertEqual([], run.seen, "no referee is named, so none may be asked")
        self.assertIn("verdict=unchecked", str(append_mod._shadow_record(run.row) or ""),
                      "the unchecked post left no record a reader can find")

    def test_a7b_a_referee_cannot_answer_unchecked(self):
        """A7b. "unchecked" is this file's own word. A referee that answers it is unreachable, not unchecked."""
        self.assertEqual("unreachable", append_mod._verdict_for_caller("unchecked"))

    def test_a8_a_long_post_is_checked_whole_not_its_pointer(self):
        """A8. The referee is given the hash of the WHOLE post, the bytes the spill stores, not the fitted row.

        Before the fix the check hashed row[5] after fitting, which for a long post is a pointer, so the
        long tail of a large post was written with no review of its content.
        """
        payload = "BCB|v=1|id=%s|phase=RESULT|from=writer|to=writer|text=%s" % (ROW_ID, "word " * 600)
        run = self.exercise("ok", via="config",
                            row={"row_id": ROW_ID, "source_tag": SOURCE, "payload": payload})
        posted = json.loads(run.row)[5]
        self.assertLess(len(posted), len(payload),
                        "the row was not fitted, so this case proves nothing about a long post")
        # The referee's shift body is {"request": {...}, "room", "epoch"}; the hash is inside "request".
        asked = [json.loads(s["body"])["request"] for s in run.seen
                 if s.get("body") and b"payload_sha256" in s["body"]]
        self.assertTrue(asked, "the referee was never asked about the long post")
        whole = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        self.assertEqual(whole, asked[-1]["payload_sha256"],
                         "the referee reviewed something other than the whole post")
        self.assertNotEqual(hashlib.sha256(posted.encode("utf-8")).hexdigest(), whole)

    def test_a9_a_verdict_is_readable_by_a_process_that_did_not_write_it(self):
        """A9. Another process, the reader script, finds the verdict in the named store.

        The record used to be reachable only from inside the writing process. A reader that runs in its own
        process is the test, because that is what another agent is.
        """
        self.exercise("ok", via="config")
        self.assertIn("verdict=", str(append_mod._fleet_record(ROW_ID) or ""),
                      "no fleet copy was written")
        reader = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "post_verdict.py"), ROW_ID],
            capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(0, reader.returncode, reader.stdout + reader.stderr)
        self.assertIn("fleet: row_id=%s verdict=" % ROW_ID, reader.stdout)
        self.assertNotIn("://", reader.stdout, "the reader printed a URL; this repository is public")


class HoldingARefusedPost(ShadowAppend):
    """B1: a refused post. The scope is settled as shadow, so this case pins that down."""

    def test_b1_a_refused_post_is_logged_and_still_posted(self):
        """B1. The referee answers 200 and REFUSES the row. The post must still go through.

        This is the case that stops "checked" drifting into "gated" later. A refusal is a cleanly
        answered verdict, not an error, so none of the A4 failure paths cover it: there the referee
        is down, slow or broken. Here it works perfectly and says no, which is the one shape that
        would tempt a build into holding the post.
        """
        if not ENFORCEMENT_DECIDED:
            self.skipTest("AWAITING SCOPE: whether a refused post is held is not decided.")
        self.assertFalse(
            HOLDING_IS_IN_SCOPE,
            "holding is out of scope: the check is shadow and fail-open, with no hold mode")

        run = self.exercise("deny", via="config")

        # The refusal was recorded...
        self.assertIn(VERDICT, run.stderr, "a refusal must still produce one verdict line")
        self.assertNotIn(
            b"verdict=allow", run.stderr, "the refusal was reported as an allow")
        # ...and it changed nothing else: the row was still sent.
        self.assertTrue(run.row, "the refused post was not appended, so the hook held it")
        self.assertLess(run.elapsed, 6.0, "the append waited on the referee")


def own_cases(case):
    """Only the cases this file declares.

    These classes inherit ShadowAppend for its setUp and its exercise(), which is the point: the
    cases run the real append path and not a copy of it. But ShadowAppend also carries its own
    sixty-odd tests, and loadTestsFromTestCase would pull every one of them into this table, three
    times over, burying the lines that are actually the gate.
    """
    return sorted(name for name, value in vars(case).items()
                  if name.startswith("test_") and callable(value))


def main():
    cases = (EveryPostIsChecked, TheHookStillCannotHurtACall, HoldingARefusedPost)
    suite = unittest.TestSuite()
    for case in cases:
        for name in own_cases(case):
            suite.addTest(case(name))
    result = unittest.TextTestRunner(verbosity=0, stream=sys.stderr).run(suite)

    bad = {}
    for case, _ in list(result.failures) + list(result.errors):
        bad[case.id().rsplit(".", 1)[-1]] = "FAIL"
    for case, _ in result.skipped:
        bad[case.id().rsplit(".", 1)[-1]] = "AWAITING SCOPE"

    print()
    print("EVERY BOARD POST IS CHECKED BY THE REFEREE")
    print("%-58s %s" % ("case", "state"))
    print("-" * 78)
    for case in cases:
        for name in own_cases(case):
            print("%-58s %s" % (name, bad.get(name, "PASS")))
    print("-" * 78)
    print("%d cases, %d not passing" % (result.testsRun, len(bad)))
    print("A3 is expected to fail until the build lands. This file keeps its name until it passes.")
    return 1 if (result.failures or result.errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
