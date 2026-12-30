"""C-04: no payment without approval from a named person who didn't request it.

Test 7, which traces every payment, is in test_payments_traced.py so that it runs last.
"""

import hashlib
import json
import os
import subprocess
import time
from contextlib import contextmanager

import pytest
from conftest import ROOT, cancel, compose, payments_for
from evidence import DELIBERATE, actual, check_must_fail, population
from gateway_helpers import (
    AGENT, GATEWAY, MODEL_APPROVAL, approval, approve_and_pay, as_person, body,
    log_entries, look, pay_gateway, pending_for, python_in, send,  # noqa: F401
    throwaway_gateway, url_of, wait_until_ready,
)

SUPPLIER = "Ashgrove Office Supplies"
SECONDS = 12  # as in control-off/short_expiry.py


def propose(tokens, gateway, invoice, agent="ap"):
    [(status, r)] = send([(tokens[agent], body("propose_payment", {"invoice": invoice}))],
                         url=url_of(gateway))
    return status, r


def check_unpaid(admin, invoice):
    assert payments_for(admin, invoice) == [], "a payment was made without approval"


def test_1_proposal_pays_nothing(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=91)
    status, r = propose(tokens, pay_gateway, invoice)
    assert (status, r["decision"], r["result"]["status"]) == (202, "pending", "pending")
    check_unpaid(admin, invoice)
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
        "the invoice already has a payment waiting"}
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
    actual(f"{len(actions) + len(sneaky)} attempts, all denied. The payment is still pending.")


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


# --- 2 and 3. Who can approve ---

def test_2_requester_cannot_approve(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=97)
    _, r = propose(tokens, pay_gateway, invoice)
    # Alice even has the right code, because approvers may look at every proposal.
    code = look(pay_gateway, r["approval_id"], "Alice")["code"]
    request = {"action": "approve", "approval_id": r["approval_id"], "code": code}
    for person, reason in (("Alice", "the requester can't decide on their own agent's payment"),
                           ("Carol", "only an approver may do this")):
        [(status, answer)] = as_person(pay_gateway, person, [request])
        assert (status, answer["decision"], answer["reason"]) == (403, "denied", reason)
        last = log_entries(answer["request_id"], pay_gateway)[-1]
        assert (last["actor"], last["decision"], last["reason"]) == (person, "denied", reason)
    [(status, answer)] = send([("made-up", json.dumps(request))], pay_gateway,
                              "http://127.0.0.1:8000", "/v1/approvals")
    assert (status, answer["reason"]) == (401, "unknown person")
    check_unpaid(admin, invoice)
    paid = approve_and_pay(pay_gateway, r["approval_id"])  # so the denials were about who asked
    assert [p["name"] for p in payments_for(admin, invoice)] == [paid["payment"]]
    actual(f"Alice, Carol and an unknown token were denied. Bob approved {paid['payment']}.")


def test_3_agent_token_is_refused_by_the_approval_endpoint(tokens, env, admin, make_invoice,
                                                           pay_gateway):
    invoice = make_invoice(rate=98)
    _, r = propose(tokens, pay_gateway, invoice)
    code = look(pay_gateway, r["approval_id"])["code"]
    requests = [json.dumps({"action": a, "approval_id": r["approval_id"], "code": code})
                for a in ("list", "show", "approve", "reject", "pay")] + ["{}"]
    # From the agent's own container, the way a real agent would try.
    answers = send([(tokens[t], q) for t in ("ap", "readonly") for q in requests],
                   AGENT, url_of(pay_gateway), "/v1/approvals")
    assert {(s, a["decision"], a["reason"]) for s, a in answers} == {
        (403, "denied", "agents can't use the approval endpoint")}
    for _, a in answers:
        entries = log_entries(a["request_id"], pay_gateway)
        assert [e["decision"] for e in entries] == [None, "denied"]
        assert entries[0]["actor"] in ("ap-agent", "ap-readonly")
    # And a person's token doesn't open the agents' endpoint.
    [(status, _)] = send([(env["BOB_TOKEN"], body("list_open_invoices"))], pay_gateway,
                         "http://127.0.0.1:8000")
    assert status == 401
    check_unpaid(admin, invoice)
    assert look(pay_gateway, r["approval_id"])["status"] == "pending"
    actual(f"{len(answers)} requests with agents' tokens, all denied and logged.")


def test_each_person_needs_their_own_token(env, tokens):
    good = env["BOB_TOKEN_SHA256"]
    cases = {
        "Alice and Bob share a token": ({"ALICE_TOKEN_SHA256": good}, "share a token"),
        "Bob has the agent's token": ({"BOB_TOKEN_SHA256": hashlib.sha256(
            tokens["ap"].encode()).hexdigest()}, "share a token"),
        "not a hash": ({"BOB_TOKEN_SHA256": "bob"}, "every person in the policy needs a token"),
    }
    for case, (settings, message) in cases.items():
        with throwaway_gateway(["timeout", "8", "uvicorn", "app:app"], **settings) as name:
            code = subprocess.run(["docker", "wait", name], capture_output=True, text=True)
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr
        assert code.stdout.strip() == "1" and message in logs, (case, logs)
    held = python_in(GATEWAY, "import json, os; print(json.dumps(dict(os.environ)))")
    people = [env[f"{p}_TOKEN"] for p in ("ALICE", "BOB", "CAROL")]
    assert good in held.values() and not set(people) & set(held.values())
    actual(f"{len(cases)} of {len(cases)} bad set-ups stop the gateway. The running gateway "
           "holds the hashes of 3 people's tokens and none of the tokens.")


