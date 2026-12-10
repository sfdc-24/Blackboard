#!/usr/bin/env python3
"""Handoff watch: every handoff is watched from BOTH ends, and no post counts until it is read back.

usage: python scripts/handoff_watch.py [--hours H] [--receiver NAME] [--sent-log PATH]
                                       [--rows-file JSON --at ISO]

THE GAP (Dec 9 2026)
    The Codex watchdog (codex_watch, a local tool outside this repo) checks one direction: that an
    ask sent TO Codex by a Claude instance gets an ACK and a RESULT. A finished result waiting on its
    RECEIVER is invisible to it, whoever the receiver is. That afternoon three finished items sat
    unread for 40 to 110 minutes while it reported nothing overdue:
        GROK-DONE-C6-HOUSE-20261209T175902Z                  Cursor's C-6, delivered by grok
        CODEX-RESULT-F1C-DECK-PATH-562AF35F-20261209T1846Z   Codex's F1c rebuild
        CODEX-RESULT-REVIEW-996-2752F9C5-20261209T1910Z      a review HOLD
    tests/fixtures/handoff_watch_dec9.json replays those rows (routing fields only, no text) and
    tests/test_handoff_watch.py holds this tool to them. The same replay, as of 19:45Z, also finds
    nine more results with no reply from their receiver, mostly review PASS verdicts that were taken
    straight to a release without a reply row. Under this rule those are misses too.

RULE 1, BOTH ENDS
    A row DELIVERS FINISHED WORK when its class or verdict is PASS, HOLD, DONE or REVIEW_RESULT, or
    its phase is RESULT or DONE and its class is not one of NOTE, STATUS, ACK, WORKING, TASK. Those
    five carry phase=RESULT on the real board without handing anything over: prompt logs and plans
    (NOTE), estimates, heartbeats and release guards (STATUS), receipts such as CLAUDE-RECEIVED-*
    (ACK), progress (WORKING), and grok's launch and usage notices (TASK; grok delivers with
    phase=DONE).

    Its RECEIVERS are the names in its to= (split on , and ;), lower-cased with aliases folded
    (codex = chatgpt-codex-desktop, gemini-vscode = gemini, cursor = grok, which posts for Cursor),
    minus the sender itself (a note to self), minus "all" (a broadcast has no one receiver who owes
    the reply), and minus the owner side, "owner" and "claude-mobile" (the owner's phone relay posts
    only when he speaks to it, so a clock on it is a clock on him, and this tool never pages him).
    A row whose receivers are all removed is out of scope.

    A receiver has ANSWERED when a row FROM that receiver (aliases folded), later than the handoff,
    names it in answers= (split on , and ;). An answer names an id when both are equal once their
    trailing -<yyyymmddTHHMM[SS]Z> stamps are stripped, so the full id, the id without its stamp and
    a re-stamped id all match, as codex_watch matches. Any phase is a reply: an ACK, a RESULT or a
    new ASK that acts on the work all show the receiver read it. A reply from anyone else does not
    count.
        reply within 15 minutes             fine
        no reply, older than 15 minutes     UNANSWERED  (exit 1), flagged to that receiver
        reply after 15 minutes              LATE        (printed; no exit 1, it has been picked up)

RULE 2, NO POST COUNTS UNTIL READ BACK
    A poster appends the exact id it wrote to a local sent-log (scripts/sent_log.py record_sent).
    With --sent-log, any logged id older than 5 minutes that is not on the board is MISSING (exit 1).
    Ids compare exactly: a row that differs only in letter case is a different row, and the line
    names it so the poster can see what was really written.

READ ONLY. No network writes and nothing is sent to anyone: each output line names the receiver,
and the caller routes it to that receiver. --rows-file and --at replay saved rows as of an instant.
Exit 0 = nothing unanswered or missing, 1 = something is, 2 = board unreadable.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from sent_log import read_sent  # noqa: E402

REPLY_MIN = 15
READBACK_MIN = 5
DEFAULT_HOURS = 3.0
FINISHED_PHASES = frozenset({"RESULT", "DONE"})
FINISHED_MARKS = frozenset({"PASS", "HOLD", "DONE", "REVIEW_RESULT"})
NOT_FINISHED_CLASSES = frozenset({"NOTE", "STATUS", "ACK", "WORKING", "TASK"})
BROADCAST = frozenset({"all"})
OWNER_SIDE = frozenset({"owner", "claude-mobile"})
ALIASES = {"codex": "chatgpt-codex-desktop", "gemini-vscode": "gemini", "cursor": "grok"}
STAMP = re.compile(r"-20[0-9]{6}T[0-9]{4,6}Z$")
FIELDS = ("id", "ts", "from", "to", "phase", "class", "answers", "verdict")


def fields(payload) -> dict:
    """BCB payload fields; the first occurrence of a key wins."""
    out = {}
    for part in str(payload or "").split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            out.setdefault(k.strip(), v.strip())
    return out


def parse_ts(value):
    """An aware datetime, or None when the cell is not an ISO instant."""
    text = str(value or "").strip()
    if len(text) < 19 or text[4] != "-":
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def canon(name) -> str:
    n = str(name or "").strip().lower()
    return ALIASES.get(n, n)


def split_names(value) -> list:
    return [p.strip() for p in re.split(r"[,;]", str(value or "")) if p.strip()]


def core(row_id) -> str:
    """The id with every trailing -<stamp> removed (some ids carry two)."""
    rid = str(row_id or "").strip()
    while True:
        cut = STAMP.sub("", rid)
        if cut == rid:
            return rid
        rid = cut


def delivers(row) -> bool:
    phase = str(row.get("phase") or "").upper()
    klass = str(row.get("class") or "").upper()
    verdict = str(row.get("verdict") or "").upper()
    if klass in FINISHED_MARKS or verdict in FINISHED_MARKS:
        return True
    return phase in FINISHED_PHASES and klass not in NOT_FINISHED_CLASSES


def receivers(row) -> list:
    sender = canon(row.get("from"))
    out = []
    for name in split_names(row.get("to")):
        who = canon(name)
        if who == sender or who in BROADCAST or who in OWNER_SIDE or who in out:
            continue
        out.append(who)
    return out


def names(reply, row_id) -> bool:
    want = core(row_id)
    return any(core(tok) == want for tok in split_names(reply.get("answers")))


def board_row(cells):
    """One sheet row as the watch's fields, or None when it has no usable timestamp."""
    cells = list(cells) + [""] * 6
    f = fields(cells[5])
    ts = parse_ts(cells[1])
    if ts is None:
        return None
    row = {k: f.get(k, "") for k in FIELDS}
    row["id"] = f.get("id") or str(cells[0] or "").strip()
    row["row_id"] = str(cells[0] or "").strip()
    row["from"] = f.get("from") or str(cells[2] or "").strip()
    row["to"] = f.get("to") if "to" in f else str(cells[3] or "").strip()
    row["ts"] = ts
    return row


