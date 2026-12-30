"""List allowed requests with no result, or with an unknown one.

A proposal waiting for approval is finished as far as its request goes, so it isn't
listed.

A payment on this list may or may not exist. Look in ERPNext for a Payment Entry
whose reference number is the approval ID. A request still running also shows.

Usage: unfinished.py [log.db]
"""

import sqlite3
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/log/log.db"
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
rows = db.execute("""
    SELECT d.seq, d.timestamp, d.request_id, d.actor, d.action, d.params,
           COALESCE(r.reason, 'no result was logged')
    FROM entries d
    LEFT JOIN entries r ON r.request_id = d.request_id
      AND (r.stage IN ('result', 'pending') OR r.stage = 'checks' AND r.decision = 'rejected'
           OR r.stage = 'limits')
    WHERE d.stage = 'decision' AND d.decision = 'allowed'
      AND (d.action IS NULL OR d.action NOT IN ('list_payment', 'show_payment',
                                                    'show_baseline', 'approve_baseline',
                                                    'show_breaker', 'show_report'))
      AND (r.seq IS NULL OR r.decision = 'unknown')
    ORDER BY d.seq
""").fetchall()
# Approved payments that were started, with no outcome or an unknown one.
rows += db.execute("""
    SELECT s.seq, s.timestamp, s.request_id, s.actor, s.action, s.params,
           COALESCE(r.reason, 'no result was logged')
    FROM entries s
    LEFT JOIN entries r ON r.approval = s.approval AND r.stage = 'payment' AND r.seq > s.seq
    WHERE s.stage = 'payment' AND s.decision = 'started'
      AND (r.seq IS NULL OR r.decision = 'unknown')
    ORDER BY s.seq
""").fetchall()
allowed = db.execute(
    "SELECT count(*) FROM entries WHERE (stage = 'decision' AND decision = 'allowed')"
    " OR (stage = 'payment' AND decision = 'started')").fetchone()[0]
for row in rows:
    print(" | ".join(map(str, row)))
print(f"{len(rows)} unfinished of {allowed} allowed requests and payments")
