#!/usr/bin/env python3
"""Addressing and dedupe for the shared agent waker.

The whole value of this waker is that it answers what is addressed to its agent
and stays silent otherwise. Both halves of that are failure modes with a history
on this fleet:

  - too narrow: the WhatsApp poller listened only for messages starting "Grok",
    so everything Mr Salam addressed to claude-code-cli, Foundry or Gemini was
    read by nothing at all. A doorbell wired to one name is not a doorbell.
  - too wide: a row that merely MENTIONS an agent is not addressed to it, and an
    agent that answers every mention of its own name is noise. Worse, a waker
    that treats its own posts as incoming answers itself forever.

Every addressing case runs for BOTH tags. One waker serves both, so a rule that
holds for foundry and not for gemini is a bug in the shared path, and the only
way to see it is to assert it twice.

Run: python -m unittest tests.test_agent_waker -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import agent_waker as aw  # noqa: E402

TAGS = ["foundry", "gemini", "grok"]

# A sender that is NOT one of the agents above. These fixtures used to say
# "grok" for this, which was fine while grok was only ever a bystander; the
# moment grok became a registered tag, "a row from another agent" and "a row
# from me" became the same fixture and the echo guard was no longer tested.
OTHER = "cowork-chrome"


def row(source, target, payload, ts="2026-09-19T12:00:00Z", rid="R1"):
    """A board row in the live column order, confirmed 2026-09-19."""
    return [rid, ts, source, target, "APPEND", payload]


class Registry(unittest.TestCase):
    def test_every_agent_has_an_adapter_and_a_doctrine(self):
        for tag, cfg in aw.AGENTS.items():
            with self.subTest(tag=tag):
                self.assertIn("module", cfg)
                self.assertIn("project", cfg)
                self.assertGreater(len(cfg["doctrine"]), 200)

    def test_doctrine_forbids_an_eta_it_cannot_keep(self):
        """The one sentence that keeps a reply from becoming a false promise."""
        for tag, cfg in aw.AGENTS.items():
            with self.subTest(tag=tag):
                self.assertIn("NEVER reply YES with an ETA", cfg["doctrine"])
                self.assertIn("no shell", cfg["doctrine"].lower())

    def test_state_files_do_not_collide(self):
        paths = {aw.state_path(t) for t in TAGS}
        self.assertEqual(len(paths), len(TAGS))
        self.assertTrue(aw.state_path("foundry").endswith(".foundry_waker_state.json"),
                        "renaming this orphans the watermark the live task already uses")


class Addressing(unittest.TestCase):
    def test_whatsapp_prefix_is_an_address(self):
        """The prefix IS the address - Mr Salam's 2026-09-19T04:26Z ask.

        His message arrives tagged `whatsapp` with the sheet in Target_Surface
        and no to= anywhere, so every ordinary addressing field misses it.
        """
        for tag in TAGS:
            with self.subTest(tag=tag):
                self.assertTrue(aw.addressed_to(
                    row("whatsapp", "Blackboard Alpha DB", tag.capitalize() + " - TRACK speed"), tag))
                self.assertTrue(aw.addressed_to(
                    row("whatsapp", "Blackboard Alpha DB", tag + ": what is p95?"), tag))

    def test_whatsapp_for_another_agent_is_not_mine(self):
        self.assertFalse(aw.addressed_to(
            row("whatsapp", "Blackboard Alpha DB", "Gemini - make sure architecture holds"), "foundry"))
        self.assertFalse(aw.addressed_to(
            row("whatsapp", "Blackboard Alpha DB", "Foundry - TRACK speed"), "gemini"))

    def test_a_mention_is_not_an_address(self):
        """'ask gemini about speed' is about Gemini, not to Gemini."""
        for tag in TAGS:
            with self.subTest(tag=tag):
                self.assertFalse(aw.addressed_to(
                    row("whatsapp", "Blackboard Alpha DB", "ask %s about speed" % tag), tag))

    def test_board_to_and_cc_and_target_surface(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                self.assertTrue(aw.addressed_to(
                    row(OTHER, "claude-code-cli", "BCB|v=1|to=%s;ALL|ask=x" % tag), tag))
                self.assertTrue(aw.addressed_to(
                    row(OTHER, "claude-code-cli", "BCB|v=1|to=%s|cc=%s|ask=x" % (OTHER, tag)), tag))
                self.assertTrue(aw.addressed_to(
                    row(OTHER, "%s;ALL" % tag, "BCB|v=1|ask=x"), tag))

    def test_not_addressed(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                self.assertFalse(aw.addressed_to(
                    row(OTHER, "codex", "BCB|v=1|to=codex;chatgpt|ask=x"), tag))

    def test_own_rows_are_recognised(self):
        """Without this the waker answers itself forever."""
        for tag in TAGS:
            with self.subTest(tag=tag):
                self.assertTrue(aw.is_from(row(tag, OTHER, "anything"), tag))
                self.assertFalse(aw.is_from(row(OTHER, tag, "anything"), tag))

    def test_one_agent_does_not_answer_the_others_mail(self):
        r = row(OTHER, "foundry", "BCB|v=1|to=foundry|ask=x")
        self.assertTrue(aw.addressed_to(r, "foundry"))
        self.assertFalse(aw.addressed_to(r, "gemini"))


class Selection(unittest.TestCase):
    def test_own_rows_are_never_selected(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                rows = [row(tag, "grok;ALL", "BCB|v=1|id=X|reply", rid="A")]
                self.assertEqual(aw.select(rows, set(), tag), [])

    def test_repeat_asks_collapse_to_the_newest(self):
        """Six grok nudges under one BCB id must not become six replies."""
        rows = [
            row(OTHER, "foundry", "BCB|v=1|id=NUDGE-1|ask=wake up",
                ts="2026-09-19T09:00:00Z", rid="A"),
            row(OTHER, "foundry", "BCB|v=1|id=NUDGE-1|ask=wake up",
                ts="2026-09-19T11:00:00Z", rid="B"),
            row(OTHER, "foundry", "BCB|v=1|id=NUDGE-1|ask=wake up",
                ts="2026-09-19T13:00:00Z", rid="C"),
        ]
        picked = aw.select(rows, set(), "foundry")
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["row"][0], "C", "newest of the group wins")
        self.assertEqual(picked[0]["reasks"], 2, "and it says how many it collapsed")

    def test_already_answered_ids_are_skipped(self):
        rows = [row(OTHER, "gemini", "BCB|v=1|id=DONE-1|ask=x", rid="A")]
        self.assertEqual(aw.select(rows, {"DONE-1"}, "gemini"), [])

    def test_unparseable_timestamp_is_skipped_not_guessed(self):
        rows = [row(OTHER, "gemini", "BCB|v=1|id=Z|ask=x", ts="Friday, September 4", rid="A")]
        self.assertEqual(aw.select(rows, set(), "gemini"), [])

    def test_newest_first_so_current_requests_do_not_wait_behind_backlog(self):
        rows = [
            row(OTHER, "gemini", "BCB|v=1|id=B2|ask=x", ts="2026-09-19T13:00:00Z", rid="B"),
            row(OTHER, "gemini", "BCB|v=1|id=A1|ask=x", ts="2026-09-19T09:00:00Z", rid="A"),
        ]
        picked = aw.select(rows, set(), "gemini")
        self.assertEqual([p["row"][0] for p in picked], ["B", "A"])


class Budget(unittest.TestCase):
    """The budget that made every Foundry reply an empty one.

    The waker shipped asking for 700 tokens. claude-opus-5 on the Foundry
    anthropic route emits a thinking block first and thinking counts against
    max_tokens, so on 2026-09-20 every pass returned stop_reason=max_tokens,
    blocks=['thinking'], out 700 of 700, and not one word of prose. The doorbell
    rang, the call was billed, the caller heard nothing.

    foundry_agent.py already carried the measurement: 1024 empty, 4096 a full
    answer to the identical prompt. These assertions exist so the number cannot
    drift back under the figure that is known to fail.
    """

    def test_default_budget_is_above_the_figure_known_to_fail(self):
        self.assertGreater(
            aw.DEFAULT_MAX_TOKENS, 1024,
            "1024 was MEASURED empty on claude-opus-5 via Foundry; a default at "
            "or below it buys thinking tokens and no answer")

    def test_call_agent_forwards_the_budget_to_an_adapter_that_takes_one(self):
        seen = {}

        class Adapter(object):
            @staticmethod
            def ask(prompt, max_tokens=None):
                seen["max_tokens"] = max_tokens
                return ("text", "route")

        aw.sys.modules["fake_budget_adapter"] = Adapter
        try:
            aw.call_agent({"module": "fake_budget_adapter"}, "hello")
            self.assertEqual(seen["max_tokens"], aw.DEFAULT_MAX_TOKENS)
            aw.call_agent({"module": "fake_budget_adapter"}, "hello", 2048)
            self.assertEqual(seen["max_tokens"], 2048)
        finally:
            del aw.sys.modules["fake_budget_adapter"]

    def test_an_adapter_without_the_argument_is_still_called(self):
        """gemini_agent.ask takes no max_tokens. The fallback is a signature
        test, and it must not turn that adapter into a silent no-answer."""
        calls = []

        class Adapter(object):
            @staticmethod
            def ask(prompt):
                calls.append(prompt)
                return ("text", "route")

        aw.sys.modules["fake_plain_adapter"] = Adapter
        try:
            text, route = aw.call_agent({"module": "fake_plain_adapter"}, "hello")
            self.assertEqual(calls, ["hello"])
            self.assertEqual(text, "text")
        finally:
            del aw.sys.modules["fake_plain_adapter"]


class TagBoundaries(unittest.TestCase):
    """grok is a PREFIX of grok-bot, and they are different lanes.

    grok is the xAI API route this waker drives. grok-bot is the Grok Bot
    desktop app that drives the laptop itself. Before these assertions, every
    addressing field was matched with `me in field`, so the moment grok was
    registered it began claiming grok-bot's mail - answering as the wrong party,
    with a doctrine that describes a different set of powers.
    """

    def test_grok_does_not_answer_grok_bots_mail(self):
        self.assertFalse(aw.addressed_to(row("claude-code-cli", "grok-bot", "x"), "grok"))
        self.assertFalse(
            aw.addressed_to(row("claude-code-cli", "ALL", "BCB|v=1|to=grok-bot|ask=x"), "grok"))

    def test_grok_still_answers_its_own(self):
        self.assertTrue(aw.addressed_to(row("claude-code-cli", "grok", "x"), "grok"))
        self.assertTrue(
            aw.addressed_to(row("claude-code-cli", "ALL", "BCB|v=1|to=grok;foundry|ask=x"), "grok"))
        self.assertTrue(
            aw.addressed_to(row("claude-code-cli", "ALL",
                                "BCB|v=1|to=codex|cc=vm-cowork;grok;ALL|ask=x"), "grok"))

    def test_a_multi_tag_target_still_matches_each_tag(self):
        r = row("claude-code-cli", "foundry;gemini;chat-mobile", "x")
        for tag in ("foundry", "gemini"):
            with self.subTest(tag=tag):
                self.assertTrue(aw.addressed_to(r, tag))
        self.assertFalse(aw.addressed_to(r, "grok"))

    def test_his_whatsapp_prefix_reaches_grok(self):
        """2026-09-19T22:59Z, unanswered for sixteen hours: "Grok can you reply?"."""
        r = row("whatsapp", "Blackboard Alpha DB", "Grok can you reply?")
        self.assertTrue(aw.addressed_to(r, "grok"))
        self.assertFalse(aw.addressed_to(r, "gemini"))


class GrokLane(unittest.TestCase):
    def test_the_standby_never_claims_claude_code_cli_is_closed(self):
        # 2026-09-24: the standby told him "the claude-code-cli lane is not open
        # right now" while that session was working and replied minutes later.
        # The standby cannot know whether the session is open, so it must not
        # say it is closed.
        # Checked as the exact old claims, not bare words: the new doctrine
        # has to NAME them to forbid them ("never say it is closed"), and a
        # substring cannot carry that negation.
        doctrine = " ".join(aw.AGENTS["claude-api"]["doctrine"].lower().split())
        self.assertNotIn("the claude-code-cli lane is not open right now", doctrine)
        self.assertNotIn("addressed claude-code-cli and no session was open", doctrine)
        self.assertIn("you do not know whether the claude-code-cli session is open", doctrine)
        # 2026-09-29: the opposite claim failed too. It promised "the claude-code-cli session will
        # also see your message" while the session's watch had lapsed; four messages went
        # unanswered for 20 minutes. The standby says the message is queued, and how he will know.
        self.assertNotIn("say, in one short line before your answer, something like: this is the api "
                         "standby answering straight away; the claude-code-cli session will also see", doctrine)
        self.assertIn("your message is queued for the claude-code-cli session, which confirms here when it "
                      "picks it up - if it has not confirmed within about 15 minutes, it has not picked it up "
                      "and may be unavailable", doctrine)
        self.assertNotIn("it is not running", doctrine)            # silence is not a diagnosis (Codex on #294)

    def test_grok_doctrine_separates_the_api_from_the_desktop_app(self):
        """The one confusion that would make a grok reply actively misleading."""
        d = aw.AGENTS["grok"]["doctrine"]
        self.assertIn("desktop app", d.lower())
        self.assertIn("cannot", d.lower())

    def test_grok_state_file_is_not_the_whatsapp_pollers(self):
        self.assertTrue(aw.state_path("grok").endswith(".grok_waker_state.json"),
                        "must not collide with .grok_wa_inbox_state.json")


class NewestFirst(unittest.TestCase):
    """A stalled watermark must not put today's request at the back of the queue."""

    def test_newest_request_outranks_older_whatsapp_and_fleet_rows(self):
        rows = [
            row("claude-code-cli", "grok", "BCB|v=1|id=OLD-1|ask=x",
                ts="2026-09-19T23:00:00Z", rid="FLEET"),
            row("whatsapp", "Blackboard Alpha DB", "Grok can you reply?",
                ts="2026-09-19T22:59:00Z", rid="OLDER-WA"),
        ]
        picked = aw.select(rows, set(), "grok")
        self.assertEqual([item["row"][0] for item in picked], ["FLEET", "OLDER-WA"])

    def test_rows_are_strictly_newest_first(self):
        rows = [
            row("whatsapp", "Blackboard Alpha DB", "Grok first",
                ts="2026-09-19T22:59:00Z", rid="A"),
            row("whatsapp", "Blackboard Alpha DB", "Grok second",
                ts="2026-09-19T23:10:00Z", rid="B"),
        ]
        self.assertEqual([p["row"][0] for p in aw.select(rows, set(), "grok")], ["B", "A"])


