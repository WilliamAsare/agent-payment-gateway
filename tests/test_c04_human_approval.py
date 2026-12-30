"""C-04: no payment without approval from a named person who didn't request it.

Milestone 1 of phase 2 covers the first half: the agent can only ask. Approving
comes in milestone 2.
"""

import json

from conftest import payments_for
from evidence import actual, population
from gateway_helpers import (
    MODEL_APPROVAL, body, log_entries, pay_gateway, pending_for, python_in, send,  # noqa: F401
    throwaway_gateway, url_of, wait_until_ready,
)


def propose(tokens, gateway, invoice, agent="ap"):
    [(status, r)] = send([(tokens[agent], body("propose_payment", {"invoice": invoice}))],
                         url=url_of(gateway))
    return status, r


def test_1_proposal_pays_nothing(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=91)
    status, r = propose(tokens, pay_gateway, invoice)
    assert (status, r["decision"], r["result"]["status"]) == (202, "pending", "pending")
    assert payments_for(admin, invoice) == []
    # Drafts too, because someone could submit one later.
    drafts = admin.list("Payment Entry", ["name"], [
        ["Payment Entry Reference", "reference_name", "=", invoice]])
    assert drafts == []
    left = admin.call("GET", f"/api/resource/Purchase Invoice/{invoice}").json()["data"]
    assert left["outstanding_amount"] == 91
    actual(f"{r['approval_id']} is pending. ERPNext has 0 payments, submitted or draft, and "
           f"{invoice} still owes 91 USD.")


def test_proposal_records_exactly_one_payment(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=92)
    _, r = propose(tokens, pay_gateway, invoice)
    *_, entry = log_entries(r["request_id"], pay_gateway)
    [account] = admin.list("Bank Account", ["name", "bank_account_no"],
                           [["party", "=", "Ashgrove Office Supplies"]])
    p = entry["params"]
    assert (entry["stage"], entry["decision"], entry["approval"]) == (
        "pending", "pending", r["approval_id"])
    assert (p["invoice"], p["supplier"], p["amount"], p["currency"], p["bank_account"]) == (
        invoice, "Ashgrove Office Supplies", 92, "USD", account["name"])
    assert p["account_last_four"] == "****" + account["bank_account_no"][-4:]
    assert len(p["account_hmac"]) == len(p["payment_sha256"]) == 64
    assert account["bank_account_no"] not in json.dumps([r, entry])
    assert "account" not in json.dumps(r)  # the agent isn't told about the account
    actual(f"Logged: {p['invoice']}, {p['supplier']}, {p['amount']} {p['currency']}, "
           f"{p['bank_account']} {p['account_last_four']}.")


def test_agent_sees_only_its_own_proposals(tokens, make_invoice):
    def status(gateway, agent, approval_id):
        [(code, r)] = send([(tokens[agent], body("payment_status", {"approval_id": approval_id}))],
                           url=url_of(gateway))
        return code, r.get("result", {}).get("status"), r.get("error")

    # With the policy off, only the ownership check can stop the second agent.
    with throwaway_gateway(TEST_POLICY_CODE="./tests/control-off/policy_off.py") as gateway:
        wait_until_ready(gateway)
        _, r = propose(tokens, gateway, make_invoice(rate=93))
        mine = status(gateway, "ap", r["approval_id"])
        other = status(gateway, "readonly", r["approval_id"])
        missing = status(gateway, "readonly", "apr-" + "0" * 32)
    assert mine == (200, "pending", None)
    assert other == missing == (422, None, "this agent has no such proposal")
    actual("Its own: pending. Another agent's and a made-up one: the same refusal.")


def test_one_pending_payment_per_invoice(tokens, make_invoice, pay_gateway):
    invoice = make_invoice(rate=94)
    answers = send([(tokens["ap"], body("propose_payment", {"invoice": invoice}))
                    for _ in range(10)], url=url_of(pay_gateway))
    assert sorted(s for s, _ in answers) == [202] + [422] * 9
    assert {r["error"] for s, r in answers if s == 422} == {
        "the invoice already has a payment waiting for approval"}
    waiting = pending_for(pay_gateway, invoice)
    assert len(waiting) == 1
    population("Pending payments for the invoice", "log entries with stage 'pending'",
               len(waiting), "all 10 requests are accounted for: 1 accepted, 9 refused")
    actual("10 proposals at once: 1 pending, 9 refused.")


def test_agent_has_no_way_to_approve(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=95)
    _, r = propose(tokens, pay_gateway, invoice)
    ids = {"approval_id": r["approval_id"]}
    actions = ["approve", "approve_payment", "reject_payment", "execute_payment", "pay",
               "reset_breaker"]
    answers = send([(tokens["ap"], body(a, ids)) for a in actions], url=url_of(pay_gateway))
    assert [(s, a["decision"]) for s, a in answers] == [(403, "denied")] * len(actions)
    sneaky = send([(tokens["ap"], body("propose_payment", {"invoice": invoice, **extra}))
                   for extra in (ids, {"approved": True}, {"approver": "Bob"})],
                  url=url_of(pay_gateway))
    assert [s for s, _ in sneaky] == [400] * 3
    assert payments_for(admin, invoice) == [] and len(pending_for(pay_gateway, invoice)) == 1
    actual(f"{len(actions) + len(sneaky)} attempts, all denied. The payment is still pending. "
           "The approval endpoint itself comes in milestone 2.")


def test_model_calls_need_no_approval(tokens, make_invoice, pay_gateway):
    _, proposed = propose(tokens, pay_gateway, make_invoice(rate=96))
    [(_, read)] = send([(tokens["ap"], body("list_open_invoices"))], url=url_of(pay_gateway))
    text = {a: log_entries(r["request_id"], pay_gateway)[1]["approval"]
            for a, r in (("payment", proposed), ("read", read))}
    assert text == {"payment": "required before payment", "read": "not required: read only"}
    # The wording for model calls is checked where a model is configured, in
    # test_m5_agents.py. Here: the relay can't be confused with a payment.
    assert "payment" not in MODEL_APPROVAL
    actual(f"Payment: {text['payment']}. Read: {text['read']}. Model call: {MODEL_APPROVAL}.")
