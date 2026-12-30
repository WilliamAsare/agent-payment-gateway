"""C-04: a payment needs approval from a named person who didn't request it.

The log's entries are the only record of a proposal's state, so there is nothing
else to tamper with. Each change of state is checked and logged in one step, which
is what makes an approval work only once.

    pending -> approved -> paying -> paid, failed or unknown
    pending or approved -> rejected, or expired
    approved -> cancelled, if anything changed
"""

import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from actions import PROPOSE, InvoiceParams, read_invoice
from erp import ErpRefused, ErpUnknown
from proposals import COMPANY, COVERED, read_payment

PAY_FROM = "Operating Account - NDL"
CODE_LENGTH = 12

ApprovalId = Annotated[str, StringConstraints(pattern=r"^apr-[0-9a-f]{32}$")]


class PersonRequest(BaseModel):
    """What an approver can send."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["list", "show", "approve", "reject", "pay"]
    approval_id: ApprovalId | None = None
    code: Annotated[str, StringConstraints(max_length=64)] | None = None
    note: Annotated[str, StringConstraints(max_length=200)] | None = None


class Approvals:
    def __init__(self, log, erp, policy, keyed_hash):
        self._log, self._erp, self._policy, self._keyed_hash = log, erp, policy, keyed_hash
        self._one_payment_at_a_time = threading.Lock()

    # --- For agents ---

    def propose(self, entry, params, shown):
        """Log a payment as waiting for approval. Nothing is paid here."""
        request_id = entry[0]
        approval_id = "apr-" + secrets.token_hex(16)
        try:
            payment, _ = read_payment(self._erp, params.invoice, self._keyed_hash)
            expires = datetime.now(timezone.utc) + timedelta(
                hours=self._policy.approval_expires_hours)
            payment["expires_at"] = expires.isoformat(timespec="seconds")
            response = {"request_id": request_id, "decision": "pending",
                        "reason": "waiting for a person to approve it",
                        "approval_id": approval_id,
                        "result": self._for_agent(approval_id, "pending", payment)}
            if self._log.add_pending((*entry, "pending", PROPOSE, payment), approval_id,
                                     {"status": 202, "body": response}):
                return 202, response
            status, problem = 422, "the invoice already has a payment waiting"
        except ErpRefused as e:
            status, problem = 422, str(e)
        except ErpUnknown as e:
            # Only reads were made, so the outcome is certain: nothing was proposed.
            status, problem = 502, f"{e}; nothing was proposed"
        response = {"request_id": request_id, "decision": "allowed",
                    "reason": "allowed by policy", "error": problem}
        self._log.finish((*entry, "result", PROPOSE, shown), "failed", problem, None,
                         {"status": status, "body": response})
        return status, response

    def status_for(self, agent, approval_id):
        """An agent sees only its own proposals, and can't tell whether others exist."""
        found = self._log.proposal(approval_id)
        if not found or found["agent"] != agent:
            raise ErpRefused("this agent has no such proposal")
        return self._for_agent(approval_id, found["state"], found["payment"]), found["state"]

    @staticmethod
    def _for_agent(approval_id, state, payment):
        return {"approval_id": approval_id, "status": state,
                **{f: payment[f] for f in
                   ("invoice", "supplier", "amount", "currency", "expires_at")}}

    # --- For people ---

    def handle(self, entry, roles, request):
        """Carry out an identified person's request. `entry` is (request ID, person)."""
        request_id, person = entry
        action = f"{request.action}_payment"
        shown = {"approval_id": request.approval_id}
        if request.note:
            shown["note"] = request.note

        def answer(status, decision, reason, **more):
            return status, {"request_id": request_id, "decision": decision, "reason": reason, **more}

        def deny(status, reason):
            self._log.write(*entry, "decision", action, shown, decision="denied", reason=reason)
            return answer(status, "denied", reason)

        if "approver" not in roles:
            return deny(403, "only an approver may do this")
        if request.action == "list":
            waiting = [{"approval_id": i, "requester": p["requester"], "agent": p["agent"],
                        "status": p["state"], **{f: p["payment"][f] for f in
                        ("invoice", "supplier", "amount", "currency", "expires_at")}}
                       for i, p in self._log.proposals().items()
                       if p["state"] in ("pending", "approved")]
            self._log.write(*entry, "decision", action, shown, decision="allowed",
                            reason=f"{len(waiting)} waiting")
            return answer(200, "allowed", "read only", result=waiting)

        proposal = request.approval_id and self._log.proposal(request.approval_id)
        if not proposal:
            return deny(404, "no such proposal")
        if request.action == "show":
            return self._show(entry, action, shown, proposal, answer)

        if person in (proposal["requester"], self._policy.requester(proposal["agent"])):
            return deny(403, "the requester can't decide on their own agent's payment")
        if request.action == "reject":
            state = self._log.move(request.approval_id, ("pending", "approved"),
                                   (*entry, "approval", action, shown), "rejected", "rejected by an approver")
            return deny(409, f"the proposal is {state}") if state else answer(
                200, "rejected", "rejected by an approver")
        if request.action == "approve":
            if proposal["state"] != "pending":
                return deny(409, f"the proposal is {proposal['state']}")
            # The code is shown next to the details, and changes if they do.
            if not secrets.compare_digest((request.code or "").encode(),
                                          self._code(proposal["payment"]).encode()):
                return deny(409, "the code doesn't match this payment. Look at it again")
            covered = {**shown, **{f: proposal["payment"][f] for f in (*COVERED, "payment_sha256")}}
            state = self._log.move(request.approval_id, ("pending",),
                                   (*entry, "approval", action, covered),
                                   "approved", "approved by a person who didn't request it")
            if state:
                return deny(409, f"the proposal is {state}")
        elif proposal["state"] != "approved":
            return deny(409, f"the proposal is {proposal['state']}")
        return self._pay(entry, action, shown, request.approval_id, proposal, answer)

    @staticmethod
    def _code(payment):
        return payment["payment_sha256"][:CODE_LENGTH]

    def _show(self, entry, action, shown, proposal, answer):
        """What the approver sees: the values in ERPNext now, and the invoice's text."""
        old = proposal["payment"]
        result = {"approval_id": shown["approval_id"], "status": proposal["state"],
                  "requester": proposal["requester"], "agent": proposal["agent"],
                  "expires_at": old["expires_at"]}
        try:
            new, _ = read_payment(self._erp, old["invoice"], self._keyed_hash)
            result["payment"] = {f: v for f, v in new.items() if f != "account_hmac"}
            result["changed"] = self._differences(old, new)
        except ErpRefused as e:
            result["changed"] = [str(e)]
        except ErpUnknown as e:
            self._log.write(*entry, "decision", action, shown, decision="failed", reason=str(e))
            return answer(502, "failed", str(e))
        try:
            result["invoice_text"], _ = read_invoice(
                self._erp, InvoiceParams(invoice=old["invoice"]), None)
        except (ErpRefused, ErpUnknown) as e:
            self._log.write(*entry, "decision", action, shown, decision="failed", reason=str(e))
            return answer(502, "failed", str(e))
        if proposal["state"] == "pending" and not result["changed"]:
            result["code"] = self._code(old)
        self._log.write(*entry, "decision", action, shown, decision="allowed", reason="read only")
        return answer(200, "allowed", "read only", result=result)

    @staticmethod
    def _differences(old, new):
        return [f for f in COVERED if old[f] != new[f]] or (
            [] if old["payment_sha256"] == new["payment_sha256"] else ["payment"])

    def _pay(self, entry, action, shown, approval_id, proposal, answer):
        """Re-check an approved payment against ERPNext, then pay it."""
        def move(allowed_state, stage, decision, reason):
            return self._log.move(approval_id, (allowed_state,), (*entry, stage, action, shown),
                                  decision, reason)

        with self._one_payment_at_a_time:
            try:
                now, ledger = read_payment(self._erp, proposal["payment"]["invoice"],
                                           self._keyed_hash)
                changed = self._differences(proposal["payment"], now)
                problem = f"changed since it was proposed: {', '.join(changed)}" if changed else None
            except ErpRefused as e:
                problem = str(e)
            except ErpUnknown as e:
                self._log.write(*entry, "result", action, shown, decision="failed",
                                reason=f"re-check failed: {e}", approval=approval_id)
                return answer(502, "approved", "not paid: ERPNext couldn't be re-checked. "
                              "The approval still stands; use pay to try again")
            if not problem and not self._policy.allows(proposal["agent"], PROPOSE):
                problem = "the policy no longer allows this agent to propose payments"
            if problem:
                state = move("approved", "approval", "cancelled", problem)
                return answer(409, state or "cancelled", problem)

            state = move("approved", "payment", "started", "re-checked against ERPNext")
            if state:
                return answer(409, "denied", f"the proposal is {state}")
            try:
                payment = self._erp.create("Payment Entry", {
                    # Created already submitted, in one call, so no draft can be left behind.
                    "docstatus": 1, "payment_type": "Pay", "company": COMPANY,
                    "party_type": "Supplier", "party": now["supplier"],
                    "party_bank_account": now["bank_account"],
                    "paid_from": PAY_FROM, "paid_to": ledger,
                    "paid_amount": now["amount"], "received_amount": now["amount"],
                    "source_exchange_rate": 1, "target_exchange_rate": 1,
                    # Links the ERPNext payment to its approval in the log.
                    "reference_no": approval_id,
                    "reference_date": datetime.now(timezone.utc).date().isoformat(),
                    "references": [{"reference_doctype": "Purchase Invoice",
                                    "reference_name": now["invoice"],
                                    "allocated_amount": now["amount"]}],
                })["name"]
            except ErpRefused as e:
                move("paying", "payment", "failed", str(e))
                return answer(422, "failed", str(e))
            except ErpUnknown as e:
                move("paying", "payment", "unknown", str(e))
                return answer(502, "unknown", f"{e}; the outcome is unknown")
            move("paying", "payment", "succeeded", payment)
        return answer(200, "paid", "approved and paid", payment=payment, approval_id=approval_id)