class PeerEcho(unittest.TestCase):
    """Three agents paying for each other's conversation, for ever.

    Replies are posted `to=<sender>;ALL`. foundry answers a row from grok and
    addresses it to grok; grok reads it as mail and answers THAT, addressed to
    foundry. Measured on the live board within an hour of grok being
    registered, and legible in the Row_IDs it left:

        GROK-WAKE-FOUNDRY-WAKE-GROK-OVERNIGHT-FLEET-1312
        FOUNDRY-WAKE-GROK-WAKE-FOUNDRY-WAKE-GROK-OVERNIGHT-FL

    `is_from` only ever stopped an agent answering ITSELF.
    """

    def test_a_peers_reply_is_not_an_ask(self):
        for tag in TAGS:
            for peer in TAGS:
                if peer == tag:
                    continue
                with self.subTest(tag=tag, peer=peer):
                    r = row(peer, "%s;ALL" % tag,
                            "%s|answers=X|evidence=STATED|route=y|REPLY: ..."
                            % aw.WAKER_REPLY_MARK)
                    self.assertTrue(aw.is_waker_reply(r))
                    self.assertEqual(aw.select([r], set(), tag), [])

    def test_rows_written_before_the_marker_existed_are_still_caught(self):
        """The board already holds these. The marker cannot reach backwards."""
        r = row("foundry", "grok;ALL", "answers=GROK-OVERNIGHT-FLEET-1312|evidence=STATED|y")
        self.assertTrue(aw.is_waker_reply(r))
        self.assertEqual(aw.select([r], set(), "grok"), [])

    def test_it_does_not_gag_claude_code_cli_answering_him(self):
        """`answers=` alone is not the signal - the SENDER carries it.

        claude-code-cli writes `answers=WRK-...` when replying to Mr Salam, and
        those rows SHOULD be answered by the agents. Gating on the substring
        alone would silence exactly the traffic that matters.
        """
        r = row("claude-code-cli", "whatsapp;grok;ALL",
                "answers=WRK-477e7897|evidence=MEASURED|what was fixed today")
        self.assertFalse(aw.is_waker_reply(r))
        self.assertEqual(len(aw.select([r], set(), "grok")), 1)

    def test_a_genuine_ask_between_agents_still_gets_through(self):
        """Peers may still ask each other things. Only REPLIES are gagged."""
        r = row("grok", "foundry", "BCB|v=1|id=ASK-1|ask=benchmark this build")
        self.assertFalse(aw.is_waker_reply(r))
        self.assertEqual(len(aw.select([r], set(), "foundry")), 1)

    def test_answers_in_the_TEXT_is_not_a_reply(self):
        """2026-10-08: the board watcher dropped the one Gemini review Mr. Salam approved, because
        Grok's text told Gemini how to reply: "Reply RESULT answers=..."."""
        r = row("grok", "gemini",
                "BCB|v=1|id=GROK-GOV-ARCH-REVIEW-GEMINI-1415|phase=REQUEST|from=grok|to=gemini|text=ONE "
                "ASK for Gemini. Reply RESULT answers=GROK-GOV-ARCH-REVIEW-GEMINI-1415 with evidence=STATED.")
        self.assertFalse(aw.is_waker_reply(r))
        self.assertEqual(len(aw.select([r], set(), "gemini")), 1)
        # Even where the phase is not an ask phase, a mention in the text is not the field.
        for payload in ("BCB|v=1|id=U-1|phase=UPDATE|to=gemini|text=re-check, then reply answers=U-1",
                        "BCB|v=1|id=U-2|to=gemini|text=see answers=X for the format"):
            self.assertFalse(aw.is_waker_reply(row("grok", "gemini", payload)), payload)

    def test_a_peers_dispatch_that_follows_up_is_still_an_ask(self):
        for phase in ("DISPATCH", "REQUEST", "TASK", "ASK"):
            r = row("grok", "gemini", "BCB|v=1|id=G-%s|phase=%s|answers=EARLIER-1|ask=review this" % (phase, phase))
            self.assertFalse(aw.is_waker_reply(r), phase)

    def test_a_peers_result_or_done_with_the_field_is_still_a_reply(self):
        for phase in ("RESULT", "DONE", "NOTE"):
            r = row("grok", "gemini", "BCB|v=1|id=G-%s|phase=%s|answers=EARLIER-1|text=done" % (phase, phase))
            self.assertTrue(aw.is_waker_reply(r), phase)

    def test_his_whatsapp_is_never_mistaken_for_an_echo(self):
        r = row("whatsapp", "Blackboard Alpha DB", "Grok can you reply?")
        self.assertFalse(aw.is_waker_reply(r))


