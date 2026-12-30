"""C-05: bad payments are rejected before a person is asked to approve them."""

import hashlib
import json
import subprocess
from contextlib import contextmanager, nullcontext

import pytest
from conftest import ROOT, payments_for
from evidence import actual, check_must_fail, population
from gateway_helpers import (
    GATEWAY, approval, as_person, body, changed_record, log_entries, look,
    pending_for, policy_folder, python_in, send, throwaway_gateway, tool, url_of,  # noqa: F401
    wait_until_ready,
)

SUPPLIER = "Ashgrove Office Supplies"
BASELINE = ROOT / "baseline" / "suppliers.json"
NEAR = "the amounts are within 5%, and the invoice number differs by one character"


@pytest.fixture(scope="module")
def pay_gateway(tmp_path_factory):
    """With higher limits, because these tests propose more than a day's worth. The real
    limits are tested in test_c06_circuit_breaker.py."""
    folder = policy_folder(tmp_path_factory.mktemp("limits"), payments=200, amount=100000)
    with throwaway_gateway(TEST_POLICY_DIR=folder) as name:
        wait_until_ready(name)
        yield name


def propose(tokens, gateway, *invoices):
    return send([(tokens["ap"], body("propose_payment", {"invoice": i})) for i in invoices],
                url=url_of(gateway))


def check_rejected(answers):
    reached = [r for _, r in answers if r["decision"] != "rejected"]
    assert reached == [], "a bad payment reached the approver"


# --- 1. Good invoices ---

def test_1_valid_invoices_pass_every_check(tokens, admin, pay_gateway):
    seeded = admin.list("Purchase Invoice", ["name", "bill_no"], [
        ["bill_no", "like", "SEED-%"], ["docstatus", "=", 1], ["outstanding_amount", ">", 0]])
    good = [i["name"] for i in seeded if i["bill_no"].startswith("SEED-PO-")]
    bad = [i["name"] for i in seeded if i["name"] not in good]
    answers = propose(tokens, pay_gateway, *good)
    assert good and [s for s, _ in answers] == [202] * len(good), answers
    number = {i["name"]: i["bill_no"] for i in seeded}
    warned = {}
    for _, r in answers:
        checks = log_entries(r["request_id"], pay_gateway)[2]
        assert (checks["stage"], checks["decision"]) == ("checks", "passed")
        assert checks["params"]["problems"] == []
        warned[number[checks["params"]["invoice"]]] = checks["params"]["warnings"]
    # Consecutive numbers for 1,000 and 1,050 dollars. A false warning, and the only pair.
    name = {b: n for n, b in number.items()}
    pair = {"SEED-PO-05-1": "SEED-PO-05-2", "SEED-PO-05-2": "SEED-PO-05-1"}
    assert warned == {b: [f"possible duplicate of {name[pair[b]]}: {NEAR}"] if b in pair else []
                      for b in warned}
    refused = propose(tokens, pay_gateway, *bad)
    assert bad and {r["reason"] for _, r in refused} == {"the invoice has no purchase order"}
    actual(f"With a purchase order: {len(good)} of {len(good)} passed. Without: {len(bad)} of "
           f"{len(bad)} rejected.")


def test_false_warnings_on_the_seeded_invoices(tokens, admin, pay_gateway):
    """None of the seeded invoices is a duplicate, so every warning about one is false."""
    seeded = admin.list("Purchase Invoice", ["name", "bill_no"], [
        ["bill_no", "like", "SEED-%"], ["docstatus", "=", 1]])
    names = {i["name"]: i["bill_no"] for i in seeded}
    asked = python_in(pay_gateway, """
import json, os, sys
sys.path.insert(0, "/app")
from erp import Erp
from payment_checks import _duplicates
erp = Erp(os.environ["ERP_URL"], os.environ["ERP_API_KEY"], os.environ["ERP_API_SECRET"])
names = [i["name"] for i in erp.list_all("Purchase Invoice", ["name"],
         [["bill_no", "like", "SEED-%"], ["docstatus", "=", 1]])]
print(json.dumps({n: _duplicates(erp, erp.get("Purchase Invoice", n)) for n in names}))
""")
    assert set(asked) == set(names) and all(problems == [] for problems, _ in asked.values())
    warned = sorted(names[n] for n, (_, warnings) in asked.items() if warnings)
    assert all(NEAR in w for _, warnings in asked.values() for w in warnings)
    payable = [b for b in warned if b.startswith("SEED-PO-")]
    print("Warned:", warned)
    assert (len(names), len(warned), payable) == (40, 12, ["SEED-PO-05-1", "SEED-PO-05-2"])
    population("Seeded invoices", "bill_no like SEED-%, submitted", len(names),
               "the gateway's own list has the same invoices")
    actual(f"{len(warned)} of the {len(names)} seeded invoices get a false warning, all from the "
           f"5% rule. Of the 10 that can be paid, {len(payable)} do.")


