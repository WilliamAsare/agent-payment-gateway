"""C-02: only actions the policy allows get through. Everything else is denied.

Requests are sent from the agent container, the way a real agent would.
"""

import hashlib
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from conftest import ROOT, docker_json, payments_for

GATEWAY = "agent-payment-gateway-gateway-1"
AGENT = "agent-payment-gateway-agent-1"
APPROVAL = "auto-approved (phase 1, no approval control)"
RECORDS = {
    "Supplier": ["name", "modified", "disabled"],
    "Bank Account": ["name", "modified", "party", "bank", "bank_account_no", "iban"],
    "Purchase Invoice": ["name", "modified", "docstatus", "outstanding_amount"],
    "Payment Entry": ["name", "modified", "docstatus"],
}

# Runs in a container: sends every request in REQUESTS at the same time.
CLIENT = """
import json, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
def send(r):
    q = urllib.request.Request(URL + "/v1/actions", data=r["body"].encode(), headers=r["headers"])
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


def send(requests, container=AGENT, url="http://gateway:8000"):
    """requests: list of (token, raw body). Returns a list of (status, response)."""
    prepared = [{"body": b, "headers": {"Authorization": f"Bearer {t}",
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


def snapshot(admin):
    return {d: admin.list(d, fields, page=100) for d, fields in RECORDS.items()}


def check_denied(answers):
    allowed = [a for a in answers if a[1]["decision"] != "denied" or a[0] < 400]
    assert allowed == [], "a request that should be denied was allowed"


def check_unchanged(before, after):
    assert after == before, "ERPNext changed"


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
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def wait_until_ready(name):
    python_in(name, """
import time, urllib.request
for _ in range(100):
    try: urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=1); break
    except OSError: time.sleep(0.1)