def check_handoffs(rows, now, hours=DEFAULT_HOURS, receiver=None) -> list:
    """Every (handoff, receiver) in the window, with its state as of `now`."""
    rows = sorted((r for r in rows if r["ts"] <= now), key=lambda r: r["ts"])
    start = now - timedelta(hours=hours)
    want = canon(receiver) if receiver else None
    out = []
    for h in rows:
        if h["ts"] < start or not delivers(h):
            continue
        for who in receivers(h):
            if want and who != want:
                continue
            replies = [r for r in rows if r["ts"] > h["ts"]
                       and canon(r.get("from")) == who and names(r, h["id"])]
            age = (now - h["ts"]).total_seconds() / 60
            item = {"receiver": who, "id": h["id"], "ts": h["ts"], "age_min": age,
                    "reply_id": None, "lag_min": None}
            if replies:
                first = replies[0]
                item["reply_id"] = first["id"]
                item["lag_min"] = (first["ts"] - h["ts"]).total_seconds() / 60
                item["state"] = "ANSWERED" if item["lag_min"] <= REPLY_MIN else "LATE"
            else:
                item["state"] = "UNANSWERED" if age > REPLY_MIN else "WAITING"
            out.append(item)
    return out


def check_sent(sent, rows, now, hours=DEFAULT_HOURS) -> list:
    """Logged posts older than READBACK_MIN that the board does not hold, exact id."""
    start = now - timedelta(hours=hours)
    on_board = set()
    for r in rows:
        on_board.update(x for x in (r.get("id"), r.get("row_id")) if x)
    folded = {}
    for x in on_board:
        folded.setdefault(x.lower(), x)
    out = []
    for ts, rid in sent:
        if ts < start or ts > now or (now - ts).total_seconds() / 60 <= READBACK_MIN:
            continue
        if rid in on_board:
            continue
        out.append({"id": rid, "ts": ts, "age_min": (now - ts).total_seconds() / 60,
                    "case_twin": folded.get(rid.lower())})
    return out