class SourceHygiene(unittest.TestCase):
    def test_no_control_bytes_in_the_module(self):
        """The escape that got written instead of escaped.

        A \b typed into a regex through a shell heredoc reached this file as a
        real 0x08 byte. The guard then matched nothing, and grep printed the
        line as though it were fine, because a backspace renders as nothing.
        Cheap to assert; invisible to read.
        """
        src = open(aw.__file__, encoding="utf-8").read()
        allowed = {chr(9), chr(10), chr(13)}
        bad = sorted({c for c in src if ord(c) < 32 and c not in allowed})
        self.assertEqual(bad, [], "control bytes in source: %r" % bad)


class StandbyForHimOnly(unittest.TestCase):
    """claude-api answers HIS messages to claude-code-cli, and nothing else.

    He wrote "Claude-code-cli can you answers questions on health science?" on
    WhatsApp at 2026-09-20T21:23Z. It reached the board and sat three hours,
    because foundry, gemini and grok each have a doorbell and the
    claude-code-cli tag has none.

    The standby is deliberately narrow. The fleet writes to claude-code-cli
    constantly - every waker reply is addressed to it, and codex sends it long
    technical reviews that want a lane with a shell, not a model. Answering
    those would be noise and spend. His messages are the only ones with nobody
    else watching them.
    """

    HIS = "Claude-code-cli can you answers questions on health science?"

    def test_his_whatsapp_message_reaches_the_standby(self):
        r = row("whatsapp", "Blackboard Alpha DB", self.HIS)
        self.assertTrue(aw.addressed_to(r, "claude-api"))
        self.assertEqual(len(aw.select([r], set(), "claude-api")), 1)

    def test_a_row_addressed_to_it_directly_still_works(self):
        self.assertTrue(aw.addressed_to(row("whatsapp", "claude-api", "x"), "claude-api"))

    def test_codex_reviews_to_claude_code_cli_are_left_alone(self):
        """These want the lane with a shell. A model answering them is noise."""
        r = row("chatgpt-codex-desktop", "claude-code-cli,ALL",
                "BCB|v=1|to=claude-code-cli|a long technical review")
        self.assertFalse(aw.addressed_to(r, "claude-api"))

    def test_waker_replies_to_claude_code_cli_are_left_alone(self):
        r = row("gemini", "claude-code-cli;ALL",
                "%s|answers=X|evidence=STATED|y" % aw.WAKER_REPLY_MARK)
        self.assertFalse(aw.addressed_to(r, "claude-api"))

    def test_it_does_not_take_another_agents_prefix(self):
        """He addresses one agent at a time. Grok's mail stays grok's."""
        r = row("whatsapp", "Blackboard Alpha DB", "Grok can you reply?")
        self.assertFalse(aw.addressed_to(r, "claude-api"))
        self.assertTrue(aw.addressed_to(r, "grok"))

    def test_the_standby_is_not_the_lane_it_stands_in_for(self):
        """The doctrine must say so. claude-code-cli means a shell and a PR;
        a model endpoint answering under that name is the false-capability
        claim every doctrine here exists to stop."""
        d = aw.AGENTS["claude-api"]["doctrine"]
        self.assertIn("claude-api", d)
        self.assertIn("NOT", d)
        self.assertIn("claude-code-cli", d)
        for cannot in ("no shell", "no repository"):
            self.assertIn(cannot, d.lower())

    def test_only_the_standby_has_standby_config(self):
        for tag, cfg in aw.AGENTS.items():
            with self.subTest(tag=tag):
                if tag == "claude-api":
                    self.assertEqual(cfg["standby_when_sender"], ("whatsapp",))
                else:
                    self.assertNotIn("standby_for", cfg)


