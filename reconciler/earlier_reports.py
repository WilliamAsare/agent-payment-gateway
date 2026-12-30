"""The reports made before this one: are they still the same, and were they signed in time?

Each report names the hash of the one before it, and the log holds the hash of each one
that was signed. The sign-offs are read from the log here, not asked from the gateway.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

MISSED_DAY, NOT_SIGNED, SIGNED_LATE, REPORT_CHANGED = RESULTS = (
    "Missed day", "Not signed off", "Signed late", "Report changed")


def load(folder):
    """Every saved report, oldest first. One that can't be read is an error."""
    reports = []
    for path in Path(folder).iterdir():
        if path.suffix == ".json":
            raw = path.read_bytes()
            reports.append({"name": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                            **json.loads(raw)})
    return sorted(reports, key=lambda r: datetime.fromisoformat(r["period"]["to"]))


def sign_off_due(made_at):
    """The end of the next day, UTC."""
    return datetime(made_at.year, made_at.month, made_at.day, tzinfo=timezone.utc) + timedelta(2)


def exceptions(reports, reviews, now):
    """Returns [(result, what it is about, details)]."""
    if not reports:
        signed = [(sha256, r) for sha256, r in reviews.items() if r["signed_at"]]
        return [orphan(sha256, r) for sha256, r in signed]
    found = []
    day = datetime.fromisoformat(reports[-1]["made_at"]).date() + timedelta(1)
    while day < now.date():
        found.append((MISSED_DAY, day.isoformat(),
                      ["no reconciliation was made on this day. This report covers it"]))
        day += timedelta(1)

    explained_before = set()
    for report in reports:
        due = sign_off_due(datetime.fromisoformat(report["made_at"]))
        review = reviews.get(report["sha256"])
        if review and review["signed_at"]:
            signed_at = datetime.fromisoformat(review["signed_at"])
            if signed_at >= due:
                found.append((SIGNED_LATE, report["name"], [
                    f"due before {due}, signed at {signed_at} by {review['signed_by']}"]))
            left = [str(i["exception"]) for i in report["items"]
                    if i["exception"] is not None and i["exception"] not in review["explained"]]
            if left:
                found.append((NOT_SIGNED, report["name"], [
                    f"signed without an explanation for exception {', '.join(left)}"]))
            explained_before |= {(i["result"], i["document"]) for i in report["items"]}
        elif now >= due:
            found.append((NOT_SIGNED, report["name"], [f"it was due before {due}"]))
    for old, new in zip(reports, reports[1:]):
        if new["previous"] != {"report": old["name"], "sha256": old["sha256"]}:
            found.append((REPORT_CHANGED, old["name"], [
                f"{new['name']} was made after {(new['previous'] or {}).get('report')}, "
                "and that report is missing or has changed"]))
    saved = {r["sha256"] for r in reports}
    found += [orphan(sha256, r) for sha256, r in reviews.items()
              if r["signed_at"] and sha256 not in saved]
    # Reported once: not again after it was explained in a report that was signed.
    return [f for f in found if f[:2] not in explained_before]


def orphan(sha256, review):
    return (REPORT_CHANGED, f"SHA-256 {sha256}", [
        f"{review['signed_by']} signed it at {review['signed_at']}, for the period up to "
        f"{review['period_to']}, but no saved report has this hash"])
