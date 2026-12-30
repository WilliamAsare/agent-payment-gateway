"""Send requests to a gateway and read its log. Used by the C-02 and C-03 tests."""

import json
import os
import subprocess
import uuid
from contextlib import contextmanager

from conftest import ROOT

GATEWAY = "agent-payment-gateway-gateway-1"
AGENT = "agent-payment-gateway-agent-1"
APPROVAL = "auto-approved (phase 1, no approval control)"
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
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def wait_until_ready(name):
    python_in(name, """
import time, urllib.request
for _ in range(100):
    try: urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=1); break
    except OSError: time.sleep(0.1)
else: raise SystemExit("gateway did not start")
print("null")
""")
