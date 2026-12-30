"""The request log and the record of used idempotency keys, in one SQLite file.

Entries are only ever added, and each carries the hash of the one before it. The
exact format is in docs/log-format.md; the verifier recomputes it separately.
"""

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

FIRST_PREV_HASH = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    seq INTEGER PRIMARY KEY,
    timestamp TEXT NOT NULL,
    request_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('received', 'decision', 'result')),
    action TEXT,
    params TEXT NOT NULL,
    decision TEXT,
    reason TEXT,
    approval TEXT,
    policy_sha256 TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    agent_id TEXT NOT NULL,
    key TEXT NOT NULL,
    content_hmac TEXT NOT NULL,
    request_id TEXT NOT NULL,
    response TEXT,
    PRIMARY KEY (agent_id, key)
);
"""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class LogStore:
    def __init__(self, path, policy_sha256, secrets):
        self._policy_sha256 = policy_sha256
        self._secrets = [s for s in secrets if s]
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5,
                                   isolation_level=None)
        # FULL: an entry is on disk before the gateway acts on it.
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(SCHEMA)
        self.head()  # fails at startup if the file has an older layout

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

    def _insert(self, request_id, agent_id, stage, action, params, decision, reason, approval):
        # Reasons are written by the gateway and never quote the agent or ERPNext
        # records. The hash and the model name, which the agent can't
        # choose, are left alone because redacting would corrupt them.
        shown = {
            k: self.redact(v) if isinstance(v, str) and k not in ("body_hmac", "model") else v
            for k, v in params.items()
        }
        seq, prev_hash = self._head()
        entry = {
            "seq": seq + 1,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "request_id": request_id,
            "agent_id": agent_id,
            "stage": stage,
            "action": None if action is None else self.redact(action),
            "params": shown,
            "decision": decision,
            "reason": reason,
            "approval": approval,
            "policy_sha256": self._policy_sha256,
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = hashlib.sha256(canonical(entry).encode()).hexdigest()
        entry["params"] = canonical(shown)
        self._db.execute(
            f"INSERT INTO entries ({', '.join(entry)}) VALUES ({', '.join('?' * len(entry))})",
            tuple(entry.values()),
        )

    def write(self, *entry, decision=None, reason=None, approval=None):
        """Add one entry. Raises if it can't be saved."""
        with self._writing():
            self._insert(*entry, decision, reason, approval)

    def claim_key(self, agent_id, key, content_hmac, request_id):
        """Reserve a key. Returns None if it was new, else the earlier use."""
        with self._writing():
            row = self._db.execute(
                "SELECT content_hmac, request_id, response FROM idempotency"
                " WHERE agent_id = ? AND key = ?", (agent_id, key),
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO idempotency VALUES (?, ?, ?, ?, NULL)",
                    (agent_id, key, content_hmac, request_id),
                )
                return None
        return {"content_hmac": row[0], "request_id": row[1],
                "response": json.loads(row[2]) if row[2] else None}

    def finish(self, entry, decision, reason, approval, key, response):
        """Add the last entry of a request and save its response for repeats.

        Both happen or neither does. Without a response, the key stays blocked.
        """
        with self._writing():
            self._insert(*entry, decision, reason, approval)
            if key and response:
                self._db.execute(
                    "UPDATE idempotency SET response = ? WHERE agent_id = ? AND key = ?",
                    (json.dumps(response), entry[1], key),
                )