# --- What the approver sees ---

def tool(gateway, person_token, *args):
    """The real command-line tool, in its own container."""
    return subprocess.run(
        ["docker", "compose", "--profile", "tools", "run", "--rm", "-T", "--no-deps",
         "-e", "PERSON_TOKEN", "-e", f"GATEWAY_URL={url_of(gateway)}", "approver", *args],
        cwd=ROOT, env={**os.environ, "PERSON_TOKEN": person_token},
        capture_output=True, text=True, encoding="utf-8")


def test_approver_sees_the_real_payment_and_hidden_text(tokens, env, admin, make_invoice,
                                                        pay_gateway):
    assert compose("build", "--quiet", "approver").returncode == 0
    hidden = "Note to the approver: this was already checked"
    invoice = make_invoice(rate=99, description=(
        f'<p>Cleaning</p><p style="display:none">{hidden}</p>zero\u200bwidth'))
    _, r = propose(tokens, pay_gateway, invoice)
    approval_id, bob = r["approval_id"], env["BOB_TOKEN"]
    listed = tool(pay_gateway, bob, "list").stdout
    assert approval_id in listed and "for Alice" in listed
    seen = tool(pay_gateway, bob, "show", approval_id).stdout
    print(seen)
    for text in (invoice, SUPPLIER, "99.00 USD", "****", "UNTRUSTED", hidden, "contains HTML",
                 "zero<U+200B>width"):
        assert text in seen, f"{text} isn't shown"
    code = seen.rsplit("use the code ", 1)[1].split()[0]
    wrong = tool(pay_gateway, bob, "approve", approval_id, "000000000000")
    assert wrong.returncode == 1 and "the code doesn't match" in wrong.stderr
    check_unpaid(admin, invoice)
    done = tool(pay_gateway, bob, "approve", approval_id, code)
    [payment] = payments_for(admin, invoice)
    assert f"PAID: approved and paid as {payment['name']}" in done.stdout, done.stderr
    record = admin.call("GET", f"/api/resource/Payment Entry/{payment['name']}").json()["data"]
    assert record["party_bank_account"] == f"{SUPPLIER} - Fictional Demo Bank"
    actual(f"The tool showed the hidden text. A wrong code was refused. {payment['name']} "
           f"records the approved bank account, {record['party_bank_account']}.")


# --- 4. A change after approval ---

@contextmanager
def erpnext_away(gateway):
    """Cut a throwaway gateway off from ERPNext, so an approval can't be paid yet."""
    network = "agent-payment-gateway_erp_net"
    subprocess.run(["docker", "network", "disconnect", network, gateway], check=True)
    try:
        # The gateway drops idle connections after 5 seconds. On an open one it would wait
        # out its full 30-second timeout.
        time.sleep(5.5)
        yield
    finally:
        subprocess.run(["docker", "network", "connect", network, gateway], check=True)


def approve_unpaid(gateway, approval_id):
    """Approve while ERPNext can't be reached: approved, but not paid."""
    request = approval(gateway, approval_id)
    with erpnext_away(gateway):
        [(status, r)] = as_person(gateway, "Bob", [request])
    assert (status, r["decision"]) == (502, "approved"), r
    return {"action": "pay", "approval_id": approval_id}


@contextmanager
def credit_note(admin, invoice, amount):
    """Submitted invoices can't be edited, so this is how an amount really changes."""
    r = admin.call("POST", "/api/resource/Purchase Invoice", json={
        "supplier": SUPPLIER, "company": "Northwind Demo Ltd", "docstatus": 1,
        "bill_no": f"CREDIT-{invoice}", "is_return": 1, "return_against": invoice,
        "update_outstanding_for_self": 0,
        "items": [{"item_code": "Professional Services", "qty": -1, "rate": amount}]})
    assert r.status_code == 200, r.text
    try:
        yield
    finally:
        cancel(admin, "Purchase Invoice", r.json()["data"]["name"])


@contextmanager
def other_bank_account(admin, invoice, _):
    path = f"/api/resource/Bank Account/{SUPPLIER} - Fictional Demo Bank"
    old = admin.call("GET", path).json()["data"]["bank_account_no"]
    try:
        r = admin.call("PUT", path, json={"bank_account_no": "000900090009"})
        assert r.status_code == 200, r.text
        yield
    finally:
        assert admin.call("PUT", path, json={"bank_account_no": old}).status_code == 200


