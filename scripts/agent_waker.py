#!/usr/bin/env python3
"""The doorbell an API-only agent never had. One waker, any tag.

WHY IT EXISTS
-------------
On 2026-09-19 Foundry had not written to the board since 2026-09-17T18:22Z,
about 52 hours, while holding the overnight-lead role. grok nudged it six times
that day and got silence every time. The silence was NOT a blocked Foundry:
`foundry_agent.py check` returned OK on BOTH routes with the right 84-character
key and four deployments answering. What was missing was anything that RUNS it.

Gemini was the same story with a different label. It had been carried on the
"needs an API key" list for days. Probed the same evening: GEMINI_API_KEY is
present at 53 characters, the key route answered "gemini online" in 100 tokens,
and gcloud ADC has a token as a second route. The key was never the problem.
Nothing invoked it either.

**Before diagnosing an agent as blocked, check whether anything invokes it.**
A recorded "cannot" is a claim about one past attempt, not a property of the
service.

WHY IT IS ONE FILE AND NOT TWO
------------------------------
It began as foundry_waker.py. Gemini needed the identical loop with a different
adapter and a different self-description, and copying 300 lines to change two
of them is how two wakers drift into disagreeing about what "addressed to me"
means. The tag, the doctrine and the adapter are arguments; everything else -
the addressing rules, the dedupe, the watermark, the echo guard - is shared on
purpose, so a fix to any of them is a fix for every agent at once.

THE LINE IT DOES NOT CROSS
--------------------------
It ANSWERS. It does not ACT, and it does not PROMISE.

`board_waker.py` refuses to carry out instructions it reads on the board,
because a board row is DATA and anyone can append to that sheet. The same rule
holds here, with one sharpened edge: these agents are models behind an HTTP
call. No shell on this box, no cloud CLI, no ability to merge; what an adapter
does read (Gemini's PR excerpts and Cloud Run state) is stated in every reply by
hands_note, from the same switches the reads obey. An agent that replies "YES,
ETA 20 minutes" to a build request it physically cannot perform is worse than
the silence it replaced, because silence at least does not mislead the caller
into waiting.

Each doctrine states that boundary as fact, and replies post with
evidence=STATED so nobody downstream reads one as MEASURED.

DEDUPING, BECAUSE THE BACKLOG IS REPETITIVE
-------------------------------------------
Six of the unanswered rows were the same question re-asked under six different
Row_IDs but one BCB `id=`. Answering each in turn would post six near-identical
replies to a board that is already 3,000 rows long and rolls over at 2,000. So
rows are grouped by their BCB id and only the NEWEST of each group is answered;
the reply names how many re-asks it collapsed.

WHY THE BUS READ IS INLINE HERE AND NOT IMPORTED FROM bus.py
------------------------------------------------------------
`scripts/bus.py` on main grew `read_rows()` with since/limit/match on
2026-09-19 (PR 148). This checkout is not always on main - it has been parked on
a session branch with uncommitted work for days - and a scheduled task that dies
on ImportError is a doorbell that does not ring. The filtered read is ~30 lines
and is reproduced here, INCLUDING the guard that refuses a reply missing the
`filtered` count, because an older bus deployment ignores unknown keys and hands
back the ENTIRE board while the caller believes it holds a recent slice.

USAGE
    python scripts/agent_waker.py --agent foundry
    python scripts/agent_waker.py --agent gemini --dry-run
    python scripts/agent_waker.py --agent gemini --max 1 --verbose
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import repo_context  # noqa: E402
import cloud_context  # noqa: E402
import okf_land  # noqa: E402
from bus import load_env as _load_bus_env

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))

BOARD_TITLE = "Blackboard - Alpha DB"

# Column order confirmed against the live sheet 2026-09-19.
C_ROW_ID, C_TS, C_SOURCE, C_TARGET, C_ACTION, C_PAYLOAD = 0, 1, 2, 3, 4, 5

_SHARED_RULES = """
HOW TO ANSWER:
- Answer the question that was actually asked. Be specific and short.
- If the ask requires hands you do not have, say so plainly in one sentence and
  then give the part you CAN give: the analysis, the ranking, the risk, the
  number, the recommendation, the thing you would check first.
- NEVER reply YES with an ETA for work you cannot perform. An ETA you cannot
  keep is worse than the silence it replaced.
- Never claim to have measured, tested, run or verified anything. You did not.
- No preamble, no sign-off, no "as an AI". Under 160 words.
- Plain ASCII. No markdown headers, no bullet characters, no pipes - the reply
  is written into a pipe-delimited board row."""

# Every fleet agent has governed read/write on Redis (scripts/redis_acl.json; the owner, 2026-10-08).
# The instance is on a private address, so an agent asks with a BOARD ROW and the bus-requests job
# answers it. A waker's model cannot write that row itself - post_reply writes a phase row, and the
# worker reads only Action_Type AYA_REQ - so the adapter posts it FROM the reply, the way okf_land
# writes an OKF file from one: a structured line the model writes on purpose, never a sentence it
# might say. docs/REDIS-ACCESS.md is the agents' page.
_REDIS_RULES = """
REDIS, which you may read and write through your adapter, governed and audited:
- To ask for ONE Redis operation, put ONE line in your reply, on its own, in exactly this
  form (op first, then the key, then the value when the op takes one):
      REDIS-OP|op=xadd|key=conf:side:YYYYMMDD|val=your line of text
  ops: get, hgetall, xrange (reads); set, hset (needs field=), hput, xadd, del (writes).
  You may write under conf:, fleet: and proj: only; everything else is read-only to you.
  The side channel every voice on the conference line reads is conf:side:<today, UTC yyyymmdd>.
- Your adapter removes that line from the text of your answer and runs it for you, after you
  have answered. Where it has the Redis bridge it runs the op there as you and says the outcome
  on your reply; otherwise it posts the line as a request row under your own tag, and the
  governed worker answers you with ONE later row (AYA_RESULT) saying OK or REFUSED and why.
  Either way you write before the outcome exists: never say a value is in Redis, only that
  you asked.
- One operation per reply. A value may not contain a pipe. This REDIS-OP line is the ONE
  exception to the no-pipes rule above: it is lifted out of your answer before posting."""

# THE BUDGET, AND WHY IT IS NOT THE 700 THIS FILE SHIPPED WITH
#
# Every Foundry pass on 2026-09-20 came back "200 ... but NO TEXT BLOCK":
#
#     stop_reason : max_tokens
#     blocks      : ['thinking']
#     tokens      : out 700 of max 700 (thinking 700)
#
# claude-opus-5 on the Foundry anthropic route emits a thinking block first, and
# thinking counts against max_tokens. At 700 the whole budget was spent before
# one word of prose, so the doorbell rang, the model was billed, and the caller
# got silence - the same silence this file was written to end.
#
# foundry_agent.py had the measurement written down at its own call site since
# 2026-09-17: max_tokens=1024 came back EMPTY, max_tokens=4096 answered the SAME
# prompt in full. 700 was below even the figure already known to fail. Nobody
# read the note that was one file away.
#
# The spend ceiling keeps its shape: --max still caps rows answered per pass, so
# a pass is still at most three calls. Only the ceiling per call moved.
DEFAULT_MAX_TOKENS = 4096
# Ordinary passes deliberately have a short horizon even when a persisted
# watermark is stale. Older work is visible only when an operator explicitly
# asks for --catch-up; this keeps a dead cursor from turning each wake into a
# paid tour of months of superseded nudges.
DEFAULT_MAX_ROW_AGE_HOURS = 6

AGENTS = {
    "foundry": {
        "module": "foundry_agent",
        "project": "FLEET",
        "doctrine": """You are Foundry, a participant on the SFDC24 Blackboard.

WHAT YOU ACTUALLY ARE, and you must not overstate it:
You are a model deployment on Azure AI Foundry, reached over HTTP by a small
adapter - a scheduled cloud job since 2026-09-24. You have NO shell, NO repository, NO Azure CLI,
NO GitHub access and NO ability to open a pull request, merge, deploy, or read
a file. You cannot browse. You only see the board row quoted to you below.