def load_rows_file(path) -> list:
    """Saved rows: a JSON list (or {"rows": [...]}) of objects carrying FIELDS, ts as ISO text."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    items = data.get("rows") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("rows file holds no list of rows")
    out = []
    for item in items:
        ts = parse_ts(item.get("ts"))
        if ts is None:
            continue
        row = {k: str(item.get(k) or "") for k in FIELDS}
        row["row_id"] = str(item.get("row_id") or "")
        row["ts"] = ts
        out.append(row)
    return out


def read_board_rows(since):
    """Live board rows newer than `since`. Raises when the board cannot be read."""
    from bus import load_env, read_rows  # imported here so a replay never needs credentials
    obj = read_rows(load_env(), since=since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return [r for r in (board_row(c) for c in obj["rows"]) if r]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    ap.add_argument("--receiver")
    ap.add_argument("--sent-log")
    ap.add_argument("--rows-file", help="replay saved rows instead of reading the board")
    ap.add_argument("--at", help="evaluate as of this UTC instant (with --rows-file)")
    a = ap.parse_args(argv)
    now = parse_ts(a.at) if a.at else datetime.now(timezone.utc)
    if now is None:
        print("--at is not an ISO instant: %s" % a.at)
        return 2
    try:
        if a.rows_file:
            rows = load_rows_file(a.rows_file)
        else:
            rows = read_board_rows(now - timedelta(hours=a.hours, minutes=REPLY_MIN))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - any failure to read is "unreadable"
        print("BOARD UNREADABLE (%s): retry, do not read silence as an answer" % str(exc)[:160])
        return 2
    items = check_handoffs(rows, now, a.hours, a.receiver)
    sent = []
    if a.sent_log:
        # Codex HOLD on 290ff7cb: a named log that is missing or unreadable is not an empty log. Reading it as empty
        # passes with "0 posts logged" and hides any post that was never read back, so it fails closed instead.
        try:
            sent = read_sent(a.sent_log)
        except (OSError, UnicodeDecodeError) as exc:
            print("SENT LOG UNREADABLE (%s: %s): a log that cannot be read proves nothing; fix the path, do not "
                  "read it as empty" % (type(exc).__name__, a.sent_log))
            return 2
    missing = check_sent(sent, rows, now, a.hours) if a.sent_log else []
    unanswered = [i for i in items if i["state"] == "UNANSWERED"]
    late = [i for i in items if i["state"] == "LATE"]
    print("handoff_watch %s: %d handoffs in %.1f h, %d unanswered, %d late; %d posts logged, %d missing"
          % (now.strftime("%Y-%m-%dT%H:%MZ"), len(items), a.hours, len(unanswered), len(late),
             len(sent), len(missing)))
    for i in unanswered:
        print("  UNANSWERED %s %s %.0f min" % (i["receiver"], i["id"], i["age_min"]))
    for i in late:
        print("  LATE %s %s answered after %.0f min by %s" % (i["receiver"], i["id"], i["lag_min"],
                                                               i["reply_id"]))
    for m in missing:
        twin = (" (only a row differing in letter case is on the board: %s)" % m["case_twin"]
                if m["case_twin"] else "")
        print("  MISSING %s logged as sent %.0f min ago, not on the board%s" % (m["id"], m["age_min"], twin))
    if unanswered or missing:
        return 1
    print("OK: every handoff answered or still inside its 15 minutes, every logged post read back")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
