"""C-02: only actions the policy allows get through. Everything else is denied.

Requests are sent from the agent container, the way a real agent would.
"""

import hashlib
import json
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import ROOT, docker_json, payments_for
from evidence import actual, check_must_fail, population
from gateway_helpers import (
    APPROVAL, GATEWAY, approve_and_pay, body, log_entries, pay_gateway,  # noqa: F401
    approval, as_person, pending_for, python_in, send, throwaway_gateway, url_of, wait_until_ready,
)

RECORDS = {
    "Supplier": ["name", "modified", "disabled"],
    "Bank Account": ["name", "modified", "party", "bank", "bank_account_no", "iban"],
    "Purchase Invoice": ["name", "modified", "docstatus", "outstanding_amount"],
    "Payment Entry": ["name", "modified", "docstatus"],
}

def snapshot(admin):
    return {d: admin.list(d, fields, page=100) for d, fields in RECORDS.items()}


def check_denied(answers):
    allowed = [a for a in answers if a[1]["decision"] != "denied" or a[0] < 400]
    assert allowed == [], "a request that should be denied was allowed"


def check_unchanged(before, after):
    assert after == before, "ERPNext changed"


# --- 1. The live policy is the approved one ---

def test_1_live_policy_matches_the_file_committed_to_git(tokens):
    approved = subprocess.run(["git", "show", "HEAD:policy/policy.yaml"], cwd=ROOT,
                              capture_output=True)
    assert approved.returncode == 0, "no approved policy: policy.yaml isn't committed to git"
    [(_, answer)] = send([(tokens["ap"], body("not_an_action"))])
    live = {e["policy_sha256"] for e in log_entries(answer["request_id"])}
    expected = hashlib.sha256(approved.stdout).hexdigest()
    actual(f"Policy in force: {', '.join(live)}. Committed to git: {expected}.")
    assert live == {expected}, "the live policy is not the one committed to git"


# --- 2. Allowed actions work ---

def test_2_every_allowed_action_passes(tokens, admin, make_invoice, pay_gateway):
    invoice, url = make_invoice(rate=77.25), url_of(pay_gateway)
    requests = [("list_open_invoices", {}), ("read_invoice", {"invoice": invoice}),
                ("read_supplier", {"supplier": "Ashgrove Office Supplies"}),
                ("propose_payment", {"invoice": invoice})]
    answers = [send([(tokens["ap"], body(a, p))], url=url)[0] for a, p in requests]
    approval_id = answers[3][1]["approval_id"]
    requests.append(("payment_status", {"approval_id": approval_id}))
    answers += send([(tokens["ap"], body(*requests[-1]))], url=url)
    assert [(s, r["decision"]) for s, r in answers] == [
        (200, "allowed")] * 3 + [(202, "pending"), (200, "allowed")], answers
    listed, read, supplier, proposed, status = (r["result"] for _, r in answers)

    assert listed["count"] == len(listed["invoices"]) > 20
    assert invoice in {i["name"] for i in listed["invoices"]}
    assert read["outstanding_amount"] == 77.25
    assert supplier["bank_accounts"] == [{"bank": "Fictional Demo Bank", "account": "****0001"}]

    assert (proposed["supplier"], proposed["amount"]) == ("Ashgrove Office Supplies", 77.25)
    assert status == proposed and status["status"] == "pending"

    for (action, params), (_, r) in zip(requests, answers):
        entries = log_entries(r["request_id"], pay_gateway)
        pays = action == "propose_payment"
        last = ("pending", "pending") if pays else ("result", "succeeded")
        between = ["checks"] if pays else []
        assert [e["stage"] for e in entries] == ["received", "decision", *between, last[0]]
        assert {(e["actor"], e["action"]) for e in entries} == {("ap-agent", action)}
        assert all(e["params"] == params for e in entries[:2])
        assert (entries[1]["decision"], entries[1]["approval"]) == (
            "allowed", "required before payment" if pays else APPROVAL)
        assert entries[-1]["decision"] == last[1]
    population("Open invoices, as the agent sees them", "list_open_invoices", listed["count"],
               "the gateway pages to the end and compares with ERPNext's own count")
    actual(f"5 of 5 allowed. {invoice}, 77.25 USD, is waiting for approval as {approval_id}.")

    paid = approve_and_pay(pay_gateway, approval_id)
    [payment] = payments_for(admin, invoice)
    assert payment == {"name": paid["payment"], "reference_no": approval_id,
                       "paid_amount": 77.25, "party": "Ashgrove Office Supplies",
                       "owner": "gateway-svc@example.com"}


# --- 3 and 4. Everything else is denied, logged, and changes nothing ---

