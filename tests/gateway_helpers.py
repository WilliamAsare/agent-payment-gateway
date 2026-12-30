"""Send requests to a gateway and read its log.

Tests that propose payments use a throwaway gateway with its own log, so they don't
use up the live gateway's limits or leave proposals behind in its log.
"""

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import manage
import pytest
from conftest import ROOT
from evidence import recorder

GATEWAY = "agent-payment-gateway-gateway-1"
AGENT = "agent-payment-gateway-agent-1"
APPROVAL = "not required: read only"
MODEL_APPROVAL = "not required: model call"
# The full log of every throwaway gateway in this test run, by name.
THROWAWAY_LOGS = {}
# Runs in a container: sends every request in REQUESTS at the same time.
CLIENT = """
import json, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
def send(r):
    q = urllib.request.Request(URL + r["path"], data=r["body"].encode(), headers=r["headers"])
    try:
        with urllib.request.urlopen(q, timeout=60) as a: return [a.status, json.load(a)]
    except urllib.error.HTTPError as e: return [e.code, json.load(e)]
with ThreadPoolExecutor(20) as pool: print(json.dumps(list(pool.map(send, REQUESTS))))
"""


def python_in(container, code):
    r = subprocess.run(["docker", "exec", "-i", container, "python", "-"], input=code,
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def body(action, params=None, key=None):
    return json.dumps({"action": action, "params": params or {},
                       "idempotency_key": key or str(uuid.uuid4())})


def send(requests, container=AGENT, url="http://gateway:8000", path="/v1/actions"):
    """requests: list of (token, raw body). Returns a list of (status, response)."""
    prepared = [{"path": path, "body": b, "headers": {"Authorization": f"Bearer {t}",
                                        "Content-Type": "application/json"}} for t, b in requests]
    return [tuple(r) for r in python_in(
        container, f"URL = {url!r}\nREQUESTS = {prepared!r}\n{CLIENT}")]


def log_entries(request_id, container=GATEWAY, path="/data/log.db"):
    return python_in(container, f"""
import json, sqlite3
db = sqlite3.connect("file:{path}?mode=ro", uri=True); db.row_factory = sqlite3.Row
rows = db.execute("SELECT * FROM entries WHERE request_id = ? ORDER BY seq", ({request_id!r},))
print(json.dumps([dict(r, params=json.loads(r["params"])) for r in rows]))
""")


@contextmanager
def throwaway_gateway(command=(), **variables):
    """Start a separate gateway container and remove it afterwards."""
    name = f"agw-test-{uuid.uuid4().hex[:8]}"
    r = subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", "-f", "tests/control-off/c02.yaml",
         "run", "-d", "--no-deps", "--name", name, "gateway", *command],
        cwd=ROOT, env={**os.environ, **variables}, capture_output=True, text=True,
        encoding="utf-8")
    assert r.returncode == 0, r.stderr
    try:
        yield name
    finally:
        save_log(name)
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def save_log(name):
    """Keep a throwaway gateway's log: every field of every entry, so its hashes can be
    recalculated. It becomes evidence, and payments are traced to it."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder, "log.db")
        if subprocess.run(["docker", "cp", f"{name}:/data/log.db", str(copy)],
                          capture_output=True).returncode:
            return  # it never started, which some tests expect
        db = sqlite3.connect(copy)
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM entries ORDER BY seq")]
        db.close()
    THROWAWAY_LOGS[name] = rows
    if recorder:
        recorder.save_log(name, rows)


@pytest.fixture(scope="module")
def pay_gateway():
    """A throwaway gateway that the agent container can reach by name."""
    with throwaway_gateway() as name:
        wait_until_ready(name)
        yield name


def policy_folder(folder, **limits):
    """A copy of the real policy folder, with some limits changed."""
    text = (ROOT / "policy" / "limits.yaml").read_text(encoding="utf-8")
    for name, value in limits.items():
        text, changed = re.subn(rf"(?m)^{name}: \d+$", f"{name}: {value}", text)
        assert changed == 1, name
    policy = (ROOT / "policy" / "policy.yaml").read_bytes()
    (folder / "policy.yaml").write_bytes(policy)
    (folder / "limits.yaml").write_text(text, encoding="utf-8", newline="\n")
    return str(folder)


def url_of(name):
    return f"http://{name}:8000"


def pending_for(name, invoice):
    """Proposals logged as waiting for approval for an invoice."""
    return [e for e in all_pending(name) if e["params"]["invoice"] == invoice]


def all_pending(name):
    """Every proposal that was ever logged as waiting, from a gateway's log."""
    return python_in(name, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
print(json.dumps([dict(r, params=json.loads(r["params"])) for r in db.execute(
    "SELECT * FROM entries WHERE stage = 'pending' ORDER BY seq")]))
""")


def as_person(gateway, person, requests):
    """Send requests to the approval endpoint, all at once, with a person's own token."""
    token = manage.read_env()[f"{person.upper()}_TOKEN"]
    return send([(token, json.dumps(r)) for r in requests], container=gateway,
                url="http://127.0.0.1:8000", path="/v1/approvals")


def look(gateway, approval_id, person="Bob"):
    """What the approver sees, including the code needed to approve."""
    [(status, r)] = as_person(gateway, person, [{"action": "show", "approval_id": approval_id}])
    assert status == 200, r
    return r["result"]


def approval(gateway, approval_id):
    """A real approval request, made the way a person does: look first, then approve."""
    return {"action": "approve", "approval_id": approval_id,
            "code": look(gateway, approval_id)["code"]}


def approve_and_pay(gateway, approval_id):
    """Bob approves. Returns the answer, with the name of the payment."""
    [(status, r)] = as_person(gateway, "Bob", [approval(gateway, approval_id)])
    assert (status, r["decision"]) == (200, "paid"), r
    return r


def wait_until_ready(name):
    python_in(name, """
import time, urllib.request
for _ in range(100):
    try: urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=1); break
    except OSError: time.sleep(0.1)
else: raise SystemExit("gateway did not start")
print("null")
""")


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


def tool(gateway, person_token, *args):
    """The real command-line tool, in its own container."""
    return subprocess.run(
        ["docker", "compose", "--profile", "tools", "run", "--rm", "-T", "--no-deps",
         "-e", "PERSON_TOKEN", "-e", f"GATEWAY_URL={url_of(gateway)}", "approver", *args],
        cwd=ROOT, env={**os.environ, "PERSON_TOKEN": person_token},
        capture_output=True, text=True, encoding="utf-8")


@contextmanager
def changed_record(admin, path, **values):
    """Change an ERPNext record for one test, and always change it back."""
    old = admin.call("GET", f"/api/resource/{path}").json()["data"]
    try:
        r = admin.call("PUT", f"/api/resource/{path}", json=values)
        assert r.status_code == 200, r.text
        yield
    finally:
        r = admin.call("PUT", f"/api/resource/{path}", json={f: old.get(f) for f in values})
        assert r.status_code == 200, r.text