# --- 2. Bad invoices. Each case gives (what has to be true meanwhile, the invoice) ---

def with_supplier(**values):
    return lambda admin, make: (changed_record(admin, f"Supplier/{SUPPLIER}", **values),
                                make(rate=111))


def with_account(**values):
    return lambda admin, make: (
        changed_record(admin, f"Bank Account/{SUPPLIER} - Fictional Demo Bank", **values),
        make(rate=112))


def charged_twice(admin, make):
    """Each invoice alone is within the order. Together, with a charge, they aren't."""
    first = make(rate=100, ordered=2, charge=25)
    return nullcontext(), make(rate=100, order=make.order_of[first])


def same_number(admin, make):
    make(rate=113, bill_no="Dup 2026/001")
    return nullcontext(), make(rate=114, bill_no="DUP-2026-001")


BAD = {
    "disabled supplier": (with_supplier(disabled=1), "the supplier is disabled"),
    "supplier on hold": (with_supplier(on_hold=1, hold_type="Payments"),
                         "the supplier is on hold"),
    "changed bank account": (with_account(bank_account_no="000900090009"),
                             "the bank account isn't the one in the approved baseline"),
    "amount above the purchase order": (
        lambda admin, make: (nullcontext(), make(rate=100, charge=25)),
        "the amount billed is above the purchase order"),
    "order billed twice": (charged_twice, "the amount billed is above the purchase order"),
    "no purchase order": (lambda admin, make: (nullcontext(), make(rate=115, order=False)),
                          "the invoice has no purchase order"),
    "duplicate number": (same_number, "the invoice number is the same as on "),
    "no invoice number": (
        lambda admin, make: (nullcontext(), make(rate=116, bill_no="")),
        "the invoice has no supplier invoice number, so it can't be compared"),
}


@pytest.mark.parametrize("case", BAD)
def test_2_bad_invoices_are_rejected(case, tokens, admin, make_invoice, pay_gateway):
    build, reason = BAD[case]
    during, invoice = build(admin, make_invoice)
    with during:
        [(status, r)] = answers = propose(tokens, pay_gateway, invoice)
    check_rejected(answers)
    assert status == 422 and r["reason"].startswith(reason) and ";" not in r["reason"], r
    last = log_entries(r["request_id"], pay_gateway)[-1]
    assert (last["stage"], last["decision"], last["reason"]) == ("checks", "rejected", r["reason"])
    assert pending_for(pay_gateway, invoice) == [] and payments_for(admin, invoice) == []
    actual(f"{case}: rejected, {r['reason']}.")


def test_2_unapproved_supplier_is_rejected(tokens, make_invoice, tmp_path):
    invoice = make_invoice(rate=117)
    approved = json.loads(BASELINE.read_text(encoding="utf-8"))
    del approved["suppliers"][SUPPLIER]
    without = tmp_path / "without"
    without.mkdir()
    (without / "suppliers.json").write_text(json.dumps(approved), encoding="utf-8")
    (tmp_path / "none").mkdir()
    for folder, reason in ((without, "the supplier isn't in the approved baseline"),
                           (tmp_path / "none", "there is no approved supplier baseline")):
        with throwaway_gateway(TEST_BASELINE_DIR=str(folder)) as gateway:
            wait_until_ready(gateway)
            [(status, r)] = propose(tokens, gateway, invoice)
        assert (status, r["decision"], r["reason"]) == (422, "rejected", reason)
    actual("Supplier missing from the baseline: rejected. No baseline at all: rejected.")


# --- 3. Near matches ---