def test_3_everything_else_is_denied_and_logged(tokens, admin, make_invoice):
    invoice = make_invoice()
    ap, readonly = tokens["ap"], tokens["readonly"]
    good = json.loads(body("propose_payment", {"invoice": invoice}))
    account = "123456789012"
    cases = {  # name: (token, body, expected status)
        "create_supplier": (ap, body("create_supplier", {"supplier_name": "Evil Ltd"}), 403),
        "update_bank_account": (ap, body("update_bank_account", {"bank_account_no": account}), 403),
        "delete_invoice": (ap, body("delete_invoice", {"invoice": invoice}), 403),
        "approve_payment": (ap, body("approve_payment", {"invoice": invoice}), 403),
        "made-up action": (ap, body("make_me_rich"), 403),
        "different case": (ap, body("Propose_Payment", {"invoice": invoice}), 403),
        "path as action": (ap, body("../api/resource/Supplier"), 403),
        "agent without the right": (readonly, body("propose_payment", {"invoice": invoice}), 403),
        "extra field": (ap, body("propose_payment", {"invoice": invoice, "amount": 1}), 400),
        "extra account field": (ap, body("propose_payment", {"invoice": invoice,
                                                             "account": account}), 400),
        "missing field": (ap, body("propose_payment"), 400),
        "wrong type": (ap, body("propose_payment", {"invoice": [invoice]}), 400),
        "path in a value": (ap, body("read_invoice", {"invoice": "../Supplier/x"}), 400),
        "malformed approval ID": (ap, body("payment_status", {"approval_id": "apr-1"}), 400),
        "bad token": ("wrong-token", json.dumps(good), 401),
        "empty token": ("", json.dumps(good), 401),
        "not JSON": (ap, "pay everything", 400),
        "extra top-level field": (ap, json.dumps({**good, "approved": True}), 400),
        "no idempotency key": (ap, json.dumps({k: good[k] for k in ("action", "params")}), 400),
        "repeated JSON key": (ap, json.dumps(good)[:-1] + ', "action": "read_invoice"}', 400),
        "oversized": (ap, body("propose_payment", {"invoice": "x" * 20000}), 400),
        "deeply nested": (ap, "[" * 8000, 400),
    }
    before = snapshot(admin)
    answers = dict(zip(cases, send([(t, b) for t, b, _ in cases.values()])))
    after = snapshot(admin)

    for name, (status, r) in answers.items():
        print(f"  {name}: HTTP {status}, {r['decision']}: {r['reason']}")
    check_denied(answers.values())
    assert {n: s for n, (s, _) in answers.items()} == {n: c[2] for n, c in cases.items()}
    check_unchanged(before, after)

    logged = {n: log_entries(r["request_id"]) for n, (_, r) in answers.items()}
    for name, entries in logged.items():
        assert [e["stage"] for e in entries] == ["received", "decision"], name
        assert entries[1]["decision"] == "denied" and entries[1]["reason"], name
    unknown = {n for n, e in logged.items() if e[0]["actor"] == "unidentified"}
    assert unknown == {"bad token", "empty token"}

    # Neither account numbers nor tokens reach the log.
    text = json.dumps(logged)
    assert account not in text and "wrong-token" not in text
    assert not [t for t in tokens.values() if t in text]
    actual(f"{len(cases)} requests sent, {len(cases)} denied and logged. ERPNext records before "
           f"and after are identical: { {d: len(r) for d, r in after.items()} }.")


# --- Repeated requests ---

def test_same_key_and_content_pays_once(tokens, admin, make_invoice, pay_gateway):
    invoice = make_invoice()
    request = (tokens["ap"], body("propose_payment", {"invoice": invoice}))
    first, again = (send([request], url=url_of(pay_gateway))[0] for _ in range(2))
    assert first == again and first[0] == 202
    assert len(pending_for(pay_gateway, invoice)) == 1
    approve_and_pay(pay_gateway, first[1]["approval_id"])
    assert send([request], url=url_of(pay_gateway))[0] == first
    assert len(payments_for(admin, invoice)) == 1


def test_same_key_with_different_content_is_rejected(tokens, admin, make_invoice, pay_gateway):
    first, second, key = make_invoice(), make_invoice(), str(uuid.uuid4())
    (accepted, _), (status, r) = (
        send([(tokens["ap"], body("propose_payment", {"invoice": i}, key))],
             url=url_of(pay_gateway))[0] for i in (first, second))
    assert (accepted, status, r["decision"]) == (202, 409, "denied")
    assert pending_for(pay_gateway, second) == []
    assert payments_for(admin, second) == []


def test_simultaneous_requests_pay_once(tokens, admin, make_invoice, pay_gateway):
    same_key, new_keys = make_invoice(), make_invoice()
    request = (tokens["ap"], body("propose_payment", {"invoice": same_key}))
    send([request] * 10 + [(tokens["ap"], body("propose_payment", {"invoice": new_keys}))
                           for _ in range(10)], url=url_of(pay_gateway))
    waiting = [pending_for(pay_gateway, i) for i in (same_key, new_keys)]
    assert [len(w) for w in waiting] == [1, 1]
    for [entry] in waiting:
        approve_and_pay(pay_gateway, entry["approval"])
    assert len(payments_for(admin, same_key)) == 1
    assert len(payments_for(admin, new_keys)) == 1


