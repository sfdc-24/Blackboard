#!/usr/bin/env python3
"""The local sent-log: one line per board post that a poster reports as sent. Stdlib only.

WHY (fleet rule, Dec 9 2026: a post counts only once it has been read back from the board)
    A poster that says "sent" has only seen its own request go out. The board is the record, so a post
    counts once a reader finds its id there. This file is the poster's side of that check: the poster
    appends the EXACT id it wrote (never a retyped copy) and the time, and scripts/handoff_watch.py
    --sent-log flags any logged id that is still absent from the board 5 minutes later.

    The exact id matters. On Dec 9 the 996 re-ask was posted as REVIEW-ASK-996-757215f2-20261209T1945Z
    (lower-case hex, from git rev-parse) and the hand check searched for "757215F2". It found nothing,
    so the ask was judged missing and posted a second time, although the first one had landed. Only
    the poster knows the id it wrote, so the poster writes this line.

FORMAT
    <UTC ISO-8601 instant> TAB <row id> LF, appended, never rewritten. A line that does not parse is
    skipped by the reader, not fatal.

    from sent_log import record_sent
    record_sent(row_id)                    # default path, or BOARD_SENT_LOG, or path=...
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

ENV_VAR = "BOARD_SENT_LOG"
DEFAULT_NAME = ".board_sent.log"


def default_path() -> str:
    """BOARD_SENT_LOG when set, else a file in the user's home: local state, never repository content."""
    return os.environ.get(ENV_VAR) or os.path.join(os.path.expanduser("~"), DEFAULT_NAME)


def record_sent(row_id: str, path: str | None = None, when: datetime | None = None) -> str:
    """Append one line for a post the caller is about to report as sent. Returns the path written."""
    row_id = str(row_id or "").strip()
    if not row_id or any(c.isspace() for c in row_id):
        raise ValueError("a sent-log row id must be one non-empty token")
    when = when or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    stamp = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = path or default_path()
    # newline="\n": a Windows text write would otherwise turn every line ending into CRLF.
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("%s\t%s\n" % (stamp, row_id))
    return path


def read_sent(path: str) -> list:
    """[(aware datetime, row id), ...] in file order. Unparseable lines are skipped."""
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.strip().split("\t")
            if len(parts) != 2 or not parts[1]:
                continue
            try:
                ts = datetime.fromisoformat(parts[0].replace("Z", "+00:00"))
            except ValueError:
                continue
            out.append((ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc), parts[1]))
    return out