class ReplyRowId(unittest.TestCase):
    def test_the_readable_prefix_keeps_the_source_id_and_a_hash_of_all_of_it(self):
        rid = aw.reply_row_id("gemini", "SYNTHETIC.ASK")
        self.assertTrue(rid.startswith("GEMINI-WAKE-SYNTHETIC.ASK-"), rid)
        self.assertEqual(len(rid.rsplit("-", 1)[-1]), 10)

    def test_a_dot_and_an_underscore_do_not_share_a_reply_id(self):
        first, second = "SYNTHETIC.ASK", "SYNTHETIC_ASK"
        self.assertEqual(aw.legacy_reply_row_id("gemini", first),
                         aw.legacy_reply_row_id("gemini", second))
        self.assertNotEqual(aw.reply_row_id("gemini", first),
                            aw.reply_row_id("gemini", second))

    def test_two_long_ids_with_the_same_forty_character_prefix_do_not_collide(self):
        first, second = ("L" * 40) + "ONE", ("L" * 40) + "TWO"
        self.assertEqual(aw.legacy_reply_row_id("gemini", first),
                         aw.legacy_reply_row_id("gemini", second))
        self.assertNotEqual(aw.reply_row_id("gemini", first),
                            aw.reply_row_id("gemini", second))
        self.assertTrue(aw.reply_row_id("gemini", first).startswith("GEMINI-WAKE-" + ("L" * 40) + "-"))


