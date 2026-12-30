"""Check that no protected log entry was changed, removed, added or reordered.

Also checks the saved request keys against the log, and every archived log before
this one. Written from docs/log-format.md and shares no code with the gateway, so
a fault in the gateway's hashing would show up here.

Usage: verify_log.py [--no-archive] [log.db] [anchors.jsonl]
Exit code: 0 = intact, 1 = tampering found, 2 = could not check.
"""

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

FIELDS = ["seq", "timestamp", "request_id", "actor", "requester", "stage", "action", "params",
          "decision", "reason", "approval", "key_hmac", "content_hmac", "response_sha256",
          "policy_sha256", "limits_sha256", "baseline_sha256", "prev_hash"]
# The layout used in phase 1, now only in archived logs.
FIELDS_1 = ["seq", "timestamp", "request_id", "agent_id", "stage", "action", "params",
            "decision", "reason", "approval", "policy_sha256", "prev_hash"]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def check_chain(rows, fields=FIELDS):
    """Return (sequence number, problem) for the first bad entry, or None."""
    prev_hash = "0" * 64
    for expected, row in enumerate(rows, start=1):
        if row["seq"] != expected:
            return expected, f"missing: the next entry in the log is {row['seq']}"
        entry = {f: row[f] for f in fields}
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


def check_keys(rows, saved):
    """Compare the saved request keys and responses with the log. Returns problems."""
    used, responses = {}, {}
    for r in rows:
        if r["key_hmac"]:
            used.setdefault((r["actor"], r["key_hmac"]), (r["content_hmac"], r["request_id"]))
        if r["response_sha256"]:
            responses[r["request_id"]] = r["response_sha256"]
    table = {(s["actor"], s["key_hmac"]): s for s in saved}
    problems = []
    for name, wrong in {
        "missing": [k for k in used if k not in table],
        "not in the log": [k for k in table if k not in used],
        "changed": [k for k, s in table.items()
                    if k in used and used[k] != (s["content_hmac"], s["request_id"])],
        "with a changed response": [
            k for k, s in table.items() if responses.get(s["request_id"]) != (
                hashlib.sha256(s["response"].encode()).hexdigest() if s["response"] else None)],
    }.items():
        if wrong:
            problems.append(f"{len(wrong)} {name}")
    return problems


def read(log_path, anchor_path):
    # Anchors first, so entries written meanwhile can't look like a mismatch.
    with open(anchor_path, encoding="utf-8") as f:
        anchors = [json.loads(line) for line in f]
    if not anchors:
        raise ValueError("the anchor store is empty")
    db = sqlite3.connect(f"file:{log_path}?mode=ro", uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")  # both tables as they were at one moment
    rows = db.execute("SELECT * FROM entries ORDER BY seq").fetchall()
    saved = db.execute("SELECT * FROM idempotency").fetchall()
    db.close()
    return rows, saved, anchors


def check_log(log_path, anchor_path):
    """Check one log. Returns (intact, rows)."""
    rows, saved, anchors = read(log_path, anchor_path)
    old = bool(rows) and "agent_id" in rows[0].keys()
    chain, anchor = check_chain(rows, FIELDS_1 if old else FIELDS), check_anchors(rows, anchors)
    keys = [] if old else check_keys(rows, saved)
    last = max(a["seq"] for a in anchors)
    print(f"Entries: {len(rows)}. Anchors: {len(anchors)}, the latest at entry {last}.")
    print("Hash chain: " + (f"FAILED at entry {chain[0]}: {chain[1]}" if chain else "ok"))
    print("Anchors: " + (f"FAILED: {anchor[2]}" if anchor else "ok"))
    print("Saved request keys: " + ("not protected in this older layout" if old else
                                    f"FAILED: {', '.join(keys)}" if keys else f"ok, {len(saved)}"))
    if chain and not (anchor and anchor[1] < chain[0]):
        print(f"RESULT: TAMPERED. First bad entry: {chain[0]}")
    elif anchor:
        # The chain was rebuilt or cut short, so only a range is known.
        print(f"RESULT: TAMPERED. First bad entry: between {anchor[0]} and {anchor[1]}")
    elif keys:
        print("RESULT: TAMPERED. The saved request keys don't match the log")
    else:
        print(f"RESULT: INTACT. Entries not anchored yet: {max(0, len(rows) - last)}")
        return True, rows
    return False, rows


def check_archives(rows, log_folder, anchor_folder):
    """Check every archived log and that each log names the one before it."""
    folder = log_folder / "archive"
    numbers = sorted((int(f.name) for f in folder.glob("*")), reverse=True)
    good = True
    while True:
        previous = None
        if rows and rows[0]["stage"] == "start":
            previous = json.loads(rows[0]["params"])["previous_log"]
        if (previous or {}).get("archive") != (numbers[0] if numbers else None):
            print("RESULT: TAMPERED. The archived logs don't match the one the log names")
            return False
        if not numbers:
            return good
        n = numbers.pop(0)
        print(f"\nArchived log {n}:")
        intact, rows = check_log(folder / str(n) / "log.db",
                                 anchor_folder / "archive" / str(n) / "anchors.jsonl")
        if (previous["entries"], previous["final_hash"]) != (len(rows), rows[-1]["entry_hash"]):
            print("RESULT: TAMPERED. It doesn't end where the next log says it does")
            intact = False
        good = good and intact


def main(log_path, anchor_path, archives=True):
    intact, rows = check_log(log_path, anchor_path)
    if archives:
        intact = check_archives(rows, Path(log_path).parent, Path(anchor_path).parent) and intact
    else:
        print("Archived logs: not checked")
    return 0 if intact else 1


if __name__ == "__main__":
    given = [a for a in sys.argv[1:] if a != "--no-archive"]
    log, anchors = (given + ["/log/log.db", "/anchor/anchors.jsonl"][len(given):])[:2]
    try:
        code = main(log, anchors, "--no-archive" not in sys.argv)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError) as e:
        print(f"RESULT: COULD NOT CHECK. {type(e).__name__}: {e}")
        code = 2
    sys.exit(code)
