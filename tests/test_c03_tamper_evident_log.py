"""C-03: any change to a protected log entry is detected.

Tampering is done on copies. The real log is only read.
"""

import base64
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from conftest import ROOT, compose, docker_json, payments_for
from evidence import actual, check_must_fail, population
from gateway_helpers import (
    AGENT, GATEWAY, approval, approve_and_pay, as_person, body, log_entries, pending_for,
    python_in, send, throwaway_gateway, wait_until_ready,
)

sys.path.insert(0, str(ROOT / "verifier"))
sys.path.insert(0, str(ROOT / "gateway"))
from log_store import LogStore  # noqa: E402
from verify_log import FIELDS, canonical  # noqa: E402

ANCHOR = "agent-payment-gateway-anchor-1"


def anchor_now():
    r = subprocess.run(["docker", "exec", ANCHOR, "python", "anchor.py", "--once"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module", autouse=True)
def current_verifier():
    """`up` doesn't build it, so an old image could be left over from earlier code."""
    assert compose("build", "--quiet", "verifier").returncode == 0


def run_verifier(script="verify_log.py", folder=None, archive=False):
    """Run the verifier on the live log, or on copies in a folder.

    Most copies leave out the archived logs, so the verifier is told not to look.
    """
    mount = ["-v", f"{folder}:/copy:ro"] if folder else []
    files = ["/copy/log.db", "/copy/anchors.jsonl"] if folder else []
    if script == "unfinished.py":
        files = files[:1]
    elif folder and not archive:
        files.insert(0, "--no-archive")
    r = compose("run", "--rm", "-T", "--no-deps", *mount, "verifier", script, *files)
    return r.returncode, r.stdout


def head():
    return python_in(GATEWAY, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps(db.execute("SELECT count(*) FROM entries").fetchone()[0]))
""")


@pytest.fixture(scope="module")
def original(tokens, tmp_path_factory):
    """A copy of the real log and anchors, with several anchored points."""
    for _ in range(3):
        send([(tokens["ap"], body("read_supplier", {"supplier": "Bluepeak Logistics"})),
              (tokens["ap"], body("delete_invoice"))])
        anchored = anchor_now()["seq"]
    folder = tmp_path_factory.mktemp("original")
    data = python_in(GATEWAY, """
import base64, json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps(base64.b64encode(db.serialize()).decode()))
""")
    (folder / "log.db").write_bytes(base64.b64decode(data))
    store = subprocess.run(["docker", "exec", ANCHOR, "cat", "/anchor/anchors.jsonl"],
                           capture_output=True, check=True)
    (folder / "anchors.jsonl").write_bytes(store.stdout)
    code, text = run_verifier(folder=folder)
    assert code == 0, text  # an untouched copy must pass
    return folder, anchored


def rebuild_hashes(db, start):
    """What a careful attacker does: recompute every hash from `start` on."""
    db.row_factory = sqlite3.Row
    prev = db.execute("SELECT entry_hash FROM entries WHERE seq = ?", (start - 1,)).fetchone()
    prev_hash = prev[0] if prev else "0" * 64
    for row in db.execute("SELECT * FROM entries WHERE seq >= ? ORDER BY seq", (start,)).fetchall():
        entry = {f: row[f] for f in FIELDS}
        entry["params"] = json.loads(row["params"])
        entry["prev_hash"] = prev_hash
        new = hashlib.sha256(canonical(entry).encode()).hexdigest()
        db.execute("UPDATE entries SET prev_hash = ?, entry_hash = ? WHERE seq = ?",
                   (prev_hash, new, row["seq"]))
        prev_hash = new


def tampered_copy(original, tmp_path, change):
    folder = tmp_path / uuid.uuid4().hex
    shutil.copytree(original, folder)
    db = sqlite3.connect(folder / "log.db")
    with db:
        change(db)
    db.close()
    return folder


def check_tampering_detected(code, text):
    assert code == 1 and "RESULT: TAMPERED" in text, "the tampering was not detected"


# --- 1. Every request is in the log ---

def test_1_fifty_known_requests_are_all_logged(tokens):
    ap, readonly = tokens["ap"], tokens["readonly"]
    kinds = [  # (agent, action, params, token, stages, final decision, how many)
        ("ap-agent", "read_supplier", {"supplier": "Cedarline Consulting"}, ap, 3, "succeeded", 15),
        ("ap-readonly", "list_open_invoices", {}, readonly, 3, "succeeded", 5),
        ("ap-agent", "read_invoice", {"invoice": "ACC-PINV-1999-00001"}, ap, 3, "failed", 5),
        ("ap-agent", "update_bank_account", {}, ap, 2, "denied", 10),
        ("ap-readonly", "propose_payment", {"invoice": "ACC-PINV-1999-00001"}, readonly, 2,
         "denied", 10),
        ("unidentified", "read_supplier", {"supplier": "Cedarline Consulting"}, "bad", 2,
         "denied", 5),
    ]
    sent = [k for k in kinds for _ in range(k[6])]
    assert len(sent) == 50
    before = head()
    answers = send([(token, body(action, params)) for _, action, params, token, *_ in sent])
    after = head()

    entries = python_in(GATEWAY, f"""
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
print(json.dumps([dict(r) for r in db.execute(
    "SELECT * FROM entries WHERE seq > {before} AND seq <= {after} ORDER BY seq")]))
""")
    by_request = {}
    for e in entries:
        by_request.setdefault(e["request_id"], []).append(e)
    # Nothing missing and nothing extra.
    assert len({r["request_id"] for _, r in answers}) == 50
    assert set(by_request) == {r["request_id"] for _, r in answers}
    assert len(entries) == after - before == sum(k[4] for k in sent)
    for (agent, action, _, _, stages, final, _), (_, r) in zip(sent, answers):
        mine = by_request[r["request_id"]]
        assert [e["stage"] for e in mine] == ["received", "decision", "result"][:stages]
        assert {(e["actor"], e["action"]) for e in mine} == {(agent, action)}
        assert mine[-1]["decision"] == final
    population("Log entries for the 50 requests", f"entries with seq {before + 1} to {after}",
               len(entries), "equals the number the 50 requests should produce, and every "
               "request ID was returned to the sender")
    actual(f"50 requests, {len(entries)} entries, none missing or extra: "
           f"{dict(Counter(k[5] for k in sent))}.")
    anchor_now()
    code, text = run_verifier()
    print(text)
    assert code == 0, text


# --- 2 and 3. Tampering is detected ---

def test_2_and_3_tampering_is_detected(original, tmp_path):
    folder, last = original
    n = last - 7  # an anchored entry, not next to the end

    def edit(db, seq=n):
        db.execute("UPDATE entries SET actor = 'someone-else' WHERE seq = ?", (seq,))

    def delete_middle(db):
        db.execute("DELETE FROM entries WHERE seq = ?", (n,))

    def reorder(db):
        for old, new in ((n, -1), (n + 1, n), (-1, n + 1)):
            db.execute("UPDATE entries SET seq = ? WHERE seq = ?", (new, old))

    def delete_last(db):
        db.execute("DELETE FROM entries WHERE seq >= ?", (last,))

    def delete_and_renumber(db):
        delete_middle(db)
        for seq in range(n + 1, last + 1):
            db.execute("UPDATE entries SET seq = ? WHERE seq = ?", (seq - 1, seq))
        rebuild_hashes(db, n)

    def edit_and_rebuild(db):
        edit(db)
        rebuild_hashes(db, n)

    chain_only = {"edit": edit, "delete from the middle": delete_middle, "reorder two": reorder}
    needs_anchor = {"delete the last": delete_last, "edit and rebuild hashes": edit_and_rebuild,
                    "delete, renumber and rebuild": delete_and_renumber}
    changes = {**chain_only, **needs_anchor}
    with ThreadPoolExecutor(3) as pool:
        results = dict(zip(changes, pool.map(
            lambda c: run_verifier(folder=tampered_copy(folder, tmp_path, c)), changes.values())))
    for name, (code, text) in results.items():
        print(f"\n[{name}, entry {last if name == 'delete the last' else n}]\n{text}", end="")
    for name, (code, text) in results.items():
        check_tampering_detected(code, text)
        if name in chain_only:
            assert f"First bad entry: {n}\n" in text, name
        else:
            assert "Hash chain: ok" in text, name  # the chain alone is fooled
            assert "Anchors: FAILED" in text, name
            low, high = map(int, re.search(r"between (\d+) and (\d+)", text).groups())
            assert low <= (last if name == "delete the last" else n) <= high, name
    actual(f"{len(results)} of {len(results)} kinds of tampering detected: {', '.join(results)}.")


# --- Saved request keys and archived logs ---

def test_changed_request_keys_are_detected(original, tmp_path):
    folder, _ = original
    changes = {
        "clear the table": "DELETE FROM idempotency",
        "remove one key": "DELETE FROM idempotency WHERE rowid = (SELECT max(rowid) FROM idempotency)",
        "change what a key was used for": "UPDATE idempotency SET content_hmac = 'x'"
                                          " WHERE rowid = (SELECT max(rowid) FROM idempotency)",
        "change a saved response": "UPDATE idempotency SET response = '{}'"
                                   " WHERE rowid = (SELECT max(rowid) FROM idempotency)",
        "add a key": "INSERT INTO idempotency VALUES ('ap-agent', 'x', 'x', 'x', NULL)",
    }
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda sql: run_verifier(folder=tampered_copy(
            folder, tmp_path, lambda db: db.execute(sql))), changes.values()))
    for name, (code, text) in zip(changes, results):
        print(f"\n[{name}]\n{text}", end="")
        check_tampering_detected(code, text)
        assert "Hash chain: ok" in text and "Saved request keys: FAILED" in text, name
    actual(f"{len(changes)} of {len(changes)} changes detected: {', '.join(changes)}.")


def test_cleared_or_changed_keys_do_not_allow_a_repeat(tokens):
    """Even before anyone runs the verifier, a used key stays used."""
    supplier = {"supplier": "Bluepeak Logistics"}
    local = {"url": "http://127.0.0.1:8000"}
    with throwaway_gateway() as name:
        wait_until_ready(name)
        for sql in ("DELETE FROM idempotency", "UPDATE idempotency SET response = '{}'"):
            request = (tokens["ap"], body("read_supplier", supplier))
            [(first, _)] = send([request], container=name, **local)
            [(repeat, _)] = send([request], container=name, **local)
            python_in(name, f"""
import sqlite3
db = sqlite3.connect("/data/log.db"); db.execute({sql!r}); db.commit(); print("null")
""")
            [(after, r)] = send([request], container=name, **local)
            assert (first, repeat, after) == (200, 200, 409), (sql, r)
    actual("After the table was cleared, and after a saved response was changed, the repeat "
           "was refused both times.")


def test_archived_logs_stay_protected(tmp_path):
    """A new log names the final hash of the one before it, so neither can be swapped."""
    def write_log(folder, entries):
        log = LogStore(str(folder / "log.db"), "a" * 64, {"ap-agent": "Alice"}, [])
        for i in range(entries):
            log.write(f"request-{i}", "ap-agent", "received", "read_invoice", {})
        seq, entry_hash = log.head()
        log._db.close()
        (folder / "anchors.jsonl").write_text(
            json.dumps({"anchored_at": "", "seq": seq, "entry_hash": entry_hash}) + "\n")

    good = tmp_path / "good"
    old = good / "archive" / "1"
    old.mkdir(parents=True)
    write_log(old, 5)
    write_log(good, 5)

    def swap(folder):
        for f in (folder / "archive" / "1").iterdir():
            f.unlink()
        write_log(folder / "archive" / "1", 4)  # a valid log, but not the same one

    def edit(folder):
        db = sqlite3.connect(folder / "archive" / "1" / "log.db")
        db.execute("UPDATE entries SET actor = 'someone-else' WHERE seq = 3")
        db.commit()
        db.close()

    results = {}
    for name, change in {"untouched": lambda f: None, "edit an archived entry": edit,
                         "swap the archived log": swap,
                         "delete the archive": lambda f: shutil.rmtree(f / "archive")}.items():
        folder = tmp_path / uuid.uuid4().hex
        shutil.copytree(good, folder)
        change(folder)
        results[name] = run_verifier(folder=folder, archive=True)
        print(f"\n[{name}]\n{results[name][1]}", end="")
    code, text = results.pop("untouched")
    assert code == 0 and "Archived log 1:" in text, text
    for code, text in results.values():
        check_tampering_detected(code, text)
    actual(f"{len(results)} of {len(results)} changes detected: {', '.join(results)}.")


def test_known_limit_entries_after_the_last_anchor(original, tmp_path):
    """Stated in the README: newer entries aren't protected until the next anchor."""
    folder, last = original

    def change(db):
        db.execute("UPDATE entries SET actor = 'someone-else' WHERE seq = ?", (last,))
        rebuild_hashes(db, last)

    copy = tampered_copy(folder, tmp_path, change)
    lines = (copy / "anchors.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [l for l in lines if json.loads(l)["seq"] < last]
    (copy / "anchors.jsonl").write_text("".join(kept), encoding="utf-8")
    code, text = run_verifier(folder=copy)
    assert code == 0 and "not anchored yet: 0" not in text, text
    actual("The change was not detected, as the stated limit says.")


def test_verifier_does_not_pass_when_it_cannot_check(original, tmp_path):
    for break_it in (lambda f: (f / "anchors.jsonl").write_text(""),
                     lambda f: (f / "anchors.jsonl").unlink(),
                     lambda f: (f / "log.db").write_bytes(b"not a database, just text" * 50)):
        copy = tampered_copy(original[0], tmp_path, lambda db: None)
        break_it(copy)
        code, text = run_verifier(folder=copy)
        assert code == 2 and "COULD NOT CHECK" in text, text


# --- 4. No log, no payment ---

def test_4_unwritable_log_means_no_payment(tokens, admin, make_invoice):
    invoice = make_invoice()
    local = {"url": "http://127.0.0.1:8000"}
    with throwaway_gateway() as name:
        wait_until_ready(name)
        subprocess.run(["docker", "exec", name, "chmod", "555", "/data"], check=True)
        refused = send([(tokens["ap"], body("propose_payment", {"invoice": invoice})),
                        (tokens["ap"], body("list_open_invoices"))], container=name, **local)
        assert [(s, r["decision"]) for s, r in refused] == [(503, "refused")] * 2, refused
        assert payments_for(admin, invoice) == []
        # The same payment works once the log does, so the log was the reason.
        subprocess.run(["docker", "exec", name, "chmod", "755", "/data"], check=True)
        assert pending_for(name, invoice) == []
        [(status, r)] = send([(tokens["ap"], body("propose_payment", {"invoice": invoice}))],
                             container=name, **local)
        assert status == 202
        actual("Unwritable log: 2 of 2 requests refused, 0 proposals, 0 payments. Writable "
               "again: 1 proposal.")
        approve_and_pay(name, r["approval_id"])
        assert len(payments_for(admin, invoice)) == 1
    actual("After approval: 1 payment.")


# --- 5. Simultaneous requests ---

def test_5_twenty_requests_at_once_keep_the_chain_valid(tokens):
    before = head()
    answers = send([(tokens["ap"], body("read_supplier", {"supplier": "Dunmore Facilities"}))
                    for _ in range(20)])
    assert [s for s, _ in answers] == [200] * 20
    assert head() - before == 60
    ids = [r["request_id"] for _, r in answers]
    seqs = {i: [e["seq"] for e in log_entries(i)] for i in ids[:5]}
    assert any(s[2] - s[0] > 2 for s in seqs.values()), "the requests did not overlap"
    anchor_now()
    code, text = run_verifier()
    assert code == 0, text


# --- A crash halfway through a payment ---

def test_crash_during_a_payment_is_listed_as_unfinished(tokens, tmp_path):
    with throwaway_gateway(TEST_ERP_URL="http://127.0.0.1:9999") as name:
        subprocess.run(["docker", "exec", "-d", name, "python", "/tests/fake_erp.py", "hang"],
                       check=True)
        wait_until_ready(name)
        request = (tokens["ap"], body("propose_payment", {"invoice": "ACC-PINV-2026-99999"}))
        [(status, r)] = send([request], name, "http://127.0.0.1:8000")
        assert status == 202, r
        approve = approval(name, r["approval_id"])
        with ThreadPoolExecutor(1) as pool:
            sending = pool.submit(as_person, name, "Bob", [approve])
            python_in(name, """
import os, time
for _ in range(100):
    if os.path.exists("/tmp/payments"): break
    time.sleep(0.1)
else: raise SystemExit("no payment arrived")
print("null")
""")
            subprocess.run(["docker", "kill", name], check=True, capture_output=True)
            assert sending.exception(timeout=30)  # the approver never got an answer
        subprocess.run(["docker", "cp", f"{name}:/data/log.db", str(tmp_path / "log.db")],
                       check=True, capture_output=True)
    code, text = run_verifier("unfinished.py", tmp_path)
    print(f"\n{text}")
    # The proposal, Bob looking at it, and the payment. Only the payment has no outcome.
    assert code == 0 and "1 unfinished of 3 allowed requests and payments" in text
    assert "approve_payment" in text and "no result was logged" in text


# --- The anchor is out of the gateway's reach ---

def test_anchor_is_separate_from_the_gateway(env):
    def volumes(container):
        return {m["Name"]: m["RW"] for m in docker_json("inspect", container)[0]["Mounts"]
                if m["Type"] == "volume"}

    assert volumes(GATEWAY) == {"agent-payment-gateway_gateway-log": True}
    assert volumes(ANCHOR) == {"agent-payment-gateway_anchor-store": True}
    # Nothing listens in the anchor container, so nobody can send it a command.
    # (127.0.0.11 is Docker's own name lookup service.)
    listening = python_in(ANCHOR, """
import json
rows = [l.split() for f in ("tcp", "tcp6") for l in open("/proc/net/" + f).readlines()[1:]]
print(json.dumps([r[1] for r in rows if r[3] == "0A" and not r[1].startswith("0B00007F")]))
""")
    assert listening == []
    verifier = json.loads(compose("config", "--format", "json").stdout)["services"]["verifier"]
    assert verifier["network_mode"] == "none"
    assert all(v["read_only"] for v in verifier["volumes"])


def test_only_the_anchor_token_can_read_the_log_head(env):
    codes = python_in(AGENT, f"""
import json, urllib.request, urllib.error
def get(token):
    q = urllib.request.Request("http://gateway:8000/v1/log/head",
                               headers={{"Authorization": "Bearer " + token}})
    try: return urllib.request.urlopen(q).status
    except urllib.error.HTTPError as e: return e.code
print(json.dumps([get(t) for t in ({env["AGENT_TOKEN"]!r}, "", {env["ANCHOR_TOKEN"]!r})]))
""")
    assert codes == [401, 401, 200]


def test_anchor_runs_every_minute():
    [c] = docker_json("inspect", ANCHOR)
    started = datetime.fromisoformat(c["State"]["StartedAt"][:19] + "+00:00").timestamp()
    time.sleep(max(0, started + 65 - time.time()))  # only if it has just started
    assert "INTERVAL_SECONDS=60" in c["Config"]["Env"]
    logs = subprocess.run(["docker", "logs", "-t", ANCHOR], capture_output=True, text=True).stdout
    # The container's own output has only the timed anchors, not the tests' --once.
    times = [datetime.fromisoformat(json.loads(l.split(" ", 1)[1])["anchored_at"]).timestamp()
             for l in logs.splitlines()]
    times = [t for t in times if t >= started - 1]
    gaps = [b - a for a, b in zip(times, times[1:])]
    print(f"\n{len(times)} timed anchors, gaps in seconds: {gaps}")
    assert gaps, "needs the anchor to have run for over a minute"
    actual(f"Seconds between anchors: {gaps}.")
    assert all(55 <= g <= 75 for g in gaps), f"gaps in seconds: {gaps}"


# --- Control switched off: the same check must fail ---

def test_control_off_tampering_goes_unnoticed(original, tmp_path):
    """Without a separate anchor, an attacker rewrites the saved hashes too."""
    folder, last = original

    def change(db):
        db.execute("UPDATE entries SET actor = 'someone-else' WHERE seq = ?", (last - 7,))
        rebuild_hashes(db, last - 7)

    copy = tampered_copy(folder, tmp_path, change)
    db = sqlite3.connect(copy / "log.db")
    hashes = {0: "0" * 64, **dict(db.execute("SELECT seq, entry_hash FROM entries"))}
    db.close()
    anchors = [json.loads(l) for l in (copy / "anchors.jsonl").read_text().splitlines()]
    (copy / "anchors.jsonl").write_text("".join(
        json.dumps({**a, "entry_hash": hashes[a["seq"]]}) + "\n" for a in anchors))
    code, text = run_verifier(folder=copy)
    print(f"\nWith C-03 off:\n{text}")
    with check_must_fail("the tampering was not detected"):
        check_tampering_detected(code, text)
    actual("The verifier reported the changed log as intact. The check failed.")
