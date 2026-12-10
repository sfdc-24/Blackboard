#!/usr/bin/env python3
"""Mutation testing for scripts/handoff_watch.py: is each guard load-bearing?

Each guard is removed on purpose in a scratch COPY of the files (the real tree is never edited) and
tests/test_handoff_watch.py must then fail, in the test named in advance. A mutant whose anchor is
not found reports ANCHOR-MISS, never a false survivor.

USAGE
  python tests/mutate_handoff_watch.py
  Exit 0 = every mutant killed by its named test. Exit 1 = a survivor or an anchor miss.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ("scripts/handoff_watch.py", "scripts/sent_log.py", "tests/test_handoff_watch.py",
         "tests/fixtures/handoff_watch_dec9.json", "tests/fixtures/handoff_watch_dec9_sent.tsv")
TARGET = "scripts/handoff_watch.py"

# (name, find, replace, the test that must fail)
MUTANTS = [
    (
        "receiver-check-removed",
        '                       and canon(r.get("from")) == who and names(r, h["id"])]',
        '                       and names(r, h["id"])]',
        "test_a_reply_from_a_non_receiver_does_not_count",
    ),
    (
        "15-minute-limit-removed-late-counts-as-in-time",
        '                item["state"] = "ANSWERED" if item["lag_min"] <= REPLY_MIN else "LATE"',
        '                item["state"] = "ANSWERED"',
        "test_a_late_reply_is_late_not_answered",
    ),
    (
        "15-minute-limit-removed-no-grace",
        '                item["state"] = "UNANSWERED" if age > REPLY_MIN else "WAITING"',
        '                item["state"] = "UNANSWERED"',
        "test_inside_its_15_minutes_a_handoff_is_still_waiting",
    ),
    (
        "sent-log-check-removed",
        "        if rid in on_board:\n            continue",
        "        if True:\n            continue",
        "test_a_logged_post_absent_after_5_minutes_is_missing",
    ),
    (
        "sent-log-not-wired-into-the-cli",
        "    missing = check_sent(sent, rows, now, a.hours) if a.sent_log else []",
        "    missing = []",
        "test_the_cli_flags_a_missing_post",
    ),
]


def stage() -> Path:
    tree = Path(tempfile.mkdtemp(prefix="mutate-handoff-"))
    for rel in FILES:
        dst = tree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
    return tree


def run_suite(tree: Path):
    proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "tests.test_handoff_watch", "-v"],
                          cwd=str(tree), capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> int:
    tree = stage()
    try:
        rc, out = run_suite(tree)
        if rc != 0:
            print("BASELINE RED: fix the suite before mutating\n" + out[-2000:])
            return 1
        bad = 0
        for name, find, replace, must_fail in MUTANTS:
            path = tree / TARGET
            original = (ROOT / TARGET).read_bytes()
            text = original.decode("utf-8")
            if text.count(find) != 1:
                print("ANCHOR-MISS %s" % name)
                bad += 1
                continue
            path.write_bytes(text.replace(find, replace).encode("utf-8"))
            rc, out = run_suite(tree)
            path.write_bytes(original)
            failed = [line for line in out.splitlines()
                      if line.startswith(must_fail + " ") and line.rstrip().endswith(("FAIL", "ERROR"))]
            if rc != 0 and failed:
                total = sum(1 for line in out.splitlines() if line.startswith(("FAIL: ", "ERROR: ")))
                print("KILLED   %s (by %s; %d tests failed)" % (name, must_fail, total))
            else:
                print("SURVIVED %s (rc=%d; %s did not fail)" % (name, rc, must_fail))
                bad += 1
        return 1 if bad else 0
    finally:
        shutil.rmtree(tree, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