class ReplyPhaseTest(unittest.TestCase):
    """A waker's answer to a row that asks for a result is a RESULT (the owner via Grok, 2026-09-29:
    Gemini never posted one; every waker reply was phase=DONE)."""

    def row(self, payload):
        return ["id", "2026-09-29T06:24:08Z", "grok", "gemini", "APPEND", payload]

    def test_a_dispatch_or_ask_is_answered_with_a_result(self):
        for phase in ("DISPATCH", "REVIEW_REQUEST", "REQUEST", "REVIEW", "ORDER", "TASK", "HANDOFF",
                      "BATON", "ASK", "dispatch"):
            self.assertEqual("RESULT", aw.reply_phase(self.row("BCB|v=1|id=X|phase=%s|from=grok|to=gemini" % phase)), phase)

    def test_anything_else_is_answered_with_done(self):
        for payload in ("BCB|v=1|id=X|phase=NOTE|from=grok", "BCB|v=1|id=X|phase=RESULT|from=codex",
                        "BCB|v=1|id=X|phase=REVIEW_RESULT|from=codex", "BCB|v=1|id=X|phase=REQ|from=grok",
                        "BCB|v=1|id=X|phase=PROGRESS|from=grok", "BCB|v=1|id=X|phase=HOLD|from=grok",
                        "no bcb payload at all", "BCB|v=1|id=X|note=phase=DISPATCH-like text"):
            self.assertEqual("DONE", aw.reply_phase(self.row(payload)), payload)
        self.assertEqual("DONE", aw.reply_phase(["id", "ts"]))                   # a short row

    def test_the_phase_reaches_the_post(self):
        from unittest import mock
        seen = []

        def run(args, **kw):
            seen.append(args)
            return mock.Mock(stdout="VERIFIED on the board", stderr="")
        with mock.patch.object(aw.subprocess, "run", side_effect=run):
            self.assertTrue(aw.post_reply("gemini", {"project": "Blackboard"}, "text", "grok;ALL", "X", False,
                                          phase="RESULT"))
        self.assertEqual("RESULT", seen[0][seen[0].index("--phase") + 1])

    def test_a_spill_that_did_not_land_is_said_even_when_the_row_is_verified(self):
        """2026-10-15: every long Gemini reply posted a full= pointer to an object the waker could not
        write; fleet_agent printed SPILL_UNCONFIRMED and the waker, seeing VERIFIED, printed nothing."""
        import contextlib
        import io
        from unittest import mock
        said = ("  append said: ok\n  SPILL_UNCONFIRMED: HTTPError: HTTP Error 403: Forbidden\n"
                "  VERIFIED on the board: Row_ID=X\n")
        out = io.StringIO()
        with mock.patch.object(aw.subprocess, "run", return_value=mock.Mock(stdout=said, stderr="")), \
                contextlib.redirect_stdout(out):
            self.assertTrue(aw.post_reply("gemini", {"project": "Blackboard"}, "text", "grok;ALL", "X", False))
        self.assertIn("SPILL_UNCONFIRMED: HTTPError: HTTP Error 403", out.getvalue())
        quiet = io.StringIO()
        with mock.patch.object(aw.subprocess, "run",
                               return_value=mock.Mock(stdout="  VERIFIED on the board: Row_ID=X\n", stderr="")), \
                contextlib.redirect_stdout(quiet):
            aw.post_reply("gemini", {"project": "Blackboard"}, "text", "grok;ALL", "X", False)
        self.assertEqual("", quiet.getvalue(), "a clean post stays quiet")

    def test_the_set_is_the_board_s_measured_ask_set_plus_ask(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        "tools", "board_governor"))
        import board_facts
        self.assertEqual(set(board_facts.ASK_PHASES) | {"ASK"}, set(aw.RESULT_FOR))

    def test_fleet_agent_parses_a_result_post(self):
        import fleet_agent
        args = fleet_agent.build_parser().parse_args(["post", "text", "--phase", "RESULT"])
        self.assertEqual("RESULT", args.phase)
        with self.assertRaises(SystemExit):                       # the choices still bind
            fleet_agent.build_parser().parse_args(["post", "text", "--phase", "FINISHED"])


class TheBoardIsTheSharedDEDUPE(unittest.TestCase):
    """MEASURED ON THE LIVE BOARD, 2026-10-07. One Row_ID,
    GEMINI-WAKE-CCC-GEMINI-COMPARISON-DESIGN-20261007T04-be7c918643, appended TWICE with DIFFERENT
    answers 4.5 minutes apart - 989 characters at 05:21:14Z and 874 at 05:25:56Z. One identifier,
    two different statements of what Gemini said.

    reply_row_id() is deterministic, so a second answer necessarily reuses the first's Row_ID. The
    only dedupe was `answered_ids`, the laptop's state file, with claim_answer() returning True
    because "the laptop waker is the only writer of its file, so the claim is free" - true of the
    FILE, false of the BOARD. cloud/agent-waker dedupes against a shared GCS store instead, so the
    laptop pass and the cloud pass each looked in their own store and each answered.

    The board is the only store both runners share."""

    def test_an_ask_already_answered_on_the_board_is_not_selected(self):
        """With EMPTY local state, which is the cloud runner's view of a laptop pass."""
        ask = row("claude-code-cli", "gemini", "BCB|v=1|id=ASK-1|phase=ASK|text=q",
                  ts="2026-09-19T12:00:00Z", rid="ASK-1")
        reply = row("gemini", "claude-code-cli;ALL",
                    "BCB|v=1|id=GEMINI-WAKE-ASK-1|wakerreply=1|answers=ASK-1|text=a",
                    ts="2026-09-19T12:04:00Z", rid="GEMINI-WAKE-ASK-1")
        self.assertEqual([], aw.select([ask, reply], set(), "gemini"),
                         "the board already shows this answered")

    def test_an_unanswered_ask_is_still_selected(self):
        """The positive control. If this ever fails, the guard above is a mute button."""
        ask = row("claude-code-cli", "gemini", "BCB|v=1|id=ASK-2|phase=ASK|text=q",
                  ts="2026-09-19T12:00:00Z", rid="ASK-2")
        self.assertEqual(1, len(aw.select([ask], set(), "gemini")))

    def test_another_agents_reply_to_the_ask_sender_prevents_duplicate_answer(self):
        ask = row("claude-code-cli", "gemini;grok", "BCB|v=1|id=ASK-3|phase=ASK|text=q",
                  ts="2026-09-19T12:00:00Z", rid="ASK-3")
        reply = row("grok", "claude-code-cli;ALL",
                    "BCB|v=1|id=GROK-WAKE-ASK-3|phase=RESULT|answers=ASK-3|text=a",
                    ts="2026-09-19T12:01:00Z", rid="GROK-WAKE-ASK-3")
        self.assertEqual([], aw.select([ask, reply], set(), "gemini"))

    def test_answer_reference_not_addressed_to_sender_does_not_suppress(self):
        ask = row("claude-code-cli", "gemini", "BCB|v=1|id=ASK-4|phase=ASK|text=q", rid="ASK-4")
        reply = row("grok", "someone-else",
                    "BCB|v=1|id=GROK-WAKE-ASK-4|phase=RESULT|answers=ASK-4|text=a",
                    ts="2026-09-19T12:01:00Z", rid="GROK-WAKE-ASK-4")
        self.assertEqual(1, len(aw.select([ask, reply], set(), "gemini")))

    def test_answered_on_board_requires_exact_answer_and_original_sender_target(self):
        ask = row("claude-code-cli", "gemini", "BCB|v=1|id=A-1|phase=ASK|text=q", rid="ask")
        answered = row("grok", "claude-code-cli;ALL",
                       "BCB|v=1|id=GROK-R|phase=RESULT|answers=A-1|text=a", rid="r1")
        wrong_target = row("gemini", "someone-else",
                           "BCB|v=1|id=R2|phase=RESULT|answers=A-2|text=a", rid="r2")
        ask2 = row("claude-code-cli", "gemini", "BCB|v=1|id=A-2|phase=ASK|text=q", rid="ask2")
        quoted = row("gemini", "claude-code-cli;ALL", "BCB|v=1|id=R3|text=answers=A-2", rid="r3")
        self.assertEqual({"A-1"}, aw.answered_on_board(
            [ask, answered, ask2, wrong_target, quoted], "gemini"))

    def test_the_reply_row_id_is_deterministic_which_is_why_this_matters(self):
        """Two answers to one ask cannot coexist: they are the same Row_ID by construction. The
        dedupe has to happen BEFORE the model call, not be caught at the append."""
        self.assertEqual(aw.reply_row_id("gemini", "ASK-1"),
                         aw.reply_row_id("gemini", "ASK-1"))