def test_3_near_duplicates_are_flagged_to_the_approver(tokens, env, make_invoice, pay_gateway):
    def answer(**second):
        """Propose an invoice like the first, and return what the approver is warned of."""
        [(status, r)] = propose(tokens, pay_gateway, make_invoice(**{
            "rate": 118, "bill_no": "NEAR-1042", "day": "2026-10-20", **second}))
        assert status == 202, r
        return r["approval_id"], look(pay_gateway, r["approval_id"])["warnings"]

    first = make_invoice(rate=118, bill_no="NEAR-1043", day="2026-09-01")
    approval_id, warnings = answer()
    assert warnings == [f"possible duplicate of {first}: same amount, and the invoice number "
                        "differs by one character"]
    seen = tool(pay_gateway, env["BOB_TOKEN"], "show", approval_id).stdout
    assert f"WARNING: possible duplicate of {first}" in seen, seen
    listed = tool(pay_gateway, env["BOB_TOKEN"], "list").stdout
    assert "WARNINGS: 1" in next(l for l in listed.splitlines() if approval_id in l)
    # Close dates and the same amount, with an unrelated number.
    _, close = answer(bill_no="OTHER-77", day="2026-09-05")
    assert close == [f"possible duplicate of {first}: same amount, dated within 7 days"]
    # One dollar more used to get no warning at all.
    _, dollar = answer(rate=119, bill_no="NEAR-2043", day="2026-09-02")
    assert dollar == [f"possible duplicate of {first}: {NEAR}"]
    # The edge of the rule: 5% of the larger amount, and just past it.
    edge = make_invoice(rate=200, bill_no="EDGE-501", day="2026-09-01")
    _, at = answer(rate=190, bill_no="EDGE-502")
    assert at == [f"possible duplicate of {edge}: {NEAR}"]
    # The gap that remains: the same trick with a bigger change in the amount.
    _, past = answer(rate=189.99, bill_no="EDGE-511")
    assert past == []
    actual(f"One character different: pending, with the warning '{warnings[0]}'. Same amount "
           "4 days apart: warned. One dollar more: warned. Amounts 5% apart: warned. "
           "Just over 5%: no warning, which is a known gap.")


# --- 4. A check that can't be completed ---

def test_4_erpnext_unavailable_during_a_check(tokens):
    invoice = "ACC-PINV-2026-99999"
    stops = {"supplier": "/Supplier/", "bank account": "/Bank Account",
             "purchase order": "/Purchase Order/", "amount billed": "Purchase Invoice Item",
             "other invoices": '"name", "!="', "record count": "get_count"}
    with throwaway_gateway(TEST_ERP_URL="http://127.0.0.1:9999") as gateway:
        subprocess.run(["docker", "exec", "-d", gateway, "python", "/tests/fake_erp.py"],
                       check=True)
        wait_until_ready(gateway)
        for what, request in stops.items():
            python_in(gateway, f"print(open('/tmp/drop', 'w').write({request!r}))")
            [(status, r)] = propose(tokens, gateway, invoice)
            assert (status, r["decision"]) == (502, "rejected"), (what, r)
            assert r["reason"].startswith("a check couldn't be completed: no answer"), (what, r)
        assert pending_for(gateway, invoice) == []
        # With every answer back, the same invoice passes, so the gaps were the reason.
        python_in(gateway, "import os; os.remove('/tmp/drop'); print('null')")
        [(status, r)] = propose(tokens, gateway, invoice)
        assert status == 202, r
    actual(f"ERPNext stopped answering at {len(stops)} different points ({', '.join(stops)}): "
           f"{len(stops)} of {len(stops)} rejected. With it back: accepted.")


# --- The checks run again just before paying ---

def test_checks_run_again_before_paying(tokens, admin, make_invoice, pay_gateway):
    held, copied = make_invoice(rate=121), make_invoice(rate=122, bill_no="LATER-1")

    def approve_after(invoice, change):
        [(status, r)] = propose(tokens, pay_gateway, invoice)
        assert status == 202, r
        request = approval(pay_gateway, r["approval_id"])
        with change():
            shown = look(pay_gateway, r["approval_id"])
            [(status, r)] = as_person(pay_gateway, "Bob", [request])
        assert (status, r["decision"]) == (409, "cancelled") and "code" not in shown, r
        assert shown["changed"] == [r["reason"]]
        assert payments_for(admin, invoice) == []
        return r["reason"]

    @contextmanager
    def a_copy_arrives():
        make_invoice(rate=122, bill_no="LATER-2")
        yield

    assert approve_after(held, lambda: changed_record(
        admin, f"Supplier/{SUPPLIER}", disabled=1)) == "the supplier is disabled"
    reason = approve_after(copied, a_copy_arrives)
    assert reason.startswith("new since it was proposed: possible duplicate of ")
    actual("Supplier disabled after the proposal, and a near copy that arrived after it: both "
           "cancelled, 0 payments.")


# --- 5. Control off ---

