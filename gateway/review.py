"""C-10: Dana explains each exception in a reconciliation report and signs it off.

The gateway doesn't make the reports and can't tell whether one is right. It makes sure
that only a reviewer signs, that nothing is left unexplained, and that the log holds the
hash of exactly the text that was signed. The reconciler checks the sign-offs again.
"""

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

NEEDS_NO_EXPLANATION = {"Matched", "Known exception"}


class ReviewRequest(BaseModel):
    """What a reviewer can send. A report is signed as text, so its hash is the file's."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["show", "explain", "sign"]
    report_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None
    exception: Annotated[int, Field(ge=1)] | None = None
    note: Annotated[str, StringConstraints(max_length=500)] | None = None
    report: str | None = None

    @property
    def label(self):
        """The action's name in the log."""
        return f"{self.action}_report"

    @property
    def shown(self):
        sha256 = (self.report_sha256 if self.report is None else
                  hashlib.sha256(self.report.encode()).hexdigest())
        return {"report_sha256": sha256,
                **({"exception": self.exception} if self.exception else {})}


def read_report(text):
    """Returns (the numbers of its exceptions, when its period ends)."""
    report = json.loads(text)
    if report["control"] != "C-10":
        raise ValueError("another control's report")
    numbers = []
    for item in report["items"]:
        if item["exception"] is not None:
            numbers.append(item["exception"])
        elif item["result"] not in NEEDS_NO_EXPLANATION:
            raise ValueError("an exception without a number")
    if numbers != list(range(1, len(numbers) + 1)):
        raise ValueError("exceptions aren't numbered 1, 2, 3 and so on")
    return numbers, str(report["period"]["to"])


class Reviews:
    def __init__(self, log):
        self._log = log

    def handle(self, entry, roles, request):
        """Carry out an identified person's request. `entry` is (request ID, person)."""
        shown = request.shown

        def answer(status, decision, reason, **more):
            return status, {"request_id": entry[0], "decision": decision, "reason": reason, **more}

        def deny(status, reason):
            self._log.write(*entry, "decision", request.label, shown, decision="denied",
                            reason=reason)
            return answer(status, "denied", reason)

        if "reviewer" not in roles:
            return deny(403, "only a reviewer may do this")
        if not shown["report_sha256"]:
            return deny(400, "which report?")
        if request.action == "show":
            self._log.write(*entry, "decision", request.label, shown, decision="allowed",
                            reason="read only")
            return answer(200, "allowed", "read only",
                          result=self._log.review(shown["report_sha256"]))
        if request.action == "explain":
            note = (request.note or "").strip()
            if not request.exception or not note:
                return deny(400, "an explanation needs the exception's number and a reason")
            problem = self._log.explain((*entry, "review", request.label, {**shown, "note": note}))
            return deny(409, problem) if problem else answer(200, "explained", "saved in the log")
        try:
            numbers, period_to = read_report(request.report or "")
        except (ValueError, KeyError, TypeError, RecursionError):
            return deny(400, "this isn't a reconciliation report")
        problem = self._log.sign((*entry, "review", request.label, {
            **shown, "exceptions": len(numbers), "period_to": period_to}), numbers)
        return deny(409, problem) if problem else answer(200, "signed", "saved in the log", **shown)
