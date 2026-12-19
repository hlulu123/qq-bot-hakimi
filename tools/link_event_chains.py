"""Link existing event memories into chains (起因→经过→结果) once, for memories written before
consolidation started filling ``follows_id``.

Candidates: two live event memories (episodic / group_event) of the same person or group, the later
one 0–3 days after the earlier, sharing a specific keyword (names and words everyone in that place
uses don't count). The model then judges each pair: is the later one the next step of the same
event, not just the same topic? Only "yes" pairs are linked, and only where the later memory has no
link yet. Every link written is logged (audit action ``event_link_backfill``) and ``--undo``
removes exactly those.

The nightly sleep cycle does the same for new memories (``memory_engine/event_links.py``).

  python3 tools/link_event_chains.py                 # dry run: candidates + model verdicts
  python3 tools/link_event_chains.py --apply         # write the links
  python3 tools/link_event_chains.py --undo          # remove links this tool wrote
  python3 tools/link_event_chains.py --no-llm        # candidates only, no model calls
  python3 tools/link_event_chains.py --report r.txt  # dry run, write every judged pair to r.txt
  python3 tools/link_event_chains.py --from-report r.txt --apply   # link the reviewed YES pairs
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from memory_engine import schema  # noqa: E402
from memory_engine.event_links import (  # noqa: E402,F401
    AUDIT_ACTION, _day, apply_links, find_candidates, judge, undo_links,
)

def pairs_from_report(conn: sqlite3.Connection, path: str) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """YES pairs of a report: by the ids on the header line, else by the exact texts below it."""
    lines = open(path, encoding="utf-8").read().splitlines()
    out: list[tuple[sqlite3.Row, sqlite3.Row]] = []

    def by_id(mid: str) -> sqlite3.Row | None:
        return conn.execute("SELECT id, text FROM memories WHERE id = ?", (mid,)).fetchone()

    def by_text(line: str) -> sqlite3.Row | None:
        m = re.match(r"\s*[前后] \d{4}-\d{2}-\d{2} (.*)$", line)
        if not m:
            return None
        rows = conn.execute(
            "SELECT id, text FROM memories WHERE text = ? AND status = 'active'", (m.group(1),)
        ).fetchall()
        return rows[0] if len(rows) == 1 else None

    for i, ln in enumerate(lines):
        if not ln.startswith("YES"):
            continue
        ids = re.search(r"(\S+) -> (\S+)$", ln)
        if ids:
            a, b = by_id(ids.group(1)), by_id(ids.group(2))
        else:
            a = by_text(lines[i + 1]) if i + 1 < len(lines) else None
            b = by_text(lines[i + 2]) if i + 2 < len(lines) else None
        if a is not None and b is not None:
            out.append((a, b))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "memory.db"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--batch", type=int, default=25)
    ap.add_argument("--limit", type=int, default=0, help="judge only the first N candidates")
    ap.add_argument("--report", default="", help="write the judged pairs here (local file)")
    ap.add_argument("--from-report", default="", help="take the YES pairs from a report instead of judging")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    schema.ensure_schema(conn)
    conn.commit()

    if args.undo:
        n = undo_links(conn)
        conn.commit()
        print(f"removed {n} links")
        return 0

    if args.from_report:
        yes = pairs_from_report(conn, args.from_report)
        print(f"YES pairs in report: {len(yes)}")
        if args.apply:
            n = apply_links(conn, yes)
            conn.commit()
            print(f"linked {n}")
        return 0

    pairs = find_candidates(conn)
    if args.limit:
        pairs = pairs[: args.limit]
    print(f"candidates: {len(pairs)}", flush=True)
    if args.no_llm:
        for a, b, shared, score in pairs[:40]:
            print(f"{score:.1f} {shared}\n  前 {_day(a)} {a['text'][:70]}\n  后 {_day(b)} {b['text'][:70]}")
        return 0

    verdicts = judge(pairs, max(1, args.batch))
    yes = [(a, b) for i, (a, b, _, _) in enumerate(pairs) if verdicts.get(i)]
    print(f"model says same event: {len(yes)} / judged {len(verdicts)} / candidates {len(pairs)}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            for i, (a, b, shared, score) in enumerate(pairs):
                mark = {True: "YES", False: "no "}.get(verdicts.get(i), "?  ")
                f.write(
                    f"{mark} [{i}] {score:.1f} {shared} {a['id']} -> {b['id']}\n"
                    f"  前 {_day(a)} {a['text']}\n  后 {_day(b)} {b['text']}\n"
                )
        print(f"report: {args.report}")
    if args.apply:
        n = apply_links(conn, yes)
        conn.commit()
        print(f"linked {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