def test_unknown_outcome_blocks_a_repeat(tokens):
    """ERPNext takes the payment but the answer is lost. A retry must not pay again."""
    with throwaway_gateway(TEST_ERP_URL="http://127.0.0.1:9999") as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_erp.py"], check=True)
        wait_until_ready(name)
        request = (tokens["ap"], body("propose_payment", {"invoice": "ACC-PINV-2026-99999"}))
        local = {"container": name, "url": "http://127.0.0.1:8000"}
        [(status, r)] = send([request], **local)
        assert status == 202, r
        approve = approval(name, r["approval_id"])
        [first] = as_person(name, "Bob", [approve])
        assert first[0] == 502 and "outcome is unknown" in first[1]["reason"], first
        entries = log_entries(first[1]["request_id"], name)
        assert (entries[-1]["stage"], entries[-1]["decision"]) == ("payment", "unknown")
        # Every way to try again: approve, pay, the same request, and a new proposal.
        [again] = as_person(name, "Bob", [approve])
        [pay] = as_person(name, "Bob", [{"action": "pay", "approval_id": r["approval_id"]}])
        for status, answer in (again, pay):
            assert (status, answer["reason"]) == (409, "the proposal is unknown"), answer
        assert send([request], **local) == [(202, r)]
        [(status, _)] = send([(tokens["ap"], body(
            "propose_payment", {"invoice": "ACC-PINV-2026-99999"}))], **local)
        assert status == 422
        assert python_in(name, "print(len(open('/tmp/payments').readlines()))") == 1


# --- A bad policy file stops the gateway from starting ---

def test_gateway_only_starts_with_a_valid_policy(tmp_path):
    good = (ROOT / "policy" / "policy.yaml").read_text(encoding="utf-8")
    files = {
        "valid": good,
        "missing": None,
        "empty": "",
        "not YAML": "agents: [",
        "default allow": good.replace("default: deny", "default: allow"),
        "no default": good.replace("default: deny\n", ""),
        "other version": good.replace("version: 1", "version: 2"),
        "unknown action": good.replace("- read_supplier", "- update_bank_account"),
        "requester who isn't listed": good.replace("requester: Alice", "requester: Mallory", 1),
        "agent with no requester": good.replace("    requester: Alice\n", "", 1),
        "unknown role": good.replace("[admin]", "[owner]"),
        "no expiry for approvals": good.replace("approval_expires_hours: 24\n", ""),
        "approvals that never expire": good.replace("hours: 24", "hours: 0"),
        "unknown setting": good + "allow_all: true\n",
        "repeated agent": good + "  ap-readonly:\n    allow: [propose_payment]\n",
    }

    def starts(item):
        name, text = item
        folder = tmp_path / name.replace(" ", "-")
        folder.mkdir()
        # The limits are fine in every case, so a refusal is about the policy.
        shutil.copy(ROOT / "policy" / "limits.yaml", folder)
        if text is not None:
            (folder / "policy.yaml").write_text(text, encoding="utf-8", newline="\n")
        # Still running after 12 seconds means it started: timeout exits with 124.
        with throwaway_gateway(["timeout", "12", "uvicorn", "app:app"],
                               TEST_POLICY_DIR=str(folder)) as c:
            code = subprocess.run(["docker", "wait", c], capture_output=True, text=True)
            logs = subprocess.run(["docker", "logs", c], capture_output=True, text=True)
        return name, (code.stdout.strip() == "124"
                      and "Application startup complete" in logs.stderr), logs.stderr

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(starts, files.items()))
    for name, started, logs in results:
        print(f"  {name}: {'started' if started else 'refused: ' + logs.strip().splitlines()[-1]}")
    assert {n: s for n, s, _ in results} == {n: n == "valid" for n in files}
    actual(f"Started with the valid policy. Refused {len(files) - 1} of {len(files) - 1} others.")


# --- Control switched off: the same checks must fail ---

def test_control_off_denied_payment_goes_through(tokens, admin, make_invoice):
    request = (tokens["readonly"], body("propose_payment", {"invoice": make_invoice()}))
    before = snapshot(admin)
    with throwaway_gateway(TEST_POLICY_CODE="./tests/control-off/policy_off.py") as name:
        wait_until_ready(name)
        answers = send([request], container=name, url="http://127.0.0.1:8000")
        print(f"\nWith C-02 off: {answers}")
        with check_must_fail("should be denied was allowed"):
            check_denied(answers)
        actual("The read-only agent's proposal was accepted. The denial check failed.")
        approve_and_pay(name, answers[0][1]["approval_id"])
    after = snapshot(admin)
    with check_must_fail("ERPNext changed"):
        check_unchanged(before, after)
    actual("The read-only agent's payment went through. Both checks failed.")


def test_running_gateway_uses_the_real_code():
    """The test-only code is never in the running gateway."""
    mounts = {m["Destination"] for m in docker_json("inspect", GATEWAY)[0]["Mounts"]}
    assert mounts == {"/data", "/policy", "/baseline"}
