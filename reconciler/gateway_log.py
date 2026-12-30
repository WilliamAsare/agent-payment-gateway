"""Check the gateway's log, then read its payments and sign-offs. Written from docs/log-format.md."""

import json
import shutil
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path

import verify_log


class NotIntact(Exception):
    """The log may have been changed, so comparing with it would prove nothing."""


class LoggedPayment:
    """What the log says about one approval ID."""

    def __init__(self, reference):
        self.reference = reference
        self.proposed, self.approved_params = {}, None
        self.approved_at = self.approved_by = self.payment = None
        self.stage = self.state = self.changed_at = None

    def add(self, entry):
        self.stage, self.state, self.changed_at = (
            entry["stage"], entry["decision"], entry["timestamp"])
        if entry["stage"] == "pending":
            self.proposed = json.loads(entry["params"])
        elif entry["decision"] == "approved":
            self.approved_params = json.loads(entry["params"])
            self.approved_at, self.approved_by = entry["timestamp"], entry["actor"]
        elif entry["decision"] == "succeeded":
            self.payment = entry["reason"]

    @property
    def unknown(self):
        """No clear answer from ERPNext, or the gateway stopped before it logged one."""
        return self.stage == "payment" and self.state in ("started", "unknown")


def copy_log(log, anchors, to):
    """What is checked has to be what is then read, and the gateway may still be writing."""
    log, anchors, to = Path(log), Path(anchors), Path(to)
    for folder in (to / "log", to / "anchor"):
        folder.mkdir()
    # Anchors first, so entries written meanwhile can't look like a mismatch.
    shutil.copy(anchors, to / "anchor" / anchors.name)
    with closing(sqlite3.connect(f"file:{log}?mode=ro", uri=True)) as live, \
            closing(sqlite3.connect(to / "log" / log.name)) as copy:
        live.backup(copy)
    for source, target in ((log, "log"), (anchors, "anchor")):
        if (source.parent / "archive").exists():
            shutil.copytree(source.parent / "archive", to / target / "archive")
    return to / "log" / log.name, to / "anchor" / anchors.name


def rows_of(path):
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM entries ORDER BY seq")]


def read(log, anchors, folder):
    """Archived logs count. Returns ({approval ID: LoggedPayment}, {report hash: its
    review}, facts about the log)."""
    log, anchors = copy_log(log, anchors, folder)
    with redirect_stdout(sys.stderr):
        print("Checking the log first.")
        if verify_log.main(log, anchors) != 0:
            raise NotIntact
    archives = sorted((log.parent / "archive").glob("*"), key=lambda f: int(f.name))
    payments, reviews = {}, {}
    for path in [*(f / "log.db" for f in archives), log]:
        rows = rows_of(path)
        for e in rows:
            if e["stage"] == "review":
                params = json.loads(e["params"])
                review = reviews.setdefault(params["report_sha256"], {
                    "explained": set(), "signed_at": None, "signed_by": None, "period_to": None})
                if e["decision"] == "signed":
                    review |= {"signed_at": e["timestamp"], "signed_by": e["actor"],
                               "period_to": params["period_to"]}
                else:
                    review["explained"].add(params["exception"])
                continue
            if e["stage"] in ("pending", "approval", "payment"):
                reference = e["approval"]
            elif (e["stage"], e["action"], e["decision"]) == (
                    "result", "propose_payment", "succeeded"):
                # Made before approvals existed. The payment carries the request ID.
                reference = e["request_id"]
            else:
                continue
            payments.setdefault(reference, LoggedPayment(reference)).add(e)
    last_anchor = max(json.loads(line)["seq"] for line in anchors.read_text().splitlines())
    return payments, reviews, {
        "entries": len(rows), "final_hash": rows[-1]["entry_hash"],
        "entries_not_anchored": max(0, len(rows) - last_anchor), "archived_logs": len(archives)}
