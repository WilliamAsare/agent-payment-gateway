"""C-04: a payment needs approval from a named person who didn't request it.

The log's entries are the only record of a proposal's state, so there is nothing
else to tamper with. Each change of state is checked and logged in one step, which
is what makes an approval work only once.

    pending -> approved -> paying -> paid, failed or unknown
    pending or approved -> rejected, or expired
    approved -> cancelled, if anything changed
"""

import hashlib
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

import baseline as baselines
from actions import PROPOSE, InvoiceParams, read_invoice
from erp import ErpRefused, ErpUnknown
from payment_checks import check
from proposals import COMPANY, COVERED, read_payment

PAY_FROM = "Operating Account - NDL"
CODE_LENGTH = 12

ApprovalId = Annotated[str, StringConstraints(pattern=r"^apr-[0-9a-f]{32}$")]


class PersonRequest(BaseModel):
    """What an approver can send."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["list", "show", "approve", "reject", "pay",
                    "show_baseline", "approve_baseline", "show_breaker", "reset_breaker"]
    approval_id: ApprovalId | None = None
    code: Annotated[str, StringConstraints(max_length=64)] | None = None
    note: Annotated[str, StringConstraints(max_length=200)] | None = None

    @property
    def label(self):
        """The action's name in the log."""
        return self.action if "_" in self.action else f"{self.action}_payment"

    @property
    def shown(self):
        return {"approval_id": self.approval_id}


