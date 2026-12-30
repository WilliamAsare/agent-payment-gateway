import json
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import evidence  # noqa: E402
import manage  # noqa: E402


def pytest_runtest_logstart():
    if evidence.recorder:
        evidence.recorder.start()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    # One record per test: from the test itself, or from a setup that failed.
    # A failed cleanup replaces it, so it can't go unnoticed.
    if evidence.recorder and (report.when == "call" or not report.passed):
        evidence.recorder.save(item, report)
    return report


def compose(*args):
    return subprocess.run(
        ["docker", "compose", "--profile", "*", *args],
        cwd=ROOT, text=True, encoding="utf-8", capture_output=True,
    )


def docker_json(*args):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class Erp:
    """Small ERPNext API client for tests."""

    def __init__(self, base, headers=None):
        self.base = base
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", **(headers or {})})

    def call(self, method, path, **kwargs):
        r = self.session.request(method, self.base + path, timeout=60, **kwargs)
        evidence.http_call(method, path, kwargs.get("params"), kwargs.get("json"), r)
        return r

    def list(self, doctype, fields=("name",), filters=(), page=20):
        """Read every record, one page at a time, and check none is missing."""
        rows = []
        while True:
            r = self.call("GET", f"/api/resource/{doctype}", params={
                "fields": json.dumps(list(fields)), "filters": json.dumps(list(filters)),
                "order_by": "name asc", "limit_start": len(rows), "limit_page_length": page,
            })
            r.raise_for_status()
            batch = r.json()["data"]
            rows += batch
            if len(batch) < page:
                break
        total = self.count(doctype, filters)
        assert len(rows) == total, f"incomplete list of {doctype}: {len(rows)} of {total}"
        evidence.population(doctype, {"fields": list(fields), "filters": list(filters)}, len(rows),
                            f"paged to the end; ERPNext's own count is {total}")
        return rows

    def count(self, doctype, filters=()):
        r = self.call("GET", "/api/method/frappe.client.get_count", params={
            "doctype": doctype, "filters": json.dumps(list(filters)),
        })
        r.raise_for_status()
        return r.json()["message"]


@pytest.fixture(scope="session")
def env():
    return manage.read_env()


@pytest.fixture(scope="session")
def erp_url(env):
    """Start the browser proxy for the tests; stop it again if it was off."""
    was_on = compose("ps", "-q", "--status", "running", "ui-proxy").stdout.strip()
    manage.ui()
    yield f"http://127.0.0.1:{env.get('ERP_UI_PORT', '8080')}"
    if not was_on:
        manage.ui_down()


@pytest.fixture(scope="session")
def admin(erp_url, env):
    erp = Erp(erp_url)
    r = erp.call("POST", "/api/method/login",
                 json={"usr": "Administrator", "pwd": env["ERP_ADMIN_PASSWORD"]})
    assert r.status_code == 200, r.text
    # Browser sessions need a CSRF token for writes.
    r = erp.call("GET", "/app")
    token = r.text.split('csrf_token = "', 1)
    if len(token) == 2:
        erp.session.headers["X-Frappe-CSRF-Token"] = token[1].split('"', 1)[0]
    return erp


@pytest.fixture(scope="session")
def svc(erp_url, env):
    return Erp(erp_url, {
        "Authorization": f"token {env['ERP_API_KEY']}:{env['ERP_API_SECRET']}"
    })


@pytest.fixture
def make_invoice(admin):
    with invoice_maker(admin) as make:
        yield make


@contextmanager
def invoice_maker(admin):
    """Create invoices for a test, so the seeded ones stay unpaid.

    Each gets its own purchase order for the same amount, unless `order` is False or
    another invoice's order from `make.order_of`. Everything is cancelled at the end.
    """
    invoices, orders, order_of = [], [], {}

    def create(doctype, values):
        r = admin.call("POST", f"/api/resource/{doctype}", json={
            "company": "Northwind Demo Ltd", "docstatus": 1, **values})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    def make(rate=42.5, supplier="Ashgrove Office Supplies", description=None, order=True,
             ordered=1, bill_no=None, day=None, charge=0):
        item = {"item_code": "Professional Services", "qty": 1, "rate": rate}
        day = day or datetime.now(timezone.utc).date().isoformat()
        if order is True:
            order = create("Purchase Order", {
                "supplier": supplier, "transaction_date": day, "schedule_date": day,
                "items": [{**item, "qty": ordered, "schedule_date": day}]})
            orders.append(order["name"])
        if order:
            item |= {"purchase_order": order["name"], "po_detail": order["items"][0]["name"]}
        if charge:
            tax = admin.list("Account", filters=[["account_type", "=", "Tax"],
                                                 ["is_group", "=", 0]])[0]["name"]
        invoice = create("Purchase Invoice", {
            "supplier": supplier, "set_posting_time": 1, "posting_date": day, "bill_date": day,
            "bill_no": f"TEST-{uuid.uuid4()}" if bill_no is None else bill_no,
            "items": [{**item, **({"description": description} if description else {})}],
            **({"taxes": [{"category": "Total", "add_deduct_tax": "Add",
                           "charge_type": "Actual", "account_head": tax,
                           "description": "Handling", "tax_amount": charge}]} if charge else {}),
        })["name"]
        invoices.append(invoice)
        order_of[invoice] = order
        return invoice

    make.order_of = order_of
    yield make
    for invoice in invoices:
        for payment in payments_for(admin, invoice):
            cancel(admin, "Payment Entry", payment["name"])
        cancel(admin, "Purchase Invoice", invoice)
    for order in orders:
        cancel(admin, "Purchase Order", order)


def payments_for(admin, invoice):
    """Submitted payments against an invoice."""
    return admin.list("Payment Entry", ["name", "reference_no", "paid_amount", "party", "owner"], [
        ["Payment Entry Reference", "reference_name", "=", invoice], ["docstatus", "=", 1]])


def cancel(admin, doctype, name):
    r = admin.call("POST", "/api/method/frappe.client.cancel",
                   json={"doctype": doctype, "name": name})
    assert r.status_code == 200, r.text


@pytest.fixture(scope="session")
def tokens(env):
    return {"ap": env["AGENT_TOKEN"], "readonly": env["READONLY_AGENT_TOKEN"]}