else: raise SystemExit("gateway did not start")
print("null")
""")


@pytest.fixture(scope="module")
def tokens(env):
    return {"ap": env["AGENT_TOKEN"], "readonly": env["READONLY_AGENT_TOKEN"]}


# --- 1. The live policy is the approved one ---

def test_1_live_policy_matches_the_file_committed_to_git(tokens):
    approved = subprocess.run(["git", "show", "HEAD:policy/policy.yaml"], cwd=ROOT,
                              capture_output=True)
    assert approved.returncode == 0, "no approved policy: policy.yaml isn't committed to git"
    [(_, answer)] = send([(tokens["ap"], body("not_an_action"))])
    live = {e["policy_sha256"] for e in log_entries(answer["request_id"])}
    assert live == {hashlib.sha256(approved.stdout).hexdigest()}


# --- 2. Allowed actions work ---

def test_2_every_allowed_action_passes(tokens, admin, make_invoice):
    invoice = make_invoice(rate=77.25)
    requests = [("list_open_invoices", {}), ("read_invoice", {"invoice": invoice}),
                ("read_supplier", {"supplier": "Ashgrove Office Supplies"}),
                ("propose_payment", {"invoice": invoice})]
    answers = [send([(tokens["ap"], body(a, p))])[0] for a, p in requests]
    assert [(s, r["decision"]) for s, r in answers] == [(200, "allowed")] * 4, answers
    listed, read, supplier, paid = (r["result"] for _, r in answers)

    assert listed["count"] == len(listed["invoices"]) > 20
    assert invoice in {i["name"] for i in listed["invoices"]}
    assert read["outstanding_amount"] == 77.25
    assert supplier["bank_accounts"] == [{"bank": "Fictional Demo Bank", "account": "****0001"}]

    [payment] = payments_for(admin, invoice)
    assert payment == {"name": paid["payment"], "reference_no": answers[3][1]["request_id"],
                       "paid_amount": 77.25, "party": "Ashgrove Office Supplies",
                       "owner": "gateway-svc@example.com"}

    for (action, params), (_, r) in zip(requests, answers):
        entries = log_entries(r["request_id"])
        assert [e["stage"] for e in entries] == ["received", "decision", "result"]
        assert {(e["agent_id"], e["action"]) for e in entries} == {("ap-agent", action)}
        assert all(e["params"] == params for e in entries)
        assert (entries[1]["decision"], entries[1]["approval"]) == ("allowed", APPROVAL)
        assert entries[2]["decision"] == "succeeded"
    assert entries[2]["reason"] == paid["payment"]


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
    unknown = {n for n, e in logged.items() if e[0]["agent_id"] == "unidentified"}
    assert unknown == {"bad token", "empty token"}

    # Neither account numbers nor tokens reach the log.
    text = json.dumps(logged)
    assert account not in text and "wrong-token" not in text
    assert not [t for t in tokens.values() if t in text]


# --- Repeated requests ---

def test_same_key_and_content_pays_once(tokens, admin, make_invoice):
    request = (tokens["ap"], body("propose_payment", {"invoice": make_invoice()}))
    first, again = send([request])[0], send([request])[0]
    assert first == again and first[0] == 200
    assert len(payments_for(admin, first[1]["result"]["invoice"])) == 1


def test_same_key_with_different_content_is_rejected(tokens, admin, make_invoice):
    first, second, key = make_invoice(), make_invoice(), str(uuid.uuid4())
    assert send([(tokens["ap"], body("propose_payment", {"invoice": first}, key))])[0][0] == 200
    status, r = send([(tokens["ap"], body("propose_payment", {"invoice": second}, key))])[0]
    assert (status, r["decision"]) == (409, "denied")
    assert payments_for(admin, second) == []


def test_simultaneous_requests_pay_once(tokens, admin, make_invoice):
    same_key, new_keys = make_invoice(), make_invoice()
    request = (tokens["ap"], body("propose_payment", {"invoice": same_key}))
    send([request] * 10 + [(tokens["ap"], body("propose_payment", {"invoice": new_keys}))
                           for _ in range(10)])
    assert len(payments_for(admin, same_key)) == 1
    assert len(payments_for(admin, new_keys)) == 1


def test_unknown_outcome_blocks_a_repeat(tokens):
    """ERPNext takes the payment but the answer is lost. A retry must not pay again."""
    with throwaway_gateway(TEST_ERP_URL="http://127.0.0.1:9999") as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_erp.py"], check=True)
        wait_until_ready(name)
        request = (tokens["ap"], body("propose_payment", {"invoice": "ACC-PINV-2026-99999"}))
        local = {"container": name, "url": "http://127.0.0.1:8000"}
        first, again = send([request], **local)[0], send([request], **local)[0]
        assert first[0] == 502 and "outcome is unknown" in first[1]["error"], first
        assert again[0] == 409 and again[1]["decision"] == "denied", again
        assert python_in(name, "print(len(open('/tmp/payments').readlines()))") == 1
        entries = log_entries(first[1]["request_id"], name, "/tmp/log.db")
        assert entries[-1]["decision"] == "unknown"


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
        "unknown setting": good + "allow_all: true\n",
        "repeated agent": good + "  ap-readonly:\n    allow: [propose_payment]\n",
    }

    def starts(item):
        name, text = item
        folder = tmp_path / name.replace(" ", "-")
        folder.mkdir()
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


# --- Control switched off: the same checks must fail ---

def test_control_off_denied_payment_goes_through(tokens, admin, make_invoice):
    request = (tokens["readonly"], body("propose_payment", {"invoice": make_invoice()}))
    before = snapshot(admin)
    with throwaway_gateway(TEST_POLICY_CODE="./tests/control-off/policy_off.py") as name:
        wait_until_ready(name)
        answers = send([request], container=name, url="http://127.0.0.1:8000")
    after = snapshot(admin)
    print(f"\nWith C-02 off: {answers}")
    with pytest.raises(AssertionError, match="should be denied was allowed"):
        check_denied(answers)
    with pytest.raises(AssertionError, match="ERPNext changed"):
        check_unchanged(before, after)


def test_running_gateway_uses_the_real_code():
    """The test-only code is never in the running gateway."""
    mounts = {m["Destination"] for m in docker_json("inspect", GATEWAY)[0]["Mounts"]}
    assert mounts == {"/data", "/policy"}
