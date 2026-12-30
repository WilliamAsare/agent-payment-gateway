"""The request log and the record of used idempotency keys, in one SQLite file.

Entries are only ever added. Milestone 4 adds the hash chain and the anchor.
"""

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone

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
    policy_sha256 TEXT NOT NULL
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


class LogStore:
    def __init__(self, path, policy_sha256, secrets):
        self._policy_sha256 = policy_sha256
        self._secrets = [s for s in secrets if s]
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        # FULL: an entry is on disk before the gateway acts on it.
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(SCHEMA)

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
        # records. The hash is left alone because redacting would corrupt it.
        shown = {
            k: self.redact(v) if isinstance(v, str) and k != "body_hmac" else v
            for k, v in params.items()
        }
        self._db.execute(
            "INSERT INTO entries (timestamp, request_id, agent_id, stage, action, params,"
            " decision, reason, approval, policy_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                request_id, agent_id, stage, None if action is None else self.redact(action),
                json.dumps(shown, sort_keys=True), decision, reason, approval, self._policy_sha256,
            ),
        )

    def write(self, *entry, decision=None, reason=None, approval=None):
        """Add one entry. Raises if it can't be saved."""
        with self._lock, self._db:
            self._insert(*entry, decision, reason, approval)

    def claim_key(self, agent_id, key, content_hmac, request_id):
        """Reserve a key. Returns None if it was new, else the earlier use."""
        with self._lock, self._db:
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
        with self._lock, self._db:
            self._insert(*entry, decision, reason, approval)
            if key and response:
                self._db.execute(
                    "UPDATE idempotency SET response = ? WHERE agent_id = ? AND key = ?",
                    (json.dumps(response), entry[1], key),
                )
