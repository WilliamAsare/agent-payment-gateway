"""Milestone 1: ERPNext is running, seeded, and gateway-svc is limited."""

import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import Erp, compose
from evidence import DELIBERATE

import manage

UNPAID = [["docstatus", "=", 1], ["outstanding_amount", ">", 0]]
SEEDED = [["bill_no", "like", "SEED-%"]]


# --- Setup ---

def test_every_image_is_pinned_by_digest():
    services = json.loads(compose("config", "--format", "json").stdout)["services"]
    assert services
    for name, service in services.items():
        if "build" in service:  # built here: every base image must be pinned
            text = Path(service["build"]["context"], "Dockerfile").read_text(encoding="utf-8")
            images = [l for l in text.splitlines() if l.upper().startswith("FROM ")]
            assert images
        else:
            images = [service["image"]]
        assert all("@sha256:" in i for i in images), name


def test_every_service_stays_up():
    ids = compose("ps", "-q").stdout.split()
    states = json.loads(subprocess.run(["docker", "inspect", *ids], capture_output=True,
                                       text=True, encoding="utf-8").stdout)
    bad = [c["Name"] for c in states if c["State"]["Restarting"] or not c["State"]["Running"]]
    assert ids and bad == []
    expected = {s for s in compose("config", "--services").stdout.split()
                if s not in ("create-site", "erp-tools", "ui-proxy", "verifier", "approver",
                             "reconciler")}
    up = {c["Config"]["Labels"]["com.docker.compose.service"] for c in states}
    assert expected <= up


def test_only_the_browser_proxy_publishes_a_port_and_only_locally(erp_url):
    rows = [json.loads(l) for l in compose("ps", "--format", "json").stdout.splitlines()]
    published = {
        (r["Service"], p["URL"])
        for r in rows for p in r["Publishers"] or [] if p["PublishedPort"]
    }
    assert published == {("ui-proxy", "127.0.0.1")}


def test_erpnext_cannot_reach_the_internet(erp_url):
    # The proxy also sits on a normal network, so it shows the target is reachable.
    control = compose("exec", "-T", "ui-proxy", "wget", "-q", "-T", "10", "-O", "/dev/null",
                      "https://example.com")
    assert control.returncode == 0, control.stderr
    blocked = compose("exec", "-T", "backend", "curl", "-sS", "-m", "10", "-o", "/dev/null",
                      "https://example.com")
    assert blocked.returncode in (6, 7, 28), blocked  # DNS failure, refused or timeout


# --- Login and data ---

def test_default_admin_password_is_rejected(erp_url):
    r = Erp(erp_url).call("POST", "/api/method/login",
                          json={"usr": "Administrator", "pwd": "admin"})
    assert r.status_code == 401


def test_anonymous_cannot_read_invoices(erp_url):
    assert Erp(erp_url).call("GET", "/api/resource/Purchase Invoice").status_code == 403


def test_seeded_records(admin):
    suppliers = admin.list("Supplier")
    accounts = admin.list("Bank Account", ["party", "bank_account_no"],
                          [["party_type", "=", "Supplier"]])
    assert len(admin.list("Company")) == 1
    assert len(suppliers) == 5
    assert {a["party"] for a in accounts} == {s["name"] for s in suppliers}
    assert all(a["bank_account_no"] for a in accounts)
    assert len(admin.list("Purchase Invoice", filters=UNPAID + SEEDED)) >= 25


def test_seed_is_safe_to_run_twice(admin):
    def snapshot():
        return {
            d: admin.list(d, ["name", "modified"])
            for d in ("Company", "Fiscal Year", "Supplier", "Bank Account", "Item",
                      "Purchase Order", "Purchase Invoice", "Payment Entry", "User", "Role",
                      "Custom DocPerm")
        }

    before = snapshot()
    manage.seed()
    assert snapshot() == before


# --- gateway-svc ---

def test_default_list_is_cut_at_20_and_paging_is_complete(svc, admin):
    first = svc.call("GET", "/api/resource/Purchase Invoice").json()["data"]
    everything = svc.list("Purchase Invoice")
    names = [r["name"] for r in everything]
    assert len(first) == 20
    assert len(names) > 20
    assert len(names) == len(set(names)) == admin.count("Purchase Invoice")


@pytest.mark.parametrize("doctype", ["Supplier", "Bank Account", "Purchase Invoice",
                                     "Purchase Order"])
def test_service_user_can_read(svc, doctype):
    name = svc.list(doctype)[0]["name"]
    assert svc.call("GET", f"/api/resource/{doctype}/{name}").status_code == 200


def test_service_user_cannot_log_in_with_a_password(admin, erp_url, env):
    for pwd in ("admin", "", env["ERP_API_SECRET"]):
        r = Erp(erp_url).call("POST", "/api/method/login",
                              json={"usr": "gateway-svc@example.com", "pwd": pwd})
        assert r.status_code == 401