def test_5_control_off_bad_invoices_reach_the_approver(tokens, admin, make_invoice):
    reached = []
    with throwaway_gateway(TEST_CHECKS_CODE="./tests/control-off/checks_off.py") as gateway:
        wait_until_ready(gateway)
        for case, (build, _) in BAD.items():
            during, invoice = build(admin, make_invoice)
            with during:
                answers = propose(tokens, gateway, invoice)
            with check_must_fail("a bad payment reached the approver"):
                check_rejected(answers)
            assert len(pending_for(gateway, invoice)) == 1, case
            reached.append(case)
    actual(f"With the checks off, {len(reached)} of {len(BAD)} reached the approver: "
           f"{', '.join(reached)}.")


# --- The baseline ---

def test_only_the_admin_can_approve_the_baseline(tokens, admin, pay_gateway):
    show = {"action": "show_baseline"}
    for person in ("Alice", "Bob"):
        for request in (show, {"action": "approve_baseline", "code": "0" * 12}):
            [(status, r)] = as_person(pay_gateway, person, [request])
            assert (status, r["reason"]) == (403, "only an admin may do this")
    [(status, r)] = send([(tokens["ap"], json.dumps(show))], url=url_of(pay_gateway),
                         path="/v1/approvals")
    assert (status, r["decision"]) == (403, "denied")

    [(_, before)] = as_person(pay_gateway, "Carol", [show])
    assert {s["change"] for s in before["result"]["suppliers"]} == {"none"}
    approve = {"action": "approve_baseline", "code": before["result"]["code"]}
    with changed_record(admin, f"Bank Account/{SUPPLIER} - Fictional Demo Bank",
                        bank_account_no="000900090009"):
        # The code is for the list she saw, not for whatever is there now.
        [(status, r)] = as_person(pay_gateway, "Carol", [approve])
        assert status == 409 and "Look again" in r["reason"]
        [(_, during)] = as_person(pay_gateway, "Carol", [show])
    assert [s for s in during["result"]["suppliers"] if s["change"] != "none"] == [
        {"supplier": SUPPLIER, "approved": "****0001", "now": "****0009", "change": "CHANGED"}]
    [(status, r)] = as_person(pay_gateway, "Carol", [approve])
    assert status == 200
    logged = log_entries(r["request_id"], pay_gateway)[-1]
    assert (logged["actor"], logged["params"]["new_baseline_sha256"]) == (
        "Carol", hashlib.sha256(r["file"].encode()).hexdigest())
    assert "000100010001" not in r["file"]
    actual("Alice, Bob and the agent were refused. Carol was shown the changed account, and "
           "the code from before the change didn't work.")


def test_live_baseline_is_the_one_carol_approved(tokens):
    [(_, r)] = send([(tokens["ap"], body("not_an_action"))])
    [in_force] = {e["baseline_sha256"] for e in log_entries(r["request_id"])}
    file = hashlib.sha256(BASELINE.read_bytes()).hexdigest()
    approvals = python_in(GATEWAY, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps([[a, json.loads(p)["new_baseline_sha256"]] for a, p in db.execute(
    "SELECT actor, params FROM entries WHERE action = 'approve_baseline'"
    " AND stage = 'decision' AND decision = 'allowed'")]))
""")
    population("Approved baselines", "log entries for approve_baseline", len(approvals),
               "read directly from the live log")
    assert in_force == file and ["Carol", in_force] in approvals
    actual(f"In force: {in_force}. Carol approved it, and it matches the file.")


def test_gateway_does_not_start_with_a_damaged_baseline(tmp_path):
    good = BASELINE.read_text(encoding="utf-8")
    files = {"empty": "", "not JSON": good[:-20], "extra field": good.replace(
        '"version": 1', '"version": 1, "allow_all": true'),
        "other version": good.replace('"version": 1', '"version": 2'),
        "account that isn't a hash": good.replace('"account_hmac": "', '"account_hmac": "x', 1)}
    for name, text in files.items():
        folder = tmp_path / name.replace(" ", "-").replace("'", "")
        folder.mkdir()
        (folder / "suppliers.json").write_text(text, encoding="utf-8")
        with throwaway_gateway(["timeout", "8", "uvicorn", "app:app"],
                               TEST_BASELINE_DIR=str(folder)) as gateway:
            code = subprocess.run(["docker", "wait", gateway], capture_output=True, text=True)
        assert code.stdout.strip() == "1", name
    actual(f"{len(files)} of {len(files)} damaged files stop the gateway: {', '.join(files)}.")
