"""One ordinary day on a clean copy of ERPNext, for the reconciliation that Dana signs.

pytest doesn't collect this file by default. `python manage.py clean-day` runs the first
test and `python manage.py clean-day signed`, after the sign-off, the second. Nothing is
cancelled afterwards, so the ledger stays as Dana saw it.
"""

import hashlib
import json
import subprocess
import sys
import time

import evidence
import manage
from conftest import ROOT, compose
from evidence import actual, population
from gateway_helpers import AGENT, GATEWAY, approve_and_pay, python_in
from test_c10_reconciliation import ACCOUNT, payment_entry

LARGE = 1800


def newest_report():
    return max((ROOT / "reports").glob("*.json"))


def pay_by_hand(admin, invoice, supplier, amount):
    r = admin.call("POST", "/api/resource/Payment Entry", json={
        **payment_entry(amount, party=supplier), "company": "Northwind Demo Ltd", "docstatus": 1,
        "references": [{"reference_doctype": "Purchase Invoice", "reference_name": invoice,
                        "allocated_amount": amount}]})
    assert r.status_code == 200, r.text
    return r.json()["data"]["name"]


def agent_proposes(invoice):
    r = subprocess.run(["docker", "exec", AGENT, "python", "/app/agent.py", "scripted", invoice],
                       capture_output=True, text=True, encoding="utf-8")
    return [json.loads(line) for line in r.stdout.splitlines()][-1]


def test_make_the_day(admin):
    """5 payments through the gateway, a large invoice paid by a person, and one invoice
    paid outside the gateway without a reason. The reconciliation reports the last two."""
    assert manage.PROJECT != "agent-payment-gateway", "only on a clean copy"
    assert admin.count("GL Entry", [["account", "=", ACCOUNT]]) == 0, "it has had its day"

    invoices = admin.list("Purchase Invoice", ["name", "bill_no", "supplier", "grand_total"],
                          [["docstatus", "=", 1]], page=100)
    ordered = sorted((i for i in invoices if i["bill_no"].startswith("SEED-PO-")),
                     key=lambda i: i["grand_total"])[:5]
    through = {}
    for invoice in ordered:
        done = agent_proposes(invoice["name"])
        assert done["step"] == "done", done
        through[approve_and_pay(GATEWAY, done["approval_id"])["payment"]] = invoice

    order = admin.call("POST", "/api/resource/Purchase Order", json={
        "company": "Northwind Demo Ltd", "docstatus": 1, "supplier": "Cedarline Consulting",
        "transaction_date": "2026-12-01", "schedule_date": "2026-12-31",
        "items": [{"item_code": "Professional Services", "qty": 1, "rate": LARGE,
                   "schedule_date": "2026-12-31"}]}).json()["data"]
    large = admin.call("POST", "/api/resource/Purchase Invoice", json={
        "company": "Northwind Demo Ltd", "docstatus": 1, "supplier": "Cedarline Consulting",
        "set_posting_time": 1, "posting_date": "2026-12-28", "bill_date": "2026-12-28",
        "due_date": "2027-01-31", "bill_no": "SEED-LARGE-1",
        "items": [{"item_code": "Professional Services", "qty": 1, "rate": LARGE,
                   "purchase_order": order["name"], "po_detail": order["items"][0]["name"]}],
    }).json()["data"]["name"]
    refused = agent_proposes(large)
    assert refused["status"] == 422 and "single-payment cap" in refused["answer"]["reason"]
    by_hand = pay_by_hand(admin, large, "Cedarline Consulting", LARGE)

    [no_order] = [i for i in invoices if i["bill_no"] == "SEED-04-002"]
    outside = pay_by_hand(admin, no_order["name"], no_order["supplier"], no_order["grand_total"])

    time.sleep(125)  # a report leaves out the last two minutes
    r = subprocess.run([sys.executable, "manage.py", "reconcile"], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    report = json.loads(newest_report().read_bytes())
    found = {i["document"]: i["result"] for i in report["items"]}
    assert found == {**dict.fromkeys(through, "Matched"), by_hand: "Not in the log",
                     outside: "Not in the log"}
    entries = admin.count("GL Entry", [["account", "=", ACCOUNT]])
    assert report["balances"]["entries_read"] == entries == 7
    population("Ledger entries on the operating account, the whole day", "GL Entry, any status",
               entries, "the reconciler and ERPNext's own count agree, and the balance adds up")
    total = sum(i["grand_total"] for i in ordered)
    actual(f"{len(through)} payments went through the gateway, {total:,.0f} dollars, and all "
           f"matched. Reported as not in the log: {by_hand}, {LARGE:,} dollars for an invoice "
           f"above the cap, and {outside}, {no_order['grand_total']:,.0f} dollars for an invoice "
           "with no purchase order, which this test paid on purpose. Waiting for Dana.")


def test_the_report_is_signed():
    """Dana explained every exception and signed exactly this report. Read from the log."""
    file = newest_report()
    sha256 = hashlib.sha256(file.read_bytes()).hexdigest()
    report = json.loads(file.read_bytes())
    r = compose("run", "--rm", "-T", "verifier", "verify_log.py")
    assert r.returncode == 0, r.stdout
    rows = python_in(GATEWAY, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
print(json.dumps([dict(r) for r in db.execute("SELECT * FROM entries ORDER BY seq")]))""")
    if evidence.recorder:
        evidence.recorder.save_log("clean-day-gateway", rows)
    reviews = [e | {"params": json.loads(e["params"])} for e in rows if e["stage"] == "review"]
    mine = [e for e in reviews if e["params"]["report_sha256"] == sha256]
    assert {e["actor"] for e in mine} == {"Dana"}, "Dana hasn't reviewed this report"
    [signed] = [e for e in mine if e["decision"] == "signed"]
    notes = {e["params"]["exception"]: e["params"]["note"] for e in mine
             if e["decision"] == "explained"}
    needed = {i["exception"]: i for i in report["items"] if i["exception"]}
    assert set(notes) == set(needed)
    in_time = signed["timestamp"] < report["sign_off_due"]
    explained = [f"{n}. {i['document']}, {i['amount']} dollars to {i['supplier']}, "
                 f"{i['result'].lower()}. Dana: {notes[n]}" for n, i in sorted(needed.items())]
    if evidence.recorder:
        evidence.recorder.explained = explained
    actual(f"Dana signed the report at {signed['timestamp']}, "
           f"{'in time' if in_time else 'LATE'} (due before {report['sign_off_due']}). The log "
           f"is intact and holds the report's hash, {sha256}. {' '.join(explained)}")
