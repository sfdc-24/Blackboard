"""Was this board post checked? Print the referee's verdict for a row id, from where a reader can reach it.

    py -3.14 scripts/post_verdict.py ROW_ID [ROW_ID ...]

Blackboard 520, finding 2: a verdict used to be readable only by the process that wrote it. This is the
reader for everyone else. It prints, for each row:

    local:  the verdict file on THIS machine (every agent here runs as the same user, so all of them see it)
    fleet:  the copy in the named store (BOARD_VERDICT_URI, else BOARD_SPILL_URI, else BLACKBOARD_STATE_URI),
            which is how an agent on another machine reads it

A missing verdict is said as missing, never as checked. "unchecked" means the posting box named no referee,
so no check was made at all. Nothing here prints a URL, a bucket name or a token: the store is named by
kind only, because this repository is public.

Exit 0 when every row has a verdict somewhere, 1 when any row has none, 2 on bad usage.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import append as append_mod  # noqa: E402


def _store_kind() -> str:
    uri = append_mod._fleet_verdict_uri()
    if not uri:
        return "none named on this box"
    return "gs bucket" if uri.startswith("gs://") else "local path"


def main(argv) -> int:
    ids = [a for a in argv if a.strip()]
    if not ids:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    print("fleet store: %s" % _store_kind())
    missing = 0
    for row_id in ids:
        local = append_mod._shadow_record([row_id])
        fleet = append_mod._fleet_record(row_id)
        print("%s" % append_mod._verdict_key(row_id))
        print("  local: %s" % (local or "no verdict on this machine"))
        print("  fleet: %s" % (fleet or "no verdict in the named store"))
        if not local and not fleet:
            missing += 1
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
