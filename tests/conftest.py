import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import manage  # noqa: E402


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
        return self.session.request(method, self.base + path, timeout=60, **kwargs)

    def list(self, doctype, fields=("name",), filters=(), page=20):
        """Read every record, one page at a time, until a short page."""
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
    """Create invoices for one test, so the seeded ones stay unpaid.

    Cancels them and any payments made against them at the end.
    """
    made = []

    def make(rate=42.5, supplier="Ashgrove Office Supplies"):
        r = admin.call("POST", "/api/resource/Purchase Invoice", json={
            "supplier": supplier, "company": "Northwind Demo Ltd", "docstatus": 1,
            "bill_no": f"TEST-{uuid.uuid4()}",
            "items": [{"item_code": "Professional Services", "qty": 1, "rate": rate}],
        })
        assert r.status_code == 200, r.text
        made.append(r.json()["data"]["name"])
        return made[-1]

    yield make
    for invoice in made:
        for payment in payments_for(admin, invoice):
            cancel(admin, "Payment Entry", payment["name"])
        cancel(admin, "Purchase Invoice", invoice)


def payments_for(admin, invoice):
    """Submitted payments against an invoice."""
    return admin.list("Payment Entry", ["name", "reference_no", "paid_amount", "party", "owner"], [
        ["Payment Entry Reference", "reference_name", "=", invoice], ["docstatus", "=", 1]])


def cancel(admin, doctype, name):
    r = admin.call("POST", "/api/method/frappe.client.cancel",
                   json={"doctype": doctype, "name": name})
    assert r.status_code == 200, r.text
