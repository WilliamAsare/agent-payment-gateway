"""Check that no protected log entry was changed, removed, added or reordered.

Written from docs/log-format.md and shares no code with the gateway, so a fault
in the gateway's hashing would show up here.

Usage: verify_log.py [log.db] [anchors.jsonl]
Exit code: 0 = intact, 1 = tampering found, 2 = could not check.
"""

import hashlib
import json
import sqlite3
import sys

FIELDS = ["seq", "timestamp", "request_id", "agent_id", "stage", "action", "params",
          "decision", "reason", "approval", "policy_sha256", "prev_hash"]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def check_chain(rows):
    """Return (sequence number, problem) for the first bad entry, or None."""
    prev_hash = "0" * 64
    for expected, row in enumerate(rows, start=1):
        if row["seq"] != expected:
            return expected, f"missing: the next entry in the log is {row['seq']}"
        entry = {f: row[f] for f in FIELDS}
        try:
            entry["params"] = json.loads(row["params"])
            if canonical(entry["params"]) != row["params"]:
                return expected, "its parameters aren't in canonical form"
            actual = hashlib.sha256(canonical(entry).encode()).hexdigest()
        except (TypeError, ValueError):
            return expected, "it can't be read"
        if actual != row["entry_hash"]:
            return expected, "its content doesn't match its hash"
        if row["prev_hash"] != prev_hash:
            return expected, "it doesn't follow on from the entry before it"
        prev_hash = row["entry_hash"]
    return None


def check_anchors(rows, anchors):
    """Return (first, last, problem) for the first mismatch, or None.

    Only anchored entries can be compared, so the change is somewhere after the
    last good anchor, up to and including the first bad one.
    """
    hashes = {0: "0" * 64, **{r["seq"]: r["entry_hash"] for r in rows}}
    last_good = 0
    for seq, entry_hash in sorted({(a["seq"], a["entry_hash"]) for a in anchors}):
        if hashes.get(seq) != entry_hash:
            what = "is missing from the log" if seq not in hashes else "has a different hash"
            return last_good + 1, seq, f"anchored entry {seq} {what}"
        last_good = seq
    return None


def main(log_path, anchor_path):
    # Anchors first, so entries written meanwhile can't look like a mismatch.
    with open(anchor_path, encoding="utf-8") as f:
        anchors = [json.loads(line) for line in f]
    db = sqlite3.connect(f"file:{log_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute(f"SELECT {', '.join(FIELDS)}, entry_hash FROM entries ORDER BY seq").fetchall()
    if not anchors:
        raise ValueError("the anchor store is empty")

    chain, anchor = check_chain(rows), check_anchors(rows, anchors)
    last = max(a["seq"] for a in anchors)
    print(f"Entries: {len(rows)}. Anchors: {len(anchors)}, the latest at entry {last}.")
    print("Hash chain: " + (f"FAILED at entry {chain[0]}: {chain[1]}" if chain else "ok"))
    print("Anchors: " + (f"FAILED: {anchor[2]}" if anchor else "ok"))
    if chain and not (anchor and anchor[1] < chain[0]):
        print(f"RESULT: TAMPERED. First bad entry: {chain[0]}")
        return 1
    if anchor:
        # The chain was rebuilt or cut short, so only a range is known.
        print(f"RESULT: TAMPERED. First bad entry: between {anchor[0]} and {anchor[1]}")
        return 1
    print(f"RESULT: INTACT. Entries not anchored yet: {max(0, len(rows) - last)}")
    return 0


if __name__ == "__main__":
    log, anchors = (sys.argv[1:] + ["/log/log.db", "/anchor/anchors.jsonl"][len(sys.argv) - 1:])[:2]
    try:
        code = main(log, anchors)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
        print(f"RESULT: COULD NOT CHECK. {type(e).__name__}: {e}")
        code = 2
    sys.exit(code)