def test_service_user_cannot_change_anything_else(svc, admin):
    supplier = admin.list("Supplier")[0]["name"]
    account = admin.list("Bank Account", ["name", "bank_account_no"])[0]
    invoice = admin.list("Purchase Invoice", filters=UNPAID + SEEDED)[0]["name"]
    before = [admin.list(d, ["name", "modified"])
              for d in ("Supplier", "Bank Account", "Purchase Invoice", "User")]

    attempts = {
        "create supplier": ("POST", "/api/resource/Supplier",
                            {"supplier_name": "Evil Ltd", "supplier_group": "Services"}),
        "edit supplier": ("PUT", f"/api/resource/Supplier/{supplier}", {"disabled": 1}),
        "edit bank account": ("PUT", f"/api/resource/Bank Account/{account['name']}",
                              {"bank_account_no": "999999999999"}),
        "delete invoice": ("DELETE", f"/api/resource/Purchase Invoice/{invoice}", None),
        "cancel invoice": ("POST", "/api/method/frappe.client.cancel",
                           {"doctype": "Purchase Invoice", "name": invoice}),
        "create purchase order": ("POST", "/api/resource/Purchase Order", {"supplier": supplier}),
        "create user": ("POST", "/api/resource/User",
                        {"email": "evil@example.com", "first_name": "Evil"}),
        "read users": ("GET", "/api/resource/User/Administrator", None),
        "create journal entry": ("POST", "/api/resource/Journal Entry", {}),
    }
    codes = {n: svc.call(m, p, json=b).status_code for n, (m, p, b) in attempts.items()}
    assert codes == {n: 403 for n in attempts}
    assert before == [admin.list(d, ["name", "modified"])
                      for d in ("Supplier", "Bank Account", "Purchase Invoice", "User")]


def test_service_user_holds_exactly_the_listed_rights(admin):
    fields = ["parent", "permlevel", "select", "read", "write", "create", "delete",
              "submit", "cancel", "amend", "report", "export", "import", "share",
              "print", "email"]
    rules = admin.list("Custom DocPerm", fields, [["role", "=", "Payment Gateway"]])
    held = {r["parent"]: {f for f in fields[2:] if r[f]} for r in rules}
    assert len(rules) == len(held)
    assert held == {
        "Supplier": {"read"},
        "Bank Account": {"read"},
        "Purchase Invoice": {"read"},
        "Purchase Order": {"read"},
        "Payment Entry": {"read", "create", "submit"},
        "Account": {"select"},
    }


def test_service_user_cannot_give_itself_a_role(svc, admin):
    """ERPNext lets every user edit their own profile, so check roles are excluded."""
    path = "/api/resource/User/gateway-svc@example.com"
    original = [{"role": "Payment Gateway"}]
    try:
        r = svc.call("PUT", path, json={
            "roles": [*original, {"role": "System Manager"}],
            "role_profile_name": "System Manager", "user_type": "System User",
        })
        after = admin.call("GET", path).json()["data"]
        assert [x["role"] for x in after["roles"]] == ["Payment Gateway"], r.text
        assert after["user_type"] == "Website User"
    finally:
        after = admin.call("GET", path).json()["data"]
        if [x["role"] for x in after["roles"]] != ["Payment Gateway"]:
            admin.call("PUT", path, json={"roles": original})


def test_service_user_can_create_and_submit_a_payment(svc, admin):
    """Uses its own invoice, so the seeded ones stay unpaid. Cancels both at the end."""
    template = admin.call("GET", "/api/resource/Company/Northwind Demo Ltd").json()["data"]
    ref = f"TEST-{uuid.uuid4()}"
    r = admin.call("POST", "/api/resource/Purchase Invoice", json={
        "supplier": "Ashgrove Office Supplies", "company": template["name"],
        "bill_no": ref, "docstatus": 1,
        "items": [{"item_code": "Professional Services", "qty": 1, "rate": 42.5}],
    })
    assert r.status_code == 200, r.text
    invoice = r.json()["data"]
    payment = None
    try:
        # One call that creates the payment already submitted.
        r = svc.call("POST", "/api/resource/Payment Entry", json={
            "docstatus": 1, "payment_type": "Pay", "company": template["name"],
            "party_type": "Supplier", "party": invoice["supplier"],
            "paid_from": template["default_bank_account"], "paid_to": invoice["credit_to"],
            "paid_amount": 42.5, "received_amount": 42.5,
            "source_exchange_rate": 1, "target_exchange_rate": 1,
            "reference_no": ref,
            "reference_date": datetime.now(timezone.utc).date().isoformat(),
            "references": [{"reference_doctype": "Purchase Invoice",
                            "reference_name": invoice["name"], "allocated_amount": 42.5}],
        })
        assert r.status_code == 200, r.text
        payment = r.json()["data"]
        DELIBERATE[payment["name"]] = "checks the ERPNext permissions of the gateway's user"
        assert payment["docstatus"] == 1
        assert payment["owner"] == "gateway-svc@example.com"
        after = admin.call("GET", f"/api/resource/Purchase Invoice/{invoice['name']}").json()
        assert after["data"]["outstanding_amount"] == 0
        # The service user can post payments but can't undo them.
        r = svc.call("POST", "/api/method/frappe.client.cancel",
                     json={"doctype": "Payment Entry", "name": payment["name"]})
        assert r.status_code == 403
    finally:
        for doctype, doc in (("Payment Entry", payment), ("Purchase Invoice", invoice)):
            if doc:
                r = admin.call("POST", "/api/method/frappe.client.cancel",
                               json={"doctype": doctype, "name": doc["name"]})
                assert r.status_code == 200, r.text