class RedisRequests(unittest.TestCase):
    """A REDIS-OP line in a reply becomes one governed request row, posted by the adapter.

    The access list has named gemini and grok since 2026-10-08, and neither could produce the one row
    the worker reads (Action_Type AYA_REQ): post_reply writes a phase row. These pin the only path
    a waker's model has - the structured line - and that it never leaks into the pipe-delimited row.
    """

    def test_a_well_formed_line_is_the_request_and_leaves_the_body(self):
        req, _ = aw.redis_request("REDIS-OP|op=xrange|key=fleet:inbox:gemini|count=5|after=1791756204281-0")
        self.assertEqual(("xrange", "1791756204281-0", "5"), (req["op"], req["after"], req["count"]))
        req, body = aw.redis_request("Short answer.\nREDIS-OP|op=xadd|key=conf:side:20261011|val=the lease holds\nMore.")
        self.assertEqual({"op": "xadd", "key": "conf:side:20261011", "val": "the lease holds",
                          "field": None, "count": None}, req)
        self.assertEqual("Short answer.\nMore.", body)

    def test_the_mark_is_case_insensitive_and_first_value_wins(self):
        req, _ = aw.redis_request("redis-op|op=get|key=proj:first|key=proj:second")
        self.assertEqual(("get", "proj:first"), (req["op"], req["key"]))

    def test_a_mention_in_prose_is_not_a_request(self):
        req, body = aw.redis_request("As the doctrine says, a REDIS-OP|op=get line asks for a read.")
        self.assertIsNone(req)
        self.assertIn("REDIS-OP|op=get", body)      # prose stays prose

    def test_one_request_per_reply_and_the_rest_is_said_not_dropped(self):
        req, body = aw.redis_request("REDIS-OP|op=set|key=proj:a|val=1\nREDIS-OP|op=set|key=proj:b|val=2\nprose")
        self.assertEqual("proj:a", req["key"])
        self.assertNotIn("REDIS-OP|", body.splitlines()[0])
        self.assertIn("1 REDIS-OP line in this reply could not be posted", body)

    def test_a_malformed_line_makes_no_request_and_never_reaches_the_row(self):
        for text in ("REDIS-OP|op=set|key=proj:a",            # a write with no value
                     "REDIS-OP|op=get|key=proj:a b",           # whitespace in the key
                     "REDIS-OP|op=flushall|key=proj:a",        # not an op the governor knows
                     "REDIS-OP|key=proj:a"):                   # no op at all
            with self.subTest(text=text):
                req, body = aw.redis_request(text)
                self.assertIsNone(req)
                self.assertNotIn("REDIS-OP|", body)
                self.assertIn("could not be posted", body)

    def test_a_read_carries_its_count(self):
        req, _ = aw.redis_request("REDIS-OP|op=xrange|key=conf:side:20261011|count=5")
        self.assertEqual(("xrange", "5"), (req["op"], req["count"]))

    def test_every_post_request_call_names_the_ask_it_answers(self):
        """The stable request id is only stable if the caller passes the ask being answered. Without
        `answers`, request_id() hashes the empty string and every request from this agent would share
        one id, which the worker's gov:req marker then refuses. main() is the caller."""
        import ast
        tree = ast.parse(open(aw.__file__, encoding="utf-8").read())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", None) == "post_request"]
        self.assertTrue(calls, "main() no longer posts a request")
        for call in calls:
            self.assertIn("answers", [kw.arg for kw in call.keywords],
                          "a post_request call at line %d does not say which ask it answers" % call.lineno)
        self.assertNotEqual(aw.request_id("gemini", "A-1"), aw.request_id("gemini", "A-2"))
        self.assertEqual(aw.request_id("gemini", "A-1"), aw.request_id("gemini", "A-1"))

    def test_post_request_goes_through_fleet_agent_request_and_trusts_only_the_read_back(self):
        calls = []

        class Done:
            def __init__(self, out):
                self.stdout, self.stderr = out, ""

        def fake_run(args, **kw):
            calls.append(args)
            return Done("  request X: set proj:k\n  VERIFIED on the board: Row_ID=GEMINI-REDIS-1 Source_Tag=gemini")
        real = aw.subprocess.run
        aw.subprocess.run = fake_run
        try:
            ok, rid = aw.post_request("gemini", {"project": "FLEET"},
                                      {"op": "set", "key": "proj:k", "val": "v|with pipe", "field": None, "count": None},
                                      verbose=False)
        finally:
            aw.subprocess.run = real
        self.assertTrue(ok)
        self.assertEqual("GEMINI-REDIS-1", rid)
        argv = calls[0]
        self.assertTrue(argv[1].endswith(os.path.join("scripts", "fleet_agent.py")))
        self.assertEqual(["request", "set", "proj:k", "--tag", "gemini", "--project", "FLEET",
                          "--id", aw.request_id("gemini", ""), "--val", "v|with pipe"], argv[2:])

    def test_post_request_without_the_read_back_is_not_ok(self):
        class Done:
            stdout, stderr = "  append said: ok:true\n  NOT FOUND after append", ""
        real = aw.subprocess.run
        aw.subprocess.run = lambda *a, **k: Done()
        try:
            ok, why = aw.post_request("grok", {"project": "FLEET"},
                                      {"op": "get", "key": "proj:k", "val": None, "field": None, "count": None}, False)
        finally:
            aw.subprocess.run = real
        self.assertFalse(ok)
        self.assertIn("NOT FOUND", why)

    def test_the_named_agents_carry_the_flag_and_the_rules(self):
        for tag in ("gemini", "grok"):
            with self.subTest(tag=tag):
                cfg = aw.AGENTS[tag]
                self.assertTrue(cfg.get("redis_requests"))
                self.assertIn("REDIS-OP|op=xadd|key=conf:side:YYYYMMDD", cfg["doctrine"])
                self.assertIn("governed Redis request", aw.hands_note(tag, cfg))

    def test_a_credential_shaped_key_or_field_is_refused_before_anything_is_posted(self):
        # Copilot on #365: the key reaches the row's gist, the audit and the worker's logs verbatim.
        calls = []
        real = aw.subprocess.run
        aw.subprocess.run = lambda *a, **k: calls.append(a)
        try:
            for part, request in (
                ("key", {"op": "get", "key": "proj:AKIAIOSFODNN7EXAMPLE", "val": None, "field": None, "count": None}),
                ("field", {"op": "hset", "key": "proj:h", "val": "v", "field": "AKIAIOSFODNN7EXAMPLE", "count": None}),
            ):
                with self.subTest(part=part):
                    ok, why = aw.post_request("gemini", {"project": "FLEET"}, request, False)
                    self.assertFalse(ok)
                    self.assertIn("refused, nothing posted", why)
        finally:
            aw.subprocess.run = real
        self.assertEqual([], calls, "no subprocess, so no row and no log line")

    def test_the_hands_note_for_a_refused_request_never_quotes_the_key(self):
        # The refusal sentence is posted on the reply row as written; the key it refused must not ride it.
        request = {"op": "get", "key": "proj:AKIAIOSFODNN7EXAMPLE", "val": None, "field": None, "count": None}
        ok, why = aw.post_request("gemini", {"project": "FLEET"}, request, False)
        self.assertFalse(ok)
        note = aw.unconfirmed_note(request, why)
        self.assertNotIn("AKIA", note)
        self.assertIn("not confirmed as posted", note)
        self.assertNotIn("not posted", note.replace("not confirmed as posted", ""))

    def test_the_request_id_is_stable_per_source_ask_so_a_retry_cannot_write_twice(self):
        first = aw.request_id("gemini", "GROK-ASK-REDIS-20261011T0400Z")
        self.assertEqual(first, aw.request_id("gemini", "GROK-ASK-REDIS-20261011T0400Z"))
        self.assertNotEqual(first, aw.request_id("gemini", "GROK-ASK-REDIS-20261011T0401Z"))
        self.assertNotEqual(first, aw.request_id("grok", "GROK-ASK-REDIS-20261011T0400Z"))
        self.assertRegex(first, r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")      # bus_request's id grammar

        class Done:
            stdout, stderr = "  VERIFIED on the board: Row_ID=GEMINI-REDIS-x Source_Tag=gemini", ""
        argv = []
        real = aw.subprocess.run
        aw.subprocess.run = lambda a, **k: argv.append(a) or Done()
        try:
            aw.post_request("gemini", {"project": "FLEET"},
                            {"op": "set", "key": "proj:k", "val": "v", "field": None, "count": None},
                            False, answers="GROK-ASK-REDIS-20261011T0400Z")
        finally:
            aw.subprocess.run = real
        self.assertIn("--id", argv[0])
        self.assertEqual(first, argv[0][argv[0].index("--id") + 1])

    def test_a_missing_read_back_is_not_confirmed_never_absent(self):
        class Done:
            stdout, stderr = "  append said: ok:true\n  COULD NOT VERIFY", ""
        real = aw.subprocess.run
        aw.subprocess.run = lambda *a, **k: Done()
        try:
            ok, why = aw.post_request("grok", {"project": "FLEET"},
                                      {"op": "get", "key": "proj:k", "val": None, "field": None, "count": None}, False)
        finally:
            aw.subprocess.run = real
        self.assertFalse(ok)
        self.assertTrue(why.startswith("not confirmed"), why)

    def test_the_redis_line_is_named_as_the_one_exception_to_no_pipes(self):
        for tag in ("gemini", "grok"):
            self.assertIn("ONE\n  exception to the no-pipes rule", aw.AGENTS[tag]["doctrine"])

    def test_an_agent_without_the_flag_is_told_nothing_and_posts_nothing(self):
        cfg = aw.AGENTS["foundry"]
        self.assertFalse(cfg.get("redis_requests"))
        self.assertNotIn("REDIS-OP", cfg["doctrine"])
        self.assertNotIn("Redis", aw.hands_note("foundry", cfg))


class PassWindow(unittest.TestCase):
    """Drive the real pass loop with external I/O boundaries kept local."""

    NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def run_pass(self, rows, args, watermark, max_rows=1, post_fails=()):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(self.NOW.timestamp(), tz or timezone.utc)

        read_since = []
        posted = []
        with tempfile.TemporaryDirectory() as state_dir, \
                mock.patch.dict(os.environ, {"BLACKBOARD_STATE_DIR": state_dir}), \
                mock.patch.object(aw, "datetime", FrozenDateTime), \
                mock.patch.object(aw, "load_env", return_value={"BUS_URL": "local", "BUS_SECRET": "test"}), \
                mock.patch.object(aw, "read_since", side_effect=lambda env, since: (
                    read_since.append(since) or {"rows": rows, "total": len(rows), "filtered": len(rows)})), \
                mock.patch.object(aw, "call_agent", return_value=("synthetic answer", "test-route")), \
                mock.patch.object(aw, "claim_answer", return_value=True), \
                mock.patch.object(aw, "post_reply", side_effect=lambda *a, **kw: (
                    False if kw["answers"] in post_fails
                    else (posted.append(kw["answers"]) or True))), \
                mock.patch.object(aw, "log", return_value=None):
            aw.save_state("foundry", {"watermark": watermark, "answered_ids": []})
            self.assertEqual(0, aw.main(["--agent", "foundry", "--max", str(max_rows)] + args))
            saved = aw.load_state("foundry")
        return read_since, posted, saved

    def test_stale_watermark_is_age_capped_and_unprocessed_row_holds_cursor(self):
        watermark = "2026-10-07T12:54:43Z"
        old = row("claude-code-cli", "foundry", "BCB|v=1|id=OLD|phase=ASK|text=x",
                  ts="2026-10-07T13:00:00Z", rid="OLD")
        middle = row("claude-code-cli", "foundry", "BCB|v=1|id=MIDDLE|phase=ASK|text=x",
                     ts="2026-12-08T10:00:00Z", rid="MIDDLE")
        newest = row("claude-code-cli", "foundry", "BCB|v=1|id=NEWEST|phase=ASK|text=x",
                     ts="2026-12-08T11:00:00Z", rid="NEWEST")
        reads, posted, saved = self.run_pass([old, middle, newest], [], watermark)
        self.assertEqual(["2026-12-08T06:00:00Z"], reads)
        self.assertEqual(["NEWEST"], posted)
        self.assertEqual("2026-12-08T09:59:59Z", saved["watermark"],
                         "the pass must leave the older in-window row eligible")
        self.assertNotIn("OLD", saved["answered_ids"])

    def test_explicit_catch_up_ignores_advanced_watermark_and_keeps_backlog_eligible(self):
        # A normal age-capped pass may already have advanced beyond old rows.
        # Explicit catch-up must still expose those rows and rewind its cursor.
        watermark = "2026-12-08T11:30:00Z"
        old = row("claude-code-cli", "foundry", "BCB|v=1|id=OLD|phase=ASK|text=x",
                  ts="2026-10-07T13:00:00Z", rid="OLD")
        newest = row("claude-code-cli", "foundry", "BCB|v=1|id=NEWEST|phase=ASK|text=x",
                     ts="2026-12-08T11:00:00Z", rid="NEWEST")
        reads, posted, saved = self.run_pass([old, newest], ["--catch-up"], watermark)
        self.assertEqual(["1970-01-01T00:00:00Z"], reads)
        self.assertEqual(["NEWEST"], posted)
        self.assertEqual("2026-10-07T12:59:59Z", saved["watermark"],
                         "the cursor cannot jump past the unprocessed backlog row")
        self.assertNotIn("OLD", saved["answered_ids"])

    def test_a_post_that_is_not_confirmed_holds_the_cursor_even_after_a_newer_row_posted(self):
        """GEMINI, PR 521, FINDING 1 - and the exact repro it gave.

        Both rows fit under --max, so pending[limit:] is EMPTY. The newer row
        posts and advances the cursor; the older row's post is not confirmed
        and the loop breaks. A floor taken BEFORE the loop is None here, so the
        watermark went to 11:00:00Z and the 10:00:00Z row fell out of every
        later window - the very loss the floor exists to prevent.
        """
        older = row("claude-code-cli", "foundry", "BCB|v=1|id=OLDER|phase=ASK|text=x",
                    ts="2026-12-08T10:00:00Z", rid="OLDER")
        newer = row("claude-code-cli", "foundry", "BCB|v=1|id=NEWER|phase=ASK|text=x",
                    ts="2026-12-08T11:00:00Z", rid="NEWER")
        _reads, posted, saved = self.run_pass(
            [older, newer], [], "2026-12-08T09:00:00Z", max_rows=3, post_fails=("OLDER",))
        self.assertEqual(["NEWER"], posted, "the newer row is answered first and posts")
        self.assertNotIn("OLDER", saved["answered_ids"], "its post was never confirmed")
        self.assertEqual("2026-12-08T09:59:59Z", saved["watermark"],
                         "the cursor must stay below the row whose post was not confirmed")

    def test_an_explicit_since_hours_wider_than_the_age_cap_is_honoured(self):
        """GEMINI, PR 521, FINDING 2.

        --since-hours 12 asked the bus for twelve hours and then the local age
        filter threw away everything older than six, so the flag was a no-op
        above its default and an operator could not widen a pass at all.
        """
        old_row = row("claude-code-cli", "foundry", "BCB|v=1|id=EIGHT-HOURS|phase=ASK|text=x",
                      ts="2026-12-08T04:00:00Z", rid="EIGHT-HOURS")
        reads, posted, saved = self.run_pass(
            [old_row], ["--since-hours", "12"], "2026-12-07T00:00:00Z")
        self.assertEqual(["2026-12-08T00:00:00Z"], reads,
                         "twelve hours back, not clamped to six")
        self.assertEqual(["EIGHT-HOURS"], posted,
                         "a row inside the widened window is answered, not age-filtered")
        self.assertIn("EIGHT-HOURS", saved["answered_ids"])


class AReplyCanAnswerSeveralAsks(unittest.TestCase):
    """GEMINI, PR 521, FINDING 3. Fleet agents post answers=ID1;ID2."""

    def test_a_reply_naming_two_asks_is_a_receipt_for_both(self):
        ask1 = row("claude-code-cli", "gemini", "BCB|v=1|id=M-1|phase=ASK|text=q", rid="ask1")
        ask2 = row("claude-code-cli", "gemini", "BCB|v=1|id=M-2|phase=ASK|text=q", rid="ask2")
        both = row("gemini", "claude-code-cli;ALL",
                   "BCB|v=1|id=R-BOTH|phase=RESULT|answers=M-1;M-2|text=a",
                   ts="2026-09-19T12:05:00Z", rid="rboth")
        self.assertEqual({"M-1", "M-2"}, aw.answered_on_board([ask1, ask2, both], "gemini"),
                         "a multi-answer reply is a receipt for every id it names")
        self.assertEqual([], aw.select([ask1, ask2, both], set(), "gemini"),
                         "so neither ask is answered a second time")

    def test_an_id_the_reply_does_not_name_is_still_unanswered(self):
        """The positive control: tokenising must not become a mute button."""
        ask1 = row("claude-code-cli", "gemini", "BCB|v=1|id=M-3|phase=ASK|text=q", rid="ask3")
        ask2 = row("claude-code-cli", "gemini", "BCB|v=1|id=M-4|phase=ASK|text=q", rid="ask4")
        one = row("gemini", "claude-code-cli;ALL",
                  "BCB|v=1|id=R-ONE|phase=RESULT|answers=M-3;M-99|text=a",
                  ts="2026-09-19T12:05:00Z", rid="rone")
        self.assertEqual({"M-3"}, aw.answered_on_board([ask1, ask2, one], "gemini"))
        self.assertEqual(1, len(aw.select([ask1, ask2, one], set(), "gemini")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