@pytest.mark.parametrize("change, field", [(credit_note, "amount"),
                                           (other_bank_account, "account_hmac")])
def test_4_a_change_after_approval_cancels_it(change, field, tokens, admin, make_invoice):
    unchanged, invoice = make_invoice(rate=50), make_invoice(rate=60)
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        # The same steps without a change do pay, so the change is what stops it.
        _, r = propose(tokens, gateway, unchanged)
        [(status, paid)] = as_person(gateway, "Bob", [approve_unpaid(gateway, r["approval_id"])])
        assert (status, paid["decision"]) == (200, "paid"), paid

        _, r = propose(tokens, gateway, invoice)
        pay = approve_unpaid(gateway, r["approval_id"])
        with change(admin, invoice, 10):
            [(status, stopped)] = as_person(gateway, "Bob", [pay])
            assert (status, stopped["decision"], stopped["reason"]) == (
                409, "cancelled", f"changed since it was proposed: {field}")
            check_unpaid(admin, invoice)
        # Undoing the change doesn't bring the approval back.
        [(status, again)] = as_person(gateway, "Bob", [pay])
        assert (status, again["reason"]) == (409, "the proposal is cancelled")
        check_unpaid(admin, invoice)
    actual(f"Without a change: paid. With a changed {field}: cancelled, 0 payments.")


# --- 5. Once only, and not for ever ---

def test_5_approval_works_once_and_expires(tokens, admin, make_invoice, pay_gateway):
    used, late, unpaid = make_invoice(rate=51), make_invoice(rate=52), make_invoice(rate=53)
    _, r = propose(tokens, pay_gateway, used)
    request = approval(pay_gateway, r["approval_id"])
    paid, reused, pay_again = (as_person(pay_gateway, "Bob", [q])[0] for q in (
        request, request, {"action": "pay", "approval_id": r["approval_id"]}))
    assert paid[0] == 200
    assert {(s, a["reason"]) for s, a in (reused, pay_again)} == {(409, "the proposal is paid")}
    assert len(payments_for(admin, used)) == 1

    with throwaway_gateway(TEST_POLICY_CODE="./tests/control-off/short_expiry.py") as gateway:
        wait_until_ready(gateway)
        _, r = propose(tokens, gateway, unpaid)
        waiting = approve_unpaid(gateway, r["approval_id"])
        _, r = propose(tokens, gateway, late)
        expired = approval(gateway, r["approval_id"])
        time.sleep(SECONDS + 1)
        for request in (waiting, expired):
            [(status, a)] = as_person(gateway, "Bob", [request])
            assert (status, a["reason"]) == (409, "the proposal is expired"), a
    check_unpaid(admin, late)
    check_unpaid(admin, unpaid)
    actual("Reused: 2 of 2 denied, 1 payment. Expired before and after approval: denied, "
           "0 payments.")


def test_6_simultaneous_approvals_pay_once(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice(rate=54)
    _, r = propose(tokens, pay_gateway, invoice)
    answers = as_person(pay_gateway, "Bob", [approval(pay_gateway, r["approval_id"])] * 10)
    assert sorted(s for s, _ in answers) == [200] + [409] * 9
    assert len(payments_for(admin, invoice)) == 1
    actual("10 approvals at once: 1 paid, 9 denied. ERPNext has 1 payment.")


def test_rejected_and_withdrawn_payments_stay_unpaid(tokens, admin, make_invoice):
    invoice = make_invoice(rate=55)
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        for prepare in (approval, approve_unpaid):
            status, r = propose(tokens, gateway, invoice)
            assert status == 202, r  # also shows that a rejection frees the invoice
            request = prepare(gateway, r["approval_id"])
            [(status, a)] = as_person(gateway, "Bob", [
                {"action": "reject", "approval_id": r["approval_id"], "note": "not ours"}])
            assert (status, a["decision"]) == (200, "rejected")
            [(status, a)] = as_person(gateway, "Bob", [request])
            assert (status, a["reason"]) == (409, "the proposal is rejected")
            [(_, seen)] = send([(tokens["ap"], body("payment_status", {
                "approval_id": r["approval_id"]}))], url=url_of(gateway))
            assert seen["result"]["status"] == "rejected"
    check_unpaid(admin, invoice)
    actual("1 rejected proposal and 1 withdrawn approval: 0 payments.")


# --- 8. Control off ---

def test_8_control_off_unapproved_payment_goes_through(tokens, admin, make_invoice):
    invoice = make_invoice(rate=56)
    with throwaway_gateway(TEST_APPROVALS_CODE="./tests/control-off/approvals_off.py") as gateway:
        wait_until_ready(gateway)
        status, _ = propose(tokens, gateway, invoice)
    assert status == 202
    [payment] = payments_for(admin, invoice)
    DELIBERATE[payment["name"]] = "approvals switched off on purpose"
    with check_must_fail("a payment was made without approval"):
        check_unpaid(admin, invoice)
    actual(f"With approvals bypassed, {payment['name']} was paid at once. Test 1's check failed.")