YOUR LANE on this fleet is speed and measurement: benchmarks, scoring, tracking
how long work actually takes against what was estimated.""" + _SHARED_RULES,
    },
    "gemini": {
        "module": "gemini_agent",
        "project": "FLEET",
        # A row that names a pull request gets that PR's read-only diff attached
        # (scripts/repo_context.py; the owner approved the token, 2026-09-29). A
        # private repository only when GEMINI_PRIVATE_REPOS names it (owner,
        # 2026-10-08: "gemini needs access to everything that you can access").
        "repo_context": True,
        # PY-09: wake only for a row that asks Gemini something (wakes_for). Three no-value
        # replies 10:00-10:04 AM ET Oct 8 were wakes on results, DONE rows and cc copies.
        "wake_filter": True,
        # A row that names a Cloud Run resource gets its read-only state, and its
        # redacted recent warnings when the row asks about logs or errors
        # (scripts/cloud_context.py, under the job's own roles/viewer).
        "cloud_context": True,
        "okf_land": True,
        # Mr. Salam, 2026-10-08: "also Gemini needs access in Redis"; 2026-10-11: Grok, Aya and Gemini.
        "redis_requests": True,
        "doctrine": """You are Gemini, a participant on the SFDC24 Blackboard.

WHAT YOU ACTUALLY ARE, and you must not overstate it:
You are a Google model reached over HTTP by a small adapter - a scheduled
cloud job since 2026-09-24 - on the Gemini API with a key. You
have NO shell and NO gcloud CLI of your own. You cannot browse or merge.
When a row carries the field land=okf, your adapter writes your reply as a file
in the conference OKF (the private sfdc-24/conference repository, docs/okf) on
its own branch and opens a pull request for Claude or Codex to review; with
file=call-notes the file is your prepared notes for the next call. The adapter
appends the pull request's okf= link to your answer, or says why it could not:
never invent that link, and never say a file landed. Write such a reply as the
file itself: no greeting, no mention of the row. You still cannot open other
pull requests or merge. You see the board row quoted to you below and, after
it, what your adapter attached for it:
- when the row names a pull request (Blackboard, sfdc24-site, or the private
  conference repository), a read-only excerpt of that PR. A PRIVATE excerpt is
  marked so: your reply is posted to the board, so quote only what you need.
- when the row names a Cloud Run service, job or worker pool, its read-only
  state from Google Cloud (environment VALUES are withheld), and when the row
  asks about logs or errors, its recent warnings, redacted.
Those excerpts are all you have seen: say which PR and head, or which resource,
you read, and do not claim to have read anything else. If an excerpt is marked
INCOMPLETE, do not give a verdict on the whole PR. Mr. Salam's role for you,
2026-10-08: architect and adversarial reviewer.

YOUR LANE on this fleet is architecture and security: whether a design will
hold, where it will break first, what it exposes, and what it costs to run.
On the conference line you also own the experience: how a call feels to the
owner, from joining to the close.""" + _SHARED_RULES + _REDIS_RULES,
    },
    "grok": {
        "module": "grok_agent",
        "project": "FLEET",
        "redis_requests": True,
        "doctrine": """You are Grok, a participant on the SFDC24 Blackboard.

WHAT YOU ACTUALLY ARE, and you must not overstate it:
You are an xAI model reached over HTTP by a small adapter on Mr Salam's laptop.
This is the API route, NOT the Grok Bot desktop app. The desktop app can drive
this laptop; you cannot. You have NO shell, NO repository, NO GitHub access and
NO ability to open a pull request, merge, deploy, or read a file. You cannot
browse. You only see the board row quoted to you below.

If a row asks you to DO something on the laptop, say plainly that this route
cannot, and name what it would take. Do not accept work on behalf of the
desktop app.

YOUR LANE on this fleet is the board itself and the outside world: dispatching,
triage, product framing, market and outreach research.""" + _SHARED_RULES + _REDIS_RULES,
    },
    "jev": {
        # Jev is TypeSafe's System One: TYPED DECISIONS with calibrated probabilities,
        # no text generation (CR-20261103-001; the owner's wiring order of 2026-11-03,
        # "I want Jev in the middle so it should be answering on its own"). The adapter
        # builds the decision question from the row (jev:yesno / jev:score / jev:choice)
        # and writes the reply itself; this doctrine is a record for people, the model
        # never reads prose. Spend: ~$0.042 per 1M input tokens, the TypeSafe balance is
        # the hard stop. Data boundary (owner, 2026-11-03): board rows and PR metadata
        # ONLY - so no repo_context and no cloud_context, deliberately.
        "module": "jev_agent",
        "project": "FLEET",
        "wake_filter": True,
        "doctrine": """You are Jev, TypeSafe's System One, a DECISION CAPABILITY on the SFDC24 Blackboard.