class Approvals:
    def __init__(self, log, erp, policy, baseline, keyed_hash, limits):
        self._log, self._erp, self._policy = log, erp, policy
        self._baseline, self._keyed_hash, self._limits = baseline, keyed_hash, limits
        self._one_payment_at_a_time = threading.Lock()

    # --- For agents ---

    def propose(self, entry, params, shown):
        """Check a payment and log it as waiting for approval. Nothing is paid here."""
        request_id = entry[0]
        approval_id = "apr-" + secrets.token_hex(16)

        def refuse(reason, status=429, **found):
            """A limit stopped it. 429 is the circuit breaker."""
            response = {"request_id": request_id, "decision": "denied", "reason": reason}
            self._log.finish((*entry, "limits", PROPOSE, {**shown, **found}), "refused", reason,
                             None, {"status": status, "body": response})
            return status, response

        if stopped := self._log.tripped():
            return refuse(stopped)
        status, warnings = 422, []
        try:
            payment, invoice = read_payment(self._erp, params.invoice, self._keyed_hash)
            if large := self._limits.too_large(payment["amount"]):
                # Not counted, and the breaker doesn't trip. The details are logged because
                # a person has to pay this one, outside the gateway.
                return refuse(large, 422, supplier=payment["supplier"], amount=payment["amount"])
            if stopped := self._log.limit_payment((*entry, "limits", PROPOSE, shown), payment):
                return refuse(stopped)
            problems, warnings = check(self._erp, self._baseline, invoice, payment)
        except ErpRefused as e:
            problems = [str(e)]
        except ErpUnknown as e:
            status, problems = 502, [f"a check couldn't be completed: {e}"]
        found = {**shown, "problems": problems, "warnings": warnings}
        if problems:
            response = {"request_id": request_id, "decision": "rejected",
                        "reason": "; ".join(problems)}
            self._log.finish((*entry, "checks", PROPOSE, found), "rejected",
                             response["reason"], None, {"status": status, "body": response})
            return status, response
        self._log.write(*entry, "checks", PROPOSE, found, decision="passed",
                        reason=f"every check passed, {len(warnings)} warnings")

        expires = datetime.now(timezone.utc) + timedelta(
            hours=self._policy.approval_expires_hours)
        payment["expires_at"] = expires.isoformat(timespec="seconds")
        payment["warnings"] = warnings
        response = {"request_id": request_id, "decision": "pending",
                    "reason": "waiting for a person to approve it",
                    "approval_id": approval_id,
                    "result": self._for_agent(approval_id, "pending", payment)}
        problem = self._log.add_pending((*entry, "pending", PROPOSE, payment), approval_id,
                                        {"status": 202, "body": response})
        if not problem:
            return 202, response
        status, problem = problem
        if status == 429:
            return refuse(problem)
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
        action = request.label
        shown = {"approval_id": request.approval_id}
        if request.note:
            shown["note"] = request.note

        def answer(status, decision, reason, **more):
            return status, {"request_id": request_id, "decision": decision, "reason": reason, **more}

        def deny(status, reason):
            self._log.write(*entry, "decision", action, shown, decision="denied", reason=reason)
            return answer(status, "denied", reason)

        if request.action.endswith("_baseline"):
            if "admin" not in roles:
                return deny(403, "only an admin may do this")
            return self._supplier_baseline(entry, action, request, answer, deny)
        if request.action == "reset_breaker":
            if "admin" not in roles:
                return deny(403, "only an admin may do this")
            if not (request.note or "").strip():
                return deny(400, "a reset needs a reason")
            if not self._log.reset_breaker((*entry, "breaker", action, shown)):
                return deny(409, "the circuit breaker isn't tripped")
            return answer(200, "reset", "the 24-hour totals still count")
        if request.action == "show_breaker" and roles:
            self._log.write(*entry, "decision", action, {}, decision="allowed", reason="read only")
            return answer(200, "allowed", "read only", result=self._log.breaker())
        if "approver" not in roles:
            return deny(403, "only an approver may do this")
        if request.action == "list":
            waiting = [{"approval_id": i, "requester": p["requester"], "agent": p["agent"],
                        "status": p["state"], "warnings": len(p["payment"].get("warnings", [])),
                        **{f: p["payment"][f] for f in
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
            new, invoice = read_payment(self._erp, old["invoice"], self._keyed_hash)
            result["payment"] = {f: v for f, v in new.items() if f != "account_hmac"}
            result["changed"], result["warnings"] = self._recheck(old, new, invoice)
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

    def _recheck(self, old, new, invoice):
        """Returns (what stops this payment now, warnings)."""
        if changed := self._differences(old, new):
            return [f"changed since it was proposed: {', '.join(changed)}"], []
        problems, warnings = check(self._erp, self._baseline, invoice, new)
        if large := self._limits.too_large(new["amount"]):  # the cap may have been lowered
            problems = [*problems, large]
        # The approver has to have seen every warning.
        return problems + [f"new since it was proposed: {w}" for w in warnings
                           if w not in old.get("warnings", [])], warnings

    def _supplier_baseline(self, entry, action, request, answer, deny):
        """Show an admin the suppliers in ERPNext, or approve them as the new baseline."""
        try:
            new, left_out = baselines.read_suppliers(self._erp, self._keyed_hash)
        except (ErpRefused, ErpUnknown) as e:
            self._log.write(*entry, "decision", action, {}, decision="failed", reason=str(e))
            return answer(502, "failed", str(e))
        code = baselines.code_for(new)
        if request.action == "show_baseline":
            old = {n: s.model_dump() for n, s in (self._baseline.suppliers or {}).items()}
            rows = [{"supplier": n, "now": new.get(n, {}).get("account_last_four"),
                     "approved": old.get(n, {}).get("account_last_four"),
                     "change": ("new" if n not in old else "removed" if n not in new
                                else "none" if old[n] == new[n] else "CHANGED")}
                    for n in sorted({*old, *new})]
            self._log.write(*entry, "decision", action, {}, decision="allowed",
                            reason="read only")
            return answer(200, "allowed", "read only", result={
                "suppliers": rows, "left_out": left_out, "code": code})
        if not secrets.compare_digest((request.code or "").encode(), code.encode()):
            return deny(409, "the code doesn't match the suppliers now in ERPNext. Look again")
        text = baselines.as_file(entry[1], new)
        # The log ties the file's hash to the admin who approved it.
        self._log.write(*entry, "decision", action, {
            "new_baseline_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "suppliers": len(new)}, decision="allowed", reason="approved by an admin")
        return answer(200, "approved", "takes effect when the gateway restarts", file=text)

    def _pay(self, entry, action, shown, approval_id, proposal, answer):
        """Re-check an approved payment against ERPNext, then pay it."""
        def move(allowed_state, stage, decision, reason):
            return self._log.move(approval_id, (allowed_state,), (*entry, stage, action, shown),
                                  decision, reason)

        with self._one_payment_at_a_time:
            try:
                now, invoice = read_payment(self._erp, proposal["payment"]["invoice"],
                                            self._keyed_hash)
                problem = "; ".join(self._recheck(proposal["payment"], now, invoice)[0])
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
                    "paid_from": PAY_FROM, "paid_to": invoice["credit_to"],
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
