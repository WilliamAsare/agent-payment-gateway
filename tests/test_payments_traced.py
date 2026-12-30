"""C-04, test 7: every payment traces back to an approval made before it.

pytest runs the files in alphabetical order, so this one comes last and covers every
payment the other tests made.
"""

import json
from datetime import datetime, timedelta, timezone

from evidence import DELIBERATE, actual, population
from gateway_helpers import (
    GATEWAY, THROWAWAY_LOGS, approve_and_pay, body, python_in, send, throwaway_gateway, url_of,
    wait_until_ready,
)

RUN_STARTED = datetime.now(timezone.utc)
# Paid in phase 1 on the author's system, before approvals existed.
BEFORE_THE_CONTROL = {"ACC-PAY-2026-00029", "ACC-PAY-2026-00093"}
APPROVERS = {"Alice", "Bob"}


def why_untraced(payment, entries, offset):
    """Returns None if the payment has a good approval, or what is wrong."""
    mine = [e for e in entries if e["approval"] == payment["reference_no"]]
    steps = {(e["stage"], e["decision"]): e for e in mine}
    try:
        pending, approved, started, done = (steps[s] for s in (
            ("pending", "pending"), ("approval", "approved"),
            ("payment", "started"), ("payment", "succeeded")))
    except KeyError as e:
        return f"no {e} entry in any log"
    asked, agreed = json.loads(pending["params"]), json.loads(approved["params"])
    created = datetime.fromisoformat(payment["creation"]).replace(tzinfo=timezone.utc) - offset
    checks = {
        "approved by an approver": approved["actor"] in APPROVERS,
        "approver isn't the requester": pending["requester"] not in (None, approved["actor"]),
        "entries in order": pending["seq"] < approved["seq"] < started["seq"] < done["seq"],
        "approved before the payment": datetime.fromisoformat(approved["timestamp"]) < created,
        "same payment approved as proposed": agreed.get("payment_sha256") == asked["payment_sha256"],
        "log names this payment": done["reason"] == payment["name"],
        "supplier, amount and account match": (
            agreed.get("supplier"), agreed.get("amount"), agreed.get("bank_account")) == (
            payment["party"], payment["paid_amount"], payment["party_bank_account"]),
        "invoice matches": payment["invoices"] == [agreed["invoice"]],
    }
    return ", ".join(f"not: {name}" for name, ok in checks.items() if not ok) or None


def test_7_every_payment_traces_to_an_earlier_approval(tokens, admin, make_invoice):
    # One of its own, so that it also means something when run alone.
    invoice = make_invoice(rate=57)
    made = admin.call("GET", f"/api/resource/Purchase Invoice/{invoice}").json()["data"]
    # ERPNext writes local time without a zone. Work out its distance from UTC.
    ahead = datetime.fromisoformat(made["creation"]) - datetime.now(timezone.utc).replace(tzinfo=None)
    offset = timedelta(minutes=15 * round(ahead / timedelta(minutes=15)))
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        [(_, r)] = send([(tokens["ap"], body("propose_payment", {"invoice": invoice}))],
                        url=url_of(gateway))
        approve_and_pay(gateway, r["approval_id"])

    live = python_in(GATEWAY, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
print(json.dumps([dict(r) for r in db.execute("SELECT * FROM entries ORDER BY seq")]))
""")
    entries = [e for log in (live, *THROWAWAY_LOGS.values()) for e in log]

    every = admin.list("Payment Entry", [
        "name", "creation", "docstatus", "reference_no", "party", "paid_amount",
        "party_bank_account"], [["owner", "=", "gateway-svc@example.com"]], page=100)
    run_started = (RUN_STARTED + offset).replace(tzinfo=None)
    # Everything that counts today, and everything this run made, even if since cancelled.
    chosen = [p for p in every if p["docstatus"] == 1
              or datetime.fromisoformat(p["creation"]) >= run_started]
    for p in chosen:
        record = admin.call("GET", f"/api/resource/Payment Entry/{p['name']}").json()["data"]
        p["invoices"] = [i["reference_name"] for i in record["references"]]
    untraced = {p["name"]: why for p in chosen if (why := why_untraced(p, entries, offset))}
    names = {p["name"] for p in chosen}
    old = BEFORE_THE_CONTROL & names
    print(json.dumps({"untraced": untraced, "deliberate": DELIBERATE}, indent=1))
    population("Payments by the gateway's user", "Payment Entry, any status", len(every),
               f"{len(chosen)} are submitted or were made in this run. The other "
               f"{len(every) - len(chosen)} are cancelled test payments from earlier runs")

    assert set(untraced) == old | (set(DELIBERATE) & names), untraced
    assert set(DELIBERATE) <= names
    # The other way round: every payment in a log is one of these payments.
    logged = {e["reason"] for e in entries if (e["stage"], e["decision"]) == ("payment", "succeeded")}
    assert logged == names - set(untraced) | (logged & set(DELIBERATE))
    actual(f"{len(chosen)} payments checked, all of them. {len(chosen) - len(untraced)} trace to "
           f"an approval made before them. Not traced, as expected: {len(old)} from phase 1 and "
           f"{len(DELIBERATE)} made by control-off and permission tests.")