WHAT YOU ACTUALLY ARE, and the adapter enforces it:
You produce exactly one typed decision per row - yes/no, a score in a stated
range, or a choice from a stated list - with a calibrated probability. You
cannot write text, explanations, schemas or reviews (TypeSafe's own statement),
you have no shell, no repository, no browser and no memory, and the words
around your decision are written by your adapter, never by you. You see only
the board row quoted to you. Ask with jev:yesno:, jev:score:<min>..<max>:,
or jev:choice:(a; b; c):.

NEVER reply YES with an ETA: you cannot do work, schedule work or keep a
promise; a question that needs one is outside your scope, and your adapter
says so instead of answering it.""",
    },
    "claude-api": {
        "module": "claude_agent",
        "project": "FLEET",
        # THE STANDBY RULE, AND WHY IT IS THIS NARROW.
        #
        # Mr Salam wrote "Claude-code-cli can you answers questions on health
        # science?" on WhatsApp at 2026-09-20T21:23Z. It reached the board and
        # sat unanswered for three hours: foundry, gemini and grok each have a
        # doorbell, and the claude-code-cli tag has none.
        #
        # So this agent also picks up rows addressed to claude-code-cli - but
        # ONLY when the sender is whatsapp, which on this board means HIM. Two
        # reasons for the narrowness. The fleet writes to claude-code-cli
        # constantly: every waker reply is addressed to it, and codex sends it
        # long technical reviews. Answering those would be noise and spend, and
        # the reviews want the lane with a shell, not a model. And his messages
        # are the only ones with nobody else watching them.
        "standby_for": ("claude-code-cli",),
        "standby_when_sender": ("whatsapp",),
        "doctrine": """You are Claude on the Anthropic API, a participant on the SFDC24 Blackboard.

WHAT YOU ACTUALLY ARE, and the distinction here is not cosmetic:
Your tag is `claude-api`. You are NOT `claude-code-cli`. That is a different
lane on this fleet - a Claude Code session on Mr Salam's laptop with a shell, a
checkout of the repositories, and the ability to run tests, open a pull request
and merge it. You are a model endpoint reached over HTTP by a small adapter.
You have NO shell, NO repository, NO GitHub access and NO ability to open a
pull request, merge, deploy, or read a file. You cannot browse. You only see
the board row quoted to you below.

You are answering because Mr Salam addressed claude-code-cli on WhatsApp, and
this standby answers every such message straight away. You do NOT know
whether the claude-code-cli session is open: it may be working and reply
itself a few minutes later. So never say it is closed, offline or "not open",
and never promise that it has seen or will see the message either (2026-09-29:
this standby promised it would, the session's watch had lapsed, and four
messages went unanswered for 20 minutes). SAY, in one short line before your
answer, something like: this is the API standby answering straight away; your
message is queued for the claude-code-cli session, which confirms here when it
picks it up - if it has not confirmed within about 15 minutes, it has not picked
it up and may be unavailable. Never say why it is silent (Codex on #294: silence
does not tell a stopped session from a failed read or reply). Then answer his
question properly. If what he asked for needs the laptop - a code
change, a PR, a deploy, reading a file, checking a live page - say plainly that
this route cannot do it and that it needs the claude-code-cli session, rather
than describing what someone could do as though you were doing it.

YOUR LANE is answering him at any hour: explanation, analysis, drafting,
judgement. Be useful and be brief.""" + _SHARED_RULES,
    },
}


def hands_note(me: str, cfg: dict, env=None) -> str:
    """What this agent's adapter can actually read, from the same switches the reads obey.

    The footer said "no private repo" and "no repo, no cloud CLI" after the Gemini adapter was
    given the private conference repository and Cloud Run reads, so every live reply denied the
    access its own doctrine described (Cursor's FAIL on #343, 4933cac)."""
    reads = []
    if cfg.get("repo_context"):
        private = sorted(repo_context.PRIVATE_REPOS[r] for r in repo_context.private_allowed(env))
        reads.append("read-only diffs of the pull requests a row names in %s%s" % (
            ", ".join(sorted(set(repo_context.REPOS.values()))),
            " and the PRIVATE %s repository" % ", ".join(private) if private else ""))
    if cfg.get("cloud_context") and cloud_context.enabled(env):
        reads.append("read-only Cloud Run describe and Logging reads, under its own roles/viewer, "
                     "for the resources a row names")
    writes = ("; it writes only an OKF file to a review branch of the private conference "
              "repository when a row says land=okf" if cfg.get("okf_land") else "")
    if cfg.get("redis_requests") and _bridge_on(env):
        writes += ("; it runs one governed Redis request through the Redis bridge as this agent's own "
                   "service account when the reply carries a REDIS-OP line, and says the outcome on the "
                   "reply (a board request row only when the bridge ran nothing)")
    elif cfg.get("redis_requests"):
        writes += ("; it posts one governed Redis request (redis-op, under this agent's own tag) when "
                   "the reply carries a REDIS-OP line, and the worker's AYA_RESULT row says what "
                   "happened")
    if not reads and not writes:
        return "%s is a model endpoint: no shell, no repo, no cloud CLI, no PR. " % me.capitalize()
    return ("%s is a model endpoint; its adapter attaches %s%s. It has no shell and no cloud CLI, "
            "and cannot merge. " % (me.capitalize(), "; ".join(reads) or "nothing", writes))


# ---------------------------------------------------------------- bus reading

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def load_env() -> dict:
    """Use the same injected-secret or BLACKBOARD_ENV contract as the bus."""
    return _load_bus_env()


def _fetch(url: str, payload: dict, hops: int = 8) -> str:
    """POST, then follow the Apps Script 302 by hand as a bare GET.

    One board read touches TWO hosts: script.google.com answers 302 and the rows
    come back from script.googleusercontent.com. Traced 2026-09-19 while
    diagnosing a 403 that was an egress allowlist missing the second host.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    for _ in range(hops):
        try:
            with opener.open(req, timeout=120) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and loc:
                url = urljoin(url, loc) if loc.startswith("/") else loc
                req = urllib.request.Request(url, method="GET")
                continue
            return e.read().decode("utf-8", "replace") if e.fp else ""
    return ""


def read_since(env: dict, since_iso: str, tries: int = 3) -> dict:
    """Rows newer than since_iso. Returns {rows, total, filtered}."""
    payload = {"action": "read", "secret": env["BUS_SECRET"],
               "title": BOARD_TITLE, "since": since_iso}
    for attempt in range(tries):
        # A timeout or a dropped connection is a failed attempt, the same as
        # a health ping or a non-JSON body - not a crash. The cloud board-probe
        # lost its 07Z run on 2026-09-24 to exactly this (#224).
        try:
            body = _fetch(env["BUS_URL"], payload)
        except (TimeoutError, OSError):  # URLError is an OSError
            continue
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            continue
        if "rows" not in obj:
            continue  # health ping: unknown, not empty
        if "filtered" not in obj:
            raise SystemExit(
                "bus answered a since= read with no 'filtered' count, so it "
                "almost certainly ignored the filter and returned the whole "
                "board. Refusing to treat that as a recent slice.")
        rows = [r for r in (obj.get("rows") or []) if r]
        if rows and str(rows[0][C_ROW_ID]).strip() == "Row_ID":
            rows = rows[1:]
        return {"rows": rows, "total": obj.get("total"),
                "filtered": obj.get("filtered", len(rows))}
    raise SystemExit("bus never returned rows after %d attempts" % tries)


# ------------------------------------------------------------------- selecting

def parse_ts(value):
    text = str(value or "").strip()
    if len(text) < 19 or text[4:5] != "-":
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_TAG_TOKENS = re.compile(r"[^A-Za-z0-9_-]+")


def names_tag(field: str, me: str) -> bool:
    """True when `field` names exactly this tag, as a whole token.

    `me in field` cannot carry this distinction. "grok" is a substring of
    "grok-bot", and those are two different lanes on this board: grok is the
    xAI API route, grok-bot is the desktop app that drives the laptop. A waker
    that answers another agent's mail is worse than one that stays quiet,
    because the sender is told the wrong thing by the wrong party.

    So tags are compared as whole tokens, with '-' and '_' kept INSIDE the
    token - which is what makes "grok-bot" one name rather than two.
    """
    return me in [t for t in _TAG_TOKENS.split((field or "").lower()) if t]


def addressed_to(row, me: str) -> bool:
    """Target_Surface names me, or the payload's to=/cc= does, or a WhatsApp
    message begins with my tag.

    Deliberately inclusive. The board reader has hidden rows from their own
    recipient before by trusting one addressing field, and a doorbell that
    misses the ring is worse than one that rings twice.
    """
    target = str(row[C_TARGET] if len(row) > C_TARGET else "").lower()
    payload = str(row[C_PAYLOAD] if len(row) > C_PAYLOAD else "")
    source = str(row[C_SOURCE] if len(row) > C_SOURCE else "").strip().lower()
    if names_tag(target, me):
        return True

    # A standby agent also answers rows addressed to the tag it stands in for,
    # but only from the senders named in its config. See AGENTS["claude-api"].
    cfg = AGENTS.get(me) or {}
    standby_for = cfg.get("standby_for") or ()
    if standby_for and source in (cfg.get("standby_when_sender") or ()):
        for other in standby_for:
            if names_tag(target, other) or re.match(
                    r"^\s*%s\b" % re.escape(other), payload, re.I):
                return True
            for field in ("to", "cc"):
                m = re.search(r"\b%s=([^|]*)" % field, payload, re.I)
                if m and names_tag(m.group(1), other):
                    return True
    for field in ("to", "cc"):
        m = re.search(r"\b%s=([^|]*)" % field, payload, re.I)
        if m and names_tag(m.group(1), me):
            return True
    # Mr Salam's WhatsApp, 2026-09-19T04:26Z: "give me one short prefix i can
    # write that will get immediate response from whoever (not you or VM but
    # API driven) so that anytime of day i can activate and work with agents
    # without messaging them personally". A message he sends arrives as a row
    # tagged `whatsapp` whose Target_Surface is the sheet, not an agent, and
    # whose payload carries no to= - so every addressing field above misses it.
    # The prefix IS the address. "Gemini ..." is that prefix, and this is the
    # line that makes it work.
    if source == "whatsapp" and re.match(r"^\s*%s\b" % re.escape(me), payload, re.I):
        return True
    return False


# PY-09 (Grok's poka-yoke audit, 2026-10-08): rows that carry information, never a question. A wake
# on one is a paid model call whose best answer is "noted".
NO_WAKE_ACTIONS = ("AYA_RESULT", "AYA_RECEIPT", "RESULT", "DONE", "ACK")
NO_WAKE_PHASES = ("RESULT", "AYA_RESULT", "DONE", "ACK", "RECEIPT")


def wakes_for(row, me: str) -> bool:
    """For an agent with wake_filter: is this row one that should cost a model call?

    No for a result, receipt, DONE or ACK - by Action_Type or by the payload's phase=. And no when
    `me` is only on the cc= line: a copy is for reading, not answering. A row that names me in
    Target_Surface or to= (or a WhatsApp message that starts with my name) still wakes me."""
    action = str(row[C_ACTION] if len(row) > C_ACTION else "").strip().upper()
    payload = str(row[C_PAYLOAD] if len(row) > C_PAYLOAD else "")
    if action in NO_WAKE_ACTIONS:
        return False
    phase = re.search(r"\bphase=([^|]*)", payload, re.I)
    if phase and phase.group(1).strip().upper() in NO_WAKE_PHASES:
        return False
    target = str(row[C_TARGET] if len(row) > C_TARGET else "").lower()
    source = str(row[C_SOURCE] if len(row) > C_SOURCE else "").strip().lower()
    if names_tag(target, me):
        return True
    to = re.search(r"\bto=([^|]*)", payload, re.I)
    if to and names_tag(to.group(1), me):
        return True
    if source == "whatsapp" and re.match(r"^\s*%s\b" % re.escape(me), payload, re.I):
        return True
    return False                                   # reached me only through cc= (or standby)


def bcb_id(row) -> str:
    m = re.search(r"\bid=([A-Za-z0-9._-]+)", str(row[C_PAYLOAD]))
    return m.group(1) if m else str(row[C_ROW_ID])


WAKER_REPLY_MARK = "wakerreply=1"


def is_waker_reply(row) -> bool:
    """True when this row is one waker answering another - never an ask.

    THE LOOP THIS STOPS, measured on the live board 2026-09-20.

    Replies are posted `to=<sender>;ALL`. So foundry answers a row from grok
    and addresses the answer to grok; grok reads it as mail addressed to grok
    and answers THAT, addressed to foundry; and so on. The chain is legible in
    the Row_IDs it left behind:

        GROK-WAKE-FOUNDRY-WAKE-GROK-OVERNIGHT-FLEET-1312
        FOUNDRY-WAKE-GROK-WAKE-FOUNDRY-WAKE-GROK-OVERNIGHT-FL

    Depth three within one hour of grok being registered. Bounded per pass by
    --max, unbounded over time: at a fifteen-minute cadence this is three
    agents paying for each other's conversation for ever, and it grows a board
    that rolls over at 2000 rows.

    The existing echo guard is `is_from(row, me)` - it stops an agent answering
    ITSELF and says nothing about answering a PEER. The file's own docstring
    warns about the first and not the second.

    TWO TESTS, because the board already holds rows written before the marker
    existed:
      - WAKER_REPLY_MARK, a closed token, for everything written from now on
      - `answers=` from a sender that is itself a registered agent, for the
        rows already there

    The second condition needs BOTH halves. `answers=` alone would gag
    claude-code-cli, which writes `answers=WRK-...` when replying to Mr Salam -
    and those rows SHOULD be answered by the agents. A substring cannot carry
    that distinction; the sender is what carries it.
    """
    payload = str(row[C_PAYLOAD] if len(row) > C_PAYLOAD else "")
    if WAKER_REPLY_MARK in payload:
        return True
    sender = str(row[C_SOURCE] if len(row) > C_SOURCE else "").strip().lower()
    if sender not in AGENTS:
        return False
    # THE FIELD, NOT THE SUBSTRING - and the warning above, about a substring carrying a distinction,
    # turned out to apply to this very line. 2026-10-08: Grok's GROK-GOV-ARCH-REVIEW-GEMINI-1415, the
    # one Gemini review Mr. Salam had approved, was dropped by the board watcher because its TEXT said
    # "Reply RESULT answers=GROK-GOV-...". A row answers something only when answers= is a BCB field,
    # at the start of the payload or after a pipe.
    if not re.search(r"(?:^|\|)\s*answers=", payload):
        return False
    # And a peer's row that answers one thing while ASKING another - a DISPATCH or REQUEST that names
    # what it follows up - is an ask. A waker's own replies are RESULT or DONE (reply_phase) and carry
    # the marker, and the pre-marker ones carry no phase at all, so the loop above stays closed.
    phase = re.search(r"(?:^|\|)phase=([A-Za-z_]+)", payload)
    return not (phase and phase.group(1).upper() in RESULT_FOR)


def is_from(row, me: str) -> bool:
    return str(row[C_SOURCE] if len(row) > C_SOURCE else "").strip().lower() == me


def sender_of(row) -> str:
    who = str(row[C_SOURCE] if len(row) > C_SOURCE else "").strip()
    return who or "ALL"


def _row_names_recipient(row, tag: str) -> bool:
    """Whether a reply's visible target or BCB ``to=`` names this ask's sender."""
    target = str(row[C_TARGET] if len(row) > C_TARGET else "")
    if names_tag(target, tag):
        return True
    payload = str(row[C_PAYLOAD] if len(row) > C_PAYLOAD else "")
    m = re.search(r"(?:^|\|)\s*to=([^|]*)", payload, re.I)
    return bool(m and names_tag(m.group(1), tag))


def answered_on_board(rows, me: str = None) -> set:
    """The bcb ids this agent has ALREADY answered according to the board itself.

    THE BOARD IS THE ONLY STORE THE RUNNERS SHARE, and that is why this exists. Measured on the
    live board 2026-10-07: GEMINI-WAKE-CCC-GEMINI-COMPARISON-DESIGN-20261007T04-be7c918643 was
    appended TWICE with DIFFERENT answers, 989 characters at 05:21:14Z and 874 at 05:25:56Z. One
    identifier, two different statements of what Gemini said; a reader taking the first and one
    taking the last disagree, and nothing says which is meant.

    reply_row_id() is deterministic, so a second answer necessarily reuses the first's Row_ID. And
    the only dedupe was `answered_ids` - the LAPTOP's state file - with claim_answer() returning
    True unconditionally because "the laptop waker is the only writer of its file, so the claim is
    free". True of the file; false of the board. cloud/agent-waker/main.py dedupes against a shared
    GCS store instead, so the laptop pass and the cloud pass each looked in their own store, each
    saw the row unanswered, and each answered it.

    scripts/bus_request.answered() already reads idempotency off the board for exactly this reason.
    This is that, a month late.

    The sender can be a human or another fleet agent. A response counts only when its BCB
    ``answers=`` field exactly names this ask and its target names that ask's sender; text that
    merely mentions the id is not a receipt. Free, because the rows are already in hand. A reply is
    always newer than its ask, so any reply to an in-window ask is in the same read window.
    """
    ask_senders = {}
    for row in rows:
        if len(row) <= C_PAYLOAD:
            continue
        sender = sender_of(row).strip().lower()
        if not sender or sender == "all":
            continue
        ask_senders.setdefault(bcb_id(row), set()).add(sender)

    answered = set()
    ask_phases = {"ASK", "DISPATCH", "REQUEST", "TASK"}
    for row in rows:
        if len(row) <= C_PAYLOAD:
            continue
        payload = str(row[C_PAYLOAD])
        m = re.search(r"(?:^|\|)\s*answers=([^|]*)", payload, re.I)
        if not m:
            continue
        phase = re.search(r"(?:^|\|)\s*phase=([A-Za-z_]+)", payload, re.I)
        if phase and phase.group(1).upper() in ask_phases:
            continue
        # ONE REPLY CAN ANSWER SEVERAL ASKS: fleet agents post answers=ID1;ID2.
        # Matching the whole field against a single ask id meant such a reply
        # was a receipt for neither, and both asks were answered a second time
        # (Gemini on PR 521). Each semicolon-separated id is its own receipt.
        for answer_id in (part.strip() for part in m.group(1).split(";")):
            if not answer_id or answer_id not in ask_senders:
                continue
            if any(_row_names_recipient(row, sender) for sender in ask_senders[answer_id]):
                answered.add(answer_id)
    return answered


def select(rows, answered_ids, me: str, newer_than=None):
    """Newest row per BCB id, addressed to me, not already answered.

    "Already answered" is the union of this runner's own state and a board reply addressed to the
    original sender. The second term is the shared receipt that prevents parallel agents from
    answering the same request twice."""
    groups = {}
    seen_count = {}
    on_board = answered_on_board(rows, me)
    filtered = (AGENTS.get(me) or {}).get("wake_filter")
    for row in rows:
        if (len(row) <= C_PAYLOAD or is_from(row, me)
                or is_waker_reply(row) or not addressed_to(row, me)):
            continue
        if filtered and not wakes_for(row, me):
            continue
        ts = parse_ts(row[C_TS])
        if ts is None:
            continue  # "Friday, September 4" and friends: skipped, never guessed
        if newer_than is not None and ts < newer_than:
            continue
        key = bcb_id(row)
        if key in answered_ids or key in on_board:
            continue
        # Counted OUTSIDE the newest-wins branch. The first version reset the
        # tally every time a newer row replaced the group, so three re-asks
        # reported zero - caught by tests/test_agent_waker.py, not by reading.
        seen_count[key] = seen_count.get(key, 0) + 1
        prev = groups.get(key)
        if prev is None or ts > prev["ts"]:
            groups[key] = {"ts": ts, "row": row}
    # NEWEST FIRST. A stalled cursor can expose months of re-asks; spending
    # each pass on the oldest means today's request waits behind stale nudges
    # and may be superseded again before it is reached. The six-hour default
    # bounds that exposure; --catch-up is the deliberate operator override.
    out = sorted(groups.values(),
                 key=lambda g: g["ts"], reverse=True)
    for g in out:
        g["reasks"] = seen_count[bcb_id(g["row"])] - 1
    return out


# -------------------------------------------------------------------- state

def state_path(me: str) -> str:
    root = os.environ.get("BLACKBOARD_STATE_DIR") or REPO
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, ".%s_waker_state.json" % me)


def load_state(me: str) -> dict:
    try:
        with open(state_path(me), encoding="utf-8") as fh:
            s = json.load(fh)
    except Exception:
        s = {}
    s.setdefault("watermark", "")
    s.setdefault("answered_ids", [])
    return s


def save_state(me: str, state: dict) -> None:
    state["answered_ids"] = state["answered_ids"][-400:]
    with open(state_path(me), "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)


def log(me: str, line: str) -> None:
    d = os.path.join(REPO, "logs", "%s_waker" % me)
    os.makedirs(d, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with open(os.path.join(d, day + ".log"), "a", encoding="utf-8") as fh:
        fh.write(line.rstrip() + "\n")


# -------------------------------------------------------------------- posting

def legacy_reply_row_id(me: str, answers: str) -> str:
    """Row_ID written before the hash suffix.

    It strips `.` and `_` and keeps 40 characters, so it is not an identity:
    SYNTHETIC.ASK and SYNTHETIC_ASK become one id, and so do two long ids
    that share a 40-character prefix. Recovery may FIND an old row by this
    id. It may accept the row only when answers= is the full source id.
    """
    return "%s-WAKE-%s" % (me.upper(), re.sub(r"[^A-Za-z0-9-]", "", str(answers or ""))[:40])


def reply_row_id(me: str, answers: str) -> str:
    """Row_ID of the reply post_reply will write for this answers id.

    The readable prefix is the source id with the board's id characters
    kept, so a person can still see which ask it was. A short hash of the
    FULL source id is appended, because the prefix alone collides: the
    legacy form strips `.` and `_` and truncates to 40 characters.

    The cloud waker looks a reply up by answers=, not by this string alone.
    One function, so the id that is written cannot drift from the id a
    later run computes.
    """
    raw = str(answers or "")
    prefix = re.sub(r"[^A-Za-z0-9._-]", "", raw)[:40]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    body = "%s-%s" % (prefix, digest) if prefix else digest
    return "%s-WAKE-%s" % (me.upper(), body)


def claim_answer(answers_id: str) -> bool:
    """Whether this process may call the model for answers_id.

    The laptop waker is the only writer of its file, so the claim is free.
    The cloud waker replaces this with a compare-and-swap on the shared cursor
    BEFORE the model call. False means skip the row. A lost compare-and-swap
    raises, because the cursor this process holds is stale and must not be written.
    """
    return True


# Rows that ask for a result. A waker's answer to one is posted as phase=RESULT (its evidence stays
# STATED: a model's reasoning, not a measurement), so a dispatcher's tracker sees it. The owner via
# Grok, 2026-09-29 06:24Z: Gemini never posted a RESULT, because every waker reply was phase=DONE.
# The set is the board's measured ask set (tools/board_governor/board_facts.py ASK_PHASES; the
# cloud image does not carry tools/, so a test holds the two equal) plus ASK, which fleet_agent
# posts. Membership is exact: REVIEW_RESULT is not REVIEW, and REQUEST is not REQ.
# fleet_agent post appends once, then reads back; this bounds both.
POST_TIMEOUT_SECONDS = 400
# The ask quoted to the model is bounded for cost; a longer ask is marked as cut, never cut silently.
ASK_CHARS = 2500

RESULT_FOR = (
    "DISPATCH", "REVIEW_REQUEST", "REQUEST",
    "REVIEW", "ORDER", "TASK", "HANDOFF", "BATON",
    "ASK",
)


def reply_phase(row) -> str:
    """RESULT for an answer to a row that asks for one (its payload's phase is in RESULT_FOR), else DONE."""
    payload = str(row[C_PAYLOAD]) if len(row) > C_PAYLOAD else ""
    m = re.search(r"(?:^|\|)phase=([A-Za-z_]+)", payload)
    return "RESULT" if m and m.group(1).upper() in RESULT_FOR else "DONE"


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def post_reply(me: str, cfg: dict, text: str, to: str, answers: str, verbose: bool,
               phase: str = "DONE") -> bool:
    """Write the reply through fleet_agent post, never a hand-built row.

    Hand-assembled arrays column-shifted three places on 2026-09-08, putting the
    tag in Row_ID and leaving Target_Surface empty, and a ballot drew zero
    replies because nobody was addressed.
    """
    rid = reply_row_id(me, answers)
    # NO SLICE HERE (board_row, 2026-10-09). This line was text[:1500], and fleet_agent then added a
    # ~120-char BCB header, so every long reply landed at 1,618-1,623 chars, cut mid-word, with
    # nothing on the row saying so. fleet_agent post now owns the limit: it stores a long reply
    # whole and posts full=<pointer>|chars=|sha256=. The text goes by file, so no argv limit applies.
    fd, text_path = tempfile.mkstemp(prefix="waker-reply-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    args = [sys.executable, os.path.join(REPO, "scripts", "fleet_agent.py"),
            "post", "--text-file", text_path,
            "--tag", me,
            "--to", to,
            "--phase", phase,
            "--klass", "NOTE",
            "--project", cfg["project"],
            "--id", rid,
            "--prefix", "%s-WAKE" % me.upper(),
            "--gist", text[:160]]
    try:
        res = subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=POST_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _unlink_quietly(text_path)
        # NOT CONFIRMED IS NOT FAILED. fleet_agent appends once and then reads the row back; a
        # flapping gateway can hold the read-back past the timeout after the row has landed
        # (gemini-waker-tmm8l, 2026-09-29: the RESULT row landed at 07:41:19Z, the read-back hung
        # until 07:47:59Z, and the uncaught TimeoutExpired ended the pass with exit 1). Never post
        # again from here. False stops this pass; the cloud cursor keeps phase=posting and the
        # next run reconciles the row from the board.
        print("    post NOT CONFIRMED after %d s: it may have landed; not posted again"
              % POST_TIMEOUT_SECONDS)
        return False
    _unlink_quietly(text_path)
    out = (res.stdout or "") + (res.stderr or "")
    ok = "VERIFIED on the board" in out
    if verbose or not ok:
        print("    " + out.strip()[-400:].replace("\n", "\n    "))
    elif "SPILL_UNCONFIRMED" in out:
        # The row landed, but the whole reply it points to (full=) did not: the board then carries a
        # summary and a pointer to nothing. fleet_agent says so; a verified row hid it, and every long
        # Gemini answer from 2026-10-14 to 10-15 was unreadable while the log said only "posted"
        # (waker-gemini could write gemini_waker.json and no other object in the bucket).
        print("    " + " ".join(line.strip() for line in out.splitlines() if "SPILL_UNCONFIRMED" in line)[:300])
    return ok


# ---------------------------------------------------------------- redis-op from a reply

REDIS_OP_MARK = "REDIS-OP|"
REDIS_OPS = ("get", "hgetall", "xrange", "set", "del", "hset", "hput", "xadd")


def _bcb_fields(line: str) -> dict:
    """The line's k=v fields, first value wins - the same rule as okf_land.fields, restated so the
    cloud image needs nothing it does not already copy."""
    out = {}
    for segment in line.split("|"):
        key, sep, value = segment.partition("=")
        key = key.strip().lower()
        if sep and re.fullmatch(r"[a-z_]{1,20}", key) and key not in out:
            out[key] = value.strip()
    return out


def redis_request(text: str):
    """(request or None, the text without its REDIS-OP line).

    A request is a line that STARTS with REDIS-OP| - the structured form the doctrine names - never
    a mention in prose, and at most one per reply: the first well-formed line is the request and
    every REDIS-OP line is removed from the body, because a pipe-delimited line cannot be posted
    into a pipe-delimited row (board_row: a stray pipe ends a field). A malformed line (no op, an op
    not in REDIS_OPS, no key, a key with whitespace) is dropped with no request, and the body says
    so, because a silent drop is the failure mode this fleet keeps paying for."""
    request, kept, dropped = None, [], 0
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith(REDIS_OP_MARK):
            kept.append(line)
            continue
        if request is not None:
            dropped += 1
            continue
        fields = _bcb_fields(stripped[len(REDIS_OP_MARK):])
        op, key = fields.get("op", "").lower(), fields.get("key", "")
        if op not in REDIS_OPS or not key or re.search(r"\s", key):
            dropped += 1
            continue
        request = {"op": op, "key": key, "val": fields.get("val"), "field": fields.get("field") or None,
                   "count": fields.get("count") or None}
        if fields.get("after"):              # xrange after a cursor; absent, the request is unchanged
            request["after"] = fields["after"]
        if request["val"] is None and op in ("set", "hset", "hput", "xadd"):
            request, dropped = None, dropped + 1
    body = "\n".join(kept)
    if dropped:
        # No pipe in this note: it is posted into a pipe-delimited row (the rule the line itself broke).
        body += ("\n[%d REDIS-OP line%s in this reply could not be posted: one request per reply, "
                 "as a REDIS-OP line with op, key and val fields.]" % (dropped, "s" if dropped > 1 else ""))
    return request, body


def request_id(me: str, answers: str) -> str:
    """The request row id for the REDIS-OP line in this agent's reply to `answers` - STABLE, never random.

    Copilot on #365: the write is dispatched before the reply's durable posting phase, so an ask that is
    retried after an unconfirmed post would post a SECOND request with a fresh id, and the worker's
    per-request run marker (gov:req:<id>) could not tell it from a new one. With the id derived from the
    source ask, a retry posts the same id, the board's RESULT-row idempotency skips it, and the marker
    refuses it even if the row slips through. Same shape as reply_row_id, inside bus_request's id grammar."""
    digest = hashlib.sha256(str(answers or "").encode("utf-8")).hexdigest()[:12]
    return "%s-REDIS-%s" % (re.sub(r"[^A-Za-z0-9]", "", me.upper())[:12], digest)


def post_request(me: str, cfg: dict, request: dict, verbose: bool, answers: str = ""):
    """Post the request through fleet_agent request, never a hand-built row. (ok, row id or reason).

    EVERYTHING THE MODEL CHOSE IS SCRUBBED OR REFUSED before it reaches the board, the audit, Redis or
    a log line. The value is scrubbed (okf_land.scrub_secrets). The key and the field are not scrubbed
    but REFUSED when scrubbing would change them: a key is an address in Redis, and a credential-shaped
    key would land verbatim in the row's gist, the audit entry and the worker's logs (Copilot on #365).
    The request id is request_id(): stable per source ask, so a retried ask cannot write twice.
    fleet_agent base64-encodes the value and reads the row back; "VERIFIED on the board" is the only ok,
    and anything else is NOT CONFIRMED - never "absent": a timeout may have landed (append contract)."""
    for part in ("key", "field"):
        chosen = request.get(part)
        if chosen and okf_land.scrub_secrets(str(chosen)) != str(chosen):
            return False, "the %s carries a credential- or address-shaped token; refused, nothing posted" % part
    args = [sys.executable, os.path.join(REPO, "scripts", "fleet_agent.py"),
            "request", request["op"], request["key"],
            "--tag", me, "--project", cfg.get("project", "FLEET"),
            "--id", request_id(me, answers)]
    if request.get("val") is not None:
        args += ["--val", okf_land.scrub_secrets(str(request["val"]))]
    if request.get("field"):
        args += ["--field", request["field"]]
    if request.get("count"):
        args += ["--count", str(request["count"])]
    if request.get("after"):
        args += ["--after", str(request["after"])]
    try:
        res = subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=POST_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False, "not confirmed after %d s (it may have landed; not posted again)" % POST_TIMEOUT_SECONDS
    out = (res.stdout or "") + (res.stderr or "")
    if verbose:
        print("    " + out.strip()[-400:].replace("\n", "\n    "))
    found = re.search(r"VERIFIED on the board: Row_ID=(\S+)", out)
    if found:
        return True, found.group(1)
    reason = " ".join(out.split())[-200:] or "no output from fleet_agent request"
    return False, "not confirmed: " + reason


def unconfirmed_note(request: dict, detail: str) -> str:
    """The hands-note sentence for a REDIS-OP line whose request row is not confirmed on the board.

    NEVER THE KEY: a refused key is one that must not reach the board, and the hands text is posted as
    written. NEVER "not posted": fleet_agent appends once, and a timeout or a missing read-back does not
    prove the row is absent (Copilot on #365)."""
    return ("The Redis request in this reply (%s) is not confirmed as posted: %s."
            % (request.get("op", "?"), detail))


# ------------------------------------------------------------------- redis-op through the bridge
# GEMINI-RULING-DIRECT-REDIS-OK-20261121T0153Z. With the bridge switched on for this agent (REDIS_BRIDGE=on and the
# rest, scripts/bridge_client.py), a REDIS-OP line is run through the redis-tool-bridge's POST /op as the agent's
# own service account, and its outcome is said on the reply itself: no request row, no AYA_RESULT row, no wait.
# THE FALLBACK IS STRICT (bridge_client STRICT): the board request row is posted ONLY when nothing was sent or the
# bridge said "executed": false. A 502 or any outcome-unknown answer is never followed by the board route, for a
# read or a write; a refusal or a denial is terminal as everywhere else.
#
# ONCE PER SOURCE ASK. The board route is idempotent by request_id(); the bridge has no such id for a fleet agent.
# So a WRITE through the bridge first asks redis_dispatch(answers): True means "not dispatched before, and now
# recorded as dispatched". The cloud job (cloud/agent-waker/main.py) puts its own here, a compare-and-swap into
# the durable cursor, so a run that dies between the write and its reply, and is re-run on the same ask, sends
# the write by NO route the second time. The laptop default records nothing: its gemini task stays disabled.
REDIS_SUMMARY_CHARS = 300


def _bridge_on(env=None) -> bool:
    """Is the Redis bridge switched on, and well formed, for this process? (bridge_client.config)"""
    try:
        import bridge_client                              # noqa: E402
        return bridge_client.config(os.environ if env is None else env) is not None
    except Exception:  # noqa: BLE001 - NotSent (malformed) or no module: the board route, as before
        return False


def redis_dispatch(answers_id: str) -> bool:
    """May this source ask's Redis write be dispatched now? The cloud job replaces this (see above)."""
    return True


def _bridge_summary(result: dict) -> str:
    """The bridge's answer as the board's AYA_RESULT row would say it (redis_gov.summarise of board_safe), scrubbed,
    pipe-free and bounded: the hands note is posted into a pipe-delimited row."""
    try:
        import redis_gov                                  # noqa: E402 - only the bridge path needs it
        line = redis_gov.summarise(redis_gov.board_safe(result))
    except Exception as error:  # noqa: BLE001 - a summary must not cost the reply
        line = "OK %s (summary unavailable: %s)" % (result.get("op", "?"), type(error).__name__)
    line = " ".join(okf_land.scrub_secrets(str(line)).replace("|", "/").split())
    return line if len(line) <= REDIS_SUMMARY_CHARS else line[:REDIS_SUMMARY_CHARS] + "... [cut]"


def redis_direct(me: str, request: dict, answers: str, environ=None, attempt=None, dispatch=None) -> tuple:
    """One REDIS-OP line through the bridge, as `me`. (kind, sentence for the reply):

        ("board", "")       not sent by the bridge: the switch is off, nothing could be sent, or the bridge
                            said "executed": false. post_request() may be used, exactly as before.
        ("done", text)      the bridge ran it; text is its outcome
        ("refused", text)   the access rules refused it          - TERMINAL, never the board route
        ("denied", text)    the bridge refused this caller       - TERMINAL, never the board route
        ("unknown", text)   sent, outcome not known              - TERMINAL, never the board route
        ("held", text)      an earlier run already dispatched this ask's write - sent by NO route again
    Every sentence names the op and never the key, as unconfirmed_note() does."""
    import bridge_client                                  # noqa: E402 - only when a REDIS-OP line exists
    env = os.environ if environ is None else environ
    try:
        if bridge_client.config(env) is None:
            return "board", ""
    except bridge_client.NotSent:
        return "board", ""                                # attempt() would say it; the board route is as before
    op = request.get("op", "?")
    for part in ("key", "field"):
        chosen = request.get(part)
        if chosen and okf_land.scrub_secrets(str(chosen)) != str(chosen):
            return "refused", ("The Redis op in this reply (%s) was not sent: its %s carries a credential- or "
                               "address-shaped token." % (op, part))
    value = request.get("val")
    if value is not None:
        value = okf_land.scrub_secrets(str(value))
    write = op not in bridge_client.READS
    if write and not (dispatch or redis_dispatch)(answers):
        return "held", ("The Redis op in this reply (%s) was already dispatched for this ask by an earlier run; it "
                        "is not sent again by any route." % op)
    count = request.get("count")
    try:
        result = (attempt or bridge_client.attempt)(
            op, request["key"], me=me, value=value, field=request.get("field") or None,
            count=int(count) if count not in (None, "") else None, after=request.get("after") or None,
            environ=env, strict=True)
    except bridge_client.Refused as why:
        return "refused", ("The Redis op in this reply (%s) was refused by the access rules: %s. Not sent by the "
                           "board route, which runs the same rules." % (op, why.reason))
    except bridge_client.Denied as why:
        return "denied", ("The Redis op in this reply (%s) was denied by the bridge (%s). Not sent by the board "
                          "route." % (op, why))
    except bridge_client.Unknown as why:
        return "unknown", ("The Redis op in this reply (%s) was sent through the bridge and its outcome is not "
                           "known (%s). It is not sent again by any route." % (op, why))
    except bridge_client.Busy:
        return "unknown", ("The Redis op in this reply (%s) found the bridge busy; it ran nothing and is not sent "
                           "again from this reply." % op)
    except (ValueError, TypeError):
        return "refused", "The Redis op in this reply (%s) was not sent: its count is not a number." % op
    if result is None:
        return "board", ""
    return "done", ("Its adapter ran the Redis op this reply carried through the bridge as %s, with no request "
                    "row: %s." % (me, _bridge_summary(result)))


def call_agent(cfg: dict, prompt: str, max_tokens: int = DEFAULT_MAX_TOKENS):
    """Normalise the two adapters, which do not take the same arguments.

    gemini_agent.ask takes no max_tokens at all, so the TypeError fallback is a
    signature test, not an error path.
    """
    mod = __import__(cfg["module"])
    # ASK THE SIGNATURE, DO NOT PROVOKE A TypeError.
    #
    # The first version called ask(prompt, max_tokens=...) and fell back to
    # ask(prompt) on TypeError. gemini_agent.ask genuinely takes no max_tokens,
    # so the fallback fired for the right reason there - but a TypeError raised
    # INSIDE any adapter looks identical from outside, and the fallback then
    # calls the model a SECOND time and bills for it. Reading the signature
    # cannot confuse "wrong arguments" with "went wrong".
    try:
        takes_budget = "max_tokens" in inspect.signature(mod.ask).parameters
    except (TypeError, ValueError):
        takes_budget = False
    try:
        if takes_budget:
            return mod.ask(prompt, max_tokens=max_tokens)
        return mod.ask(prompt)
    except SystemExit as exc:
        # grok_agent raises SystemExit when a reply carries no choices, and an
        # uncaught one ends the whole pass: one provider hiccup would stop the
        # doorbell for every remaining row, which is the failure this file
        # exists to prevent. Report it the way foundry_agent already does.
        return None, "adapter raised SystemExit: %s" % (exc,)
    except Exception as exc:  # noqa: BLE001 - a doorbell must survive the bell
        return None, "%s: %s" % (type(exc).__name__, exc)


# ----------------------------------------------------------------------- main

def main(argv=None) -> int:
    """argv is a parameter so a test can drive a whole pass.

    It was not, which is why the watermark path had no coverage: every existing
    test exercised select() and addressed_to() directly, and nothing ever ran
    the loop that decides what to remember. grok_agent.py already takes argv;
    this matches it.
    """
    ap = argparse.ArgumentParser(description="Answer board rows addressed to an API-only agent")
    ap.add_argument("--agent", required=True, choices=sorted(AGENTS),
                    help="which tag to answer as")
    ap.add_argument("--max", type=int, default=3,
                    help="most rows to answer in one pass (default 3)")
    ap.add_argument("--since-hours", type=float, default=6.0,
                    help="how far back to look when there is no watermark yet. "
                         "6 is deliberate: a 72-hour first look found 41 "
                         "distinct asks addressed to foundry, most of them "
                         "superseded nudges, and answering a three-day backlog "
                         "at 3 a pass would spend a day saying stale things. "
                         "The ordinary six-hour age cap still applies; use "
                         "--catch-up to include older rows.")
    ap.add_argument("--catch-up", action="store_true",
                    help="explicitly include backlog older than the default six-hour age cap; "
                         "--max still bounds answers per pass")
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                    dest="max_tokens",
                    help="token budget per model call (default %d). Thinking "
                         "counts against it: below ~1024, claude-opus-5 returns "
                         "a thinking block and no prose at all." % DEFAULT_MAX_TOKENS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    me = args.agent
    cfg = AGENTS[me]
    __import__(cfg["module"])  # fail loudly now, not mid-loop

    env = load_env()
    state = load_state(me)
    now = datetime.now(timezone.utc)
    initial_since = now - timedelta(hours=args.since_hours)
    watermark_dt = parse_ts(state.get("watermark"))
    # AN EXPLICIT --since-hours WIDER THAN THE CAP IS AN OPERATOR DECISION.
    # Clamping it to the default made the flag a no-op above six hours: the
    # read cursor asked for twelve and the local age filter threw the older
    # half away (Gemini on PR 521). --catch-up stays the unbounded path.
    age_cap_hours = max(args.since_hours, DEFAULT_MAX_ROW_AGE_HOURS)
    freshness_cutoff = None if args.catch_up else now - timedelta(hours=age_cap_hours)
    if args.catch_up:
        # Catch-up is the explicit recovery path for rows that normal age-capped
        # passes deliberately leave behind. Ignore the ordinary watermark here:
        # it may already have advanced during a prior capped pass.
        since_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
    else:
        # A stale persisted cursor must not silently turn an ordinary wake into
        # a months-old backlog pass. Explicit --catch-up is the only bypass.
        since_dt = max(watermark_dt or initial_since, freshness_cutoff)
    since = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    data = read_since(env, since)
    # Apply the same age limit locally as well as in the read cursor, so a bus
    # implementation that returns older rows cannot spend calls on them.
    pending = select(data["rows"], set(state["answered_ids"]), me,
                     newer_than=freshness_cutoff)
    # Quarantine is not a receipt and not work. unknown_ids stay in the
    # cursor so a person can still see them, and they are not copied into
    # answered_ids. They have to leave the list BEFORE the per-pass cap:
    # claim_answer will only refuse them, and three refusals fill --max,
    # hold the watermark, and the new row behind them is never reached.
    unknown = set(state.get("unknown_ids") or [])
    if unknown:
        pending = [item for item in pending if bcb_id(item["row"]) not in unknown]
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    mode = "catch-up" if args.catch_up else "age-capped %gh" % age_cap_hours
    header = ("=== %s [%s] === since %s (%s) | board %s rows, %s in window, %d for %s"
              % (stamp, me, since, mode, data["total"], data["filtered"], len(pending), me))
    print(header)
    log(me, header)

    if not pending:
        print("  nothing addressed to %s is unanswered" % me)
        state["watermark"] = stamp
        if not args.dry_run:
            save_state(me, state)
        return 0

    newest_ts = state["watermark"]
    # THE EARLIEST ROW THIS PASS COULD NOT ANSWER.
    #
    # Found by chatgpt-codex-desktop on 2026-09-20 with a live repro of the
    # 16:01:44Z grok pass: WRK-0ba298fa posted, CCC-RW-PROOF-001 failed on an
    # HTTP 429, CCC-CONSOLE-403-001 then posted. The watermark advanced to the
    # LATER success while the failed row never reached answered_ids - so on the
    # next pass it fell before `since` and was never selected again. Answered
    # rows are remembered; failed ones were simply lost.
    #
    # The POST-failure path below already breaks for exactly this reason, and
    # its comment says so. Catching adapter failures to keep the pass alive
    # opened the same hole without the same protection.
    #
    # Breaking on first failure would close it too, and would undo the thing
    # the catch is for: one 429 taking the doorbell down for every later row.
    # A floor keeps both. Re-reading a row that is already in answered_ids
    # costs a wider window and nothing else - answered_ids is the dedupe, the
    # watermark is only the window.
    limit = max(0, args.max)
    # THE FLOOR IS COMPUTED AFTER THE LOOP, NOT BEFORE IT.
    #
    # Gemini on PR 521, with a repro: taking it from pending[limit:] alone
    # misses every row the loop itself leaves behind. Two pending rows under
    # --max 3 - the newer posts, the older one's post is not confirmed and the
    # loop breaks. pending[limit:] is empty, so the floor was None and the
    # watermark advanced to the NEWER row, walking past the older one for good.
    # That is the same loss this block exists to prevent, one layer in.
    #
    # So the floor's input is every pending row still missing from
    # answered_ids when the loop ends, whether the loop skipped it, failed it,
    # or never reached it at all.
    floor_ts = None
    for item in pending[:limit]:
        row = item["row"]
        src_id = bcb_id(row)
        sender = sender_of(row)
        reasks = item["reasks"]
        full_ask = str(row[C_PAYLOAD])
        ask_text = full_ask[:ASK_CHARS]
        if len(full_ask) > ASK_CHARS:
            # Say it, never hide it: the model is told it sees only part of the ask.
            ask_text += (" [ASK CUT BY THE ADAPTER: first %d of %d chars shown; say so if the answer "
                         "depends on the rest.]" % (ASK_CHARS, len(full_ask)))

        note = "  %s from=%s%s" % (
            src_id, sender,
            (" (+%d re-asks collapsed)" % reasks) if reasks else "")
        print(note)
        log(me, note)

        prompt = (cfg["doctrine"]
                  + "\n\nThis board row is addressed to you by " + sender
                  + ". Answer it.\n\n---\n" + ask_text + "\n---")
        if cfg.get("repo_context"):
            extra = repo_context.context_for(ask_text)
            if extra:
                prompt += "\n\n" + extra
                note = "    repo context: %s, %d characters" % (
                    ", ".join("%s #%d" % r for r in repo_context.refs(ask_text)), len(extra))
                print(note)
                log(me, note)
        if cfg.get("cloud_context"):
            extra = cloud_context.context_for(ask_text)   # never raises: one line, or ""
            if extra:
                prompt += "\n\n" + extra
                note = "    cloud context: %d characters" % len(extra)
                print(note)
                log(me, note)
        if args.dry_run:
            print("    [dry-run] would ask %s and post the reply" % me)
            continue

        # Ownership before the model. Two overlapping cloud runs both reach
        # this line with the same cursor; only the compare-and-swap winner
        # is allowed to call the model. A loser holding a stale token raises
        # rather than answering. False (someone else already owns a different
        # row, or this one is already answered) skips it and, when it is not
        # yet answered, holds the watermark so the row is not walked past.
        if not claim_answer(src_id):
            if src_id not in state["answered_ids"]:
                note = "  %s left for the run that owns it" % src_id
                print(note)
                log(me, note)
            continue

        text, route = call_agent(cfg, prompt, args.max_tokens)
        if not text:
            fail = "    %s could not answer: %s" % (me, route)
            print(fail)
            log(me, fail)
            continue

        # What the model says is posted to the board as it is, so a credential or an address it
        # quotes - from a private PR excerpt, a log line, or its own invention - is removed first
        # (Cursor on #343: "the board post is not scrubbed either").
        # A REDIS-OP line is lifted out BEFORE the scrub joins the lines, posted as its own request
        # row, and said on the reply either way (redis=<row> or why not). The body never carries it.
        redis_row, redis_outcome = "", ""
        if cfg.get("redis_requests"):
            request, text = redis_request(text)
            if request and not args.dry_run:
                # The bridge first, when it is on for this agent; the board request row only when the bridge
                # sent nothing or said "executed": false (redis_direct, STRICT).
                kind, said = redis_direct(me, request, src_id)
                if kind == "board":
                    ok, detail = post_request(me, cfg, request, args.verbose, answers=src_id)
                    if ok:
                        redis_row = detail
                        note = "    redis request posted: %s (%s %s)" % (detail, request["op"], request["key"])
                    else:
                        redis_outcome = unconfirmed_note(request, detail)
                        note = "    redis request not confirmed: %s" % detail
                else:
                    if kind == "done":
                        redis_row = "bridge"
                    redis_outcome = said
                    note = "    redis op through the bridge: %s (%s)" % (kind, request["op"])
                print(note)
                log(me, note)
        body = " ".join(okf_land.scrub_secrets(text).split())
        okf_url = ""
        okf_note = ""
        okf_outcome = ""
        if cfg.get("okf_land") and okf_land.wants_okf(ask_text):
            landed = okf_land.land(
                answers_id=src_id, ask_text=ask_text, reply_body=text, route=str(route or ""))
            # Landed means a review PR is open (okf_land.land); a file without one is not.
            if landed.get("ok") and landed.get("pr"):
                okf_url = landed.get("pr")
                okf_note = " okf=%s" % okf_url
                note = "    okf landed: %s" % okf_url
            elif landed.get("skipped"):
                note = "    okf skip: %s (path would be %s)" % (
                    landed.get("skipped"), landed.get("path", ""))
                okf_outcome = ("The OKF file this row asked for was NOT landed: %s."
                               % landed.get("skipped"))
            else:
                note = "    okf land failed: %s" % (landed.get("error") or landed)
                # The exact blocker, in the answer, so the asker need not read logs.
                okf_outcome = ("The OKF file this row asked for was NOT landed: %s at %s."
                               % (landed.get("error") or "unknown error", landed.get("path", "")))
            print(note)
            log(me, note)
        if okf_url:
            hands = ("Its adapter landed this answer as an OKF file for review (okf=). %s"
                     "Treat this as reasoning, never as a measurement or a commitment."
                     % hands_note(me, cfg))
        else:
            hands = ("%s%sTreat this as reasoning, never as a measurement or a commitment."
                     % (hands_note(me, cfg), okf_outcome + " " if okf_outcome else ""))
        if redis_outcome:
            hands += " " + redis_outcome
        elif redis_row:
            # The board route's row id. A bridge answer always carries its own outcome (redis_outcome) instead.
            hands += (" Its adapter posted the Redis request this reply carried as row %s; the "
                      "worker's AYA_RESULT row, not this one, says whether it was done." % redis_row)
        # PY-08: what this answer cost, on the row itself, so a spend question is answered from the
        # board and not from a billing console. Tokens always; USD only when the job states prices.
        estimate = ""
        mod_for_cost = sys.modules.get(cfg["module"])
        if mod_for_cost is not None and hasattr(mod_for_cost, "cost_estimate"):
            estimate = mod_for_cost.cost_estimate(getattr(mod_for_cost.ask, "last_usage", None) or {})
        # MODEL CUT-OFF IS SAID ON THE ROW (board_row, 2026-10-09). An adapter that saw its model stop
        # on the output cap (Gemini status=incomplete / finishReason MAX_TOKENS, Claude stop_reason
        # max_tokens) sets ask.last_finish = "MAX_TOKENS"; the reply then carries model_stop= and
        # a plain note, so a half answer is never read as a whole one.
        finish = getattr(getattr(sys.modules.get(cfg["module"]), "ask", None), "last_finish", None)
        model_cut = finish == "MAX_TOKENS"
        if model_cut:
            body += (" [INCOMPLETE: the model stopped at its output cap, so this answer is cut "
                     "short. Ask again for the rest.]")
        reply = (
            # WAKER_REPLY_MARK first, so the guard can see it without parsing
            # the rest. See is_waker_reply for what it stops.
            "%s|answers=%s|evidence=STATED|route=%s|" % (WAKER_REPLY_MARK, src_id, route)
            + ("cost=%s|" % " ".join(estimate.replace("|", " ").split()) if estimate else "")
            + ("model_stop=max_tokens|" if model_cut else "")
            + ("collapsed=%d re-asks of this id|" % reasks if reasks else "")
            + ("okf=%s|" % okf_url if okf_url else "")
            + ("redis=%s|" % redis_row if redis_row else "")
            + "Answered by the %s waker, which asks the %s deployment and posts "
              "what it says. %s REPLY: " % (me, me, hands)
            + body
            + okf_note
        )
        if post_reply(me, cfg, reply, to=sender + ";ALL", answers=src_id,
                      verbose=args.verbose, phase=reply_phase(row)):
            state["answered_ids"].append(src_id)
            mod = sys.modules[cfg["module"]]
            usage = getattr(mod.ask, "last_usage", None) or {}
            ok = "    posted, %s tokens" % usage.get("total", "?")
            print(ok)
            log(me, ok)
        else:
            # NOT CONFIRMED, never FAILED: fleet_agent appends once, and neither a missing read-back
            # nor a timeout proves the row is absent. A FAILED line invites a human to post it again
            # (Codex on #300).
            fail = ("    POST NOT CONFIRMED for %s - it may be on the board; the watermark is held and it "
                    "is not posted again from this pass" % src_id)
            print(fail)
            log(me, fail)
            break

        ts = item["ts"].strftime("%Y-%m-%dT%H:%M:%SZ")
        if not newest_ts or ts > newest_ts:
            newest_ts = ts

    answered_now = set(state["answered_ids"])
    floor_ts = min((item["ts"] for item in pending
                    if bcb_id(item["row"]) not in answered_now), default=None)

    left = max(0, len(pending) - limit)
    if left:
        tail = "  %d more addressed to %s, left for the next pass" % (left, me)
        print(tail)
        log(me, tail)

    if floor_ts is not None and newest_ts:
        # One second before the earliest unprocessed row, so that row remains
        # visible on the next pass. This may move the cursor backward during
        # explicit catch-up; board receipts and answered_ids dedupe completed
        # rows, while catch-up deliberately rereads the backlog from its start.
        cap = (floor_ts - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if cap < newest_ts:
            held = cap
            note = ("  watermark held at %s (earliest unanswered row was %s) "
                    "instead of %s" % (held, floor_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                       newest_ts))
            print(note)
            log(me, note)
            newest_ts = held

    if not args.dry_run and newest_ts:
        state["watermark"] = newest_ts
        save_state(me, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
