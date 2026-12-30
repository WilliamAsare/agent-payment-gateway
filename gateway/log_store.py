"""The request log and the saved responses for repeated requests, in one SQLite file.

Entries are only ever added, and each carries the hash of the one before it. The
exact format is in docs/log-format.md; the verifier recomputes it separately.

The entries say which request keys were used. The idempotency table is a copy with
the responses added, and is never trusted without checking it against them.
"""

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

FIRST_PREV_HASH = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    seq INTEGER PRIMARY KEY,
    timestamp TEXT NOT NULL,
    request_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    requester TEXT,
    stage TEXT NOT NULL,
    action TEXT,
    params TEXT NOT NULL,
    decision TEXT,
    reason TEXT,
    approval TEXT,
    key_hmac TEXT,
    content_hmac TEXT,
    response_sha256 TEXT,
    policy_sha256 TEXT NOT NULL,
    limits_sha256 TEXT,
    baseline_sha256 TEXT,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_key ON entries (actor, key_hmac) WHERE key_hmac IS NOT NULL;
CREATE INDEX IF NOT EXISTS entries_request ON entries (request_id);
CREATE INDEX IF NOT EXISTS entries_approval ON entries (approval);
CREATE TABLE IF NOT EXISTS idempotency (
    actor TEXT NOT NULL,
    key_hmac TEXT NOT NULL,
    content_hmac TEXT NOT NULL,
    request_id TEXT NOT NULL,
    response TEXT,
    PRIMARY KEY (actor, key_hmac)
);
"""
LAYOUT = 2
STAGES = {"start", "received", "decision", "checks", "pending", "approval", "payment",
          "result"}
# The state a proposal is in after an entry with this decision.
STATES = {"pending": "pending", "approved": "approved", "rejected": "rejected",
          "cancelled": "cancelled", "started": "paying", "succeeded": "paid",
          "failed": "failed", "unknown": "unknown"}
# Fixed-format values the gateway checks or makes itself. Shortening digit runs in
# them would corrupt them.
EXACT = {"body_hmac", "new_baseline_sha256", "model", "approval_id", "account_hmac", "payment_sha256",
         "expires_at"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def expired(proposal):
    return datetime.now(timezone.utc) >= datetime.fromisoformat(proposal["expires_at"])


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


class LogStore:
    def __init__(self, path, policy_sha256, requesters, secrets, baseline_sha256=None):
        self._policy_sha256 = policy_sha256
        self._baseline_sha256 = baseline_sha256
        self._requesters = requesters
        self._secrets = [s for s in secrets if s]
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5,
                                   isolation_level=None)
        # FULL: an entry is on disk before the gateway acts on it.
        self._db.execute("PRAGMA synchronous = FULL")
        columns = {r[1] for r in self._db.execute("PRAGMA table_info(entries)")}
        if columns and "key_hmac" not in columns:
            raise ValueError("the log has an older layout. Run: python manage.py archive-log")
        self._db.executescript(SCHEMA)
        self._start(Path(path).parent / "archive")

    def _start(self, archive):
        """Give a new log its first entry, which ties it to the archived log before it."""
        with self._writing():
            if self._head()[0]:
                return
            previous = None
            numbers = [int(f.name) for f in archive.glob("*") if f.name.isdigit()]
            if numbers:
                old = sqlite3.connect(f"file:{archive / str(max(numbers)) / 'log.db'}?mode=ro",
                                      uri=True)
                seq, final_hash = old.execute(
                    "SELECT seq, entry_hash FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
                old.close()
                previous = {"archive": max(numbers), "entries": seq, "final_hash": final_hash}
            self._insert(str(uuid.uuid4()), "gateway", "start", "new_log",
                         {"layout": LAYOUT, "previous_log": previous})

    @contextmanager
    def _writing(self):
        """One writer at a time, across threads and processes.

        IMMEDIATE takes SQLite's write lock before the previous hash is read, so
        two requests can't both build on the same entry.
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _head(self):
        row = self._db.execute(
            "SELECT seq, entry_hash FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
        return row or (0, FIRST_PREV_HASH)

    def head(self):
        """The latest sequence number and hash, for the anchor."""
        with self._lock:
            return self._head()

    def redact(self, text):
        """Clean text that came from the agent: remove our own secrets, and shorten
        long digit runs, which could be account numbers, to the last four."""
        for secret in self._secrets:
            text = text.replace(secret, "[secret removed]")
        return re.sub(r"\d(?:[ -]?\d){7,}", self._last_four, text)

    @staticmethod
    def _last_four(match):
        # ERPNext document numbers such as ACC-PINV-2026-00001 are kept.
        before = match.string[: match.start()]
        if re.search(r"ACC-(PINV|PAY)-$", before) and re.fullmatch(
            r"\d{4}-\d{5}(-\d{1,2})?", match.group()
        ):
            return match.group()
        return "****" + re.sub(r"\D", "", match.group())[-4:]

    def _insert(self, request_id, actor, stage, action, params, decision=None, reason=None,
                approval=None, key_hmac=None, content_hmac=None, response_sha256=None):
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage}")
        # Reasons are written by the gateway and never quote the agent or ERPNext
        # records.
        shown = {
            k: self.redact(v) if isinstance(v, str) and k not in EXACT else v
            for k, v in params.items()
        }
        seq, prev_hash = self._head()
        entry = {
            "seq": seq + 1,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "request_id": request_id,
            "actor": actor,
            "requester": self._requesters.get(actor),
            "stage": stage,
            "action": None if action is None else self.redact(action),
            "params": shown,
            "decision": decision,
            "reason": reason,
            "approval": approval,
            "key_hmac": key_hmac,
            "content_hmac": content_hmac,
            "response_sha256": response_sha256,
            "policy_sha256": self._policy_sha256,
            "limits_sha256": None,
            "baseline_sha256": self._baseline_sha256,
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = sha256(canonical(entry))
        entry["params"] = canonical(shown)
        self._db.execute(
            f"INSERT INTO entries ({', '.join(entry)}) VALUES ({', '.join('?' * len(entry))})",
            tuple(entry.values()),
        )

    def write(self, *entry, decision=None, reason=None, approval=None):
        """Add one entry. Raises if it can't be saved."""
        with self._writing():
            self._insert(*entry, decision, reason, approval)

    def receive(self, entry, key_hmac, content_hmac):
        """Log a request and reserve its key, in one step.

        Returns None if the key was new, else its earlier use. The answer comes
        from the chained entries, so clearing the table can't free a used key.
        """
        request_id, actor = entry[:2]
        with self._writing():
            first = self._db.execute(
                "SELECT content_hmac, request_id FROM entries"
                " WHERE actor = ? AND key_hmac = ? ORDER BY seq LIMIT 1",
                (actor, key_hmac)).fetchone()
            self._insert(*entry, key_hmac=key_hmac, content_hmac=content_hmac)
            if first is None:
                self._db.execute("INSERT INTO idempotency VALUES (?, ?, ?, ?, NULL)",
                                 (actor, key_hmac, content_hmac, request_id))
                return None
            return {"content_hmac": first[0], "request_id": first[1],
                    "response": self._saved_response(first[1])}

    def _saved_response(self, request_id):
        """The response to repeat, or None if there is none or it was altered."""
        row = self._db.execute(
            "SELECT response FROM idempotency WHERE request_id = ?", (request_id,)).fetchone()
        logged = self._db.execute(
            "SELECT 1 FROM entries WHERE request_id = ? AND response_sha256 = ?",
            (request_id, sha256(row[0]) if row and row[0] else "")).fetchone()
        return json.loads(row[0]) if logged else None

    def finish(self, entry, decision, reason, approval, response):
        """Add the last entry of a request and save its response for repeats.

        Both happen or neither does. Without a response, the key stays blocked.
        """
        with self._writing():
            self._finish(entry, decision, reason, approval, response)

    def _finish(self, entry, decision, reason, approval, response):
        text = json.dumps(response) if response else None
        self._insert(*entry, decision, reason, approval,
                     response_sha256=sha256(text) if text else None)
        if text:
            self._db.execute("UPDATE idempotency SET response = ? WHERE request_id = ?",
                             (text, entry[0]))

    # --- Proposals. The entries are the only record of them. ---

    def _proposals(self, approval_id=None):
        """{approval ID: agent, requester, payment, state}, worked out from the entries."""
        found = {}
        for stage, decision, reason, actor, requester, params, key in self._db.execute(
                "SELECT stage, decision, reason, actor, requester, params, approval FROM entries"
                " WHERE stage IN ('pending', 'approval', 'payment')"
                + (" AND approval = ?" if approval_id else "") + " ORDER BY seq",
                (approval_id,) if approval_id else ()).fetchall():
            if stage == "pending":
                found[key] = {"agent": actor, "requester": requester,
                              "payment": json.loads(params)}
            found[key]["state"] = STATES[decision]
        for p in found.values():
            if p["state"] in ("pending", "approved") and expired(p["payment"]):
                p["state"] = "expired"
        return found

    def proposals(self):
        with self._lock:
            return self._proposals()

    def proposal(self, approval_id):
        with self._lock:
            return self._proposals(approval_id).get(approval_id)

    def add_pending(self, entry, approval_id, response):
        """Log a proposal as waiting for approval.

        Returns False, and logs nothing, if its invoice already has one that could
        still be paid. If a payment's outcome is unknown, that lasts until it expires.
        """
        invoice = entry[-1]["invoice"]
        with self._writing():
            if any(p["payment"]["invoice"] == invoice and not expired(p["payment"])
                   and p["state"] in ("pending", "approved", "paying", "unknown")
                   for p in self._proposals().values()):
                return False
            self._finish(entry, "pending", "waiting for approval", approval_id, response)
            return True

    def move(self, approval_id, allowed_states, entry, decision, reason):
        """Change a proposal's state, only if it is still in a state expected.

        Returns None, or the state it is really in. Checking and logging happen in one
        step, so of two people approving at once only one succeeds.
        """
        with self._writing():
            state = self._proposals(approval_id)[approval_id]["state"]
            if state not in allowed_states:
                return state
            self._insert(*entry, decision, reason, approval_id)
            return None
