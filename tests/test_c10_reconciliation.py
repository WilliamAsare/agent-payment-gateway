"""C-10: the bank account in ERPNext is compared with the gateway's log.

Each test looks only at the seconds in which it ran, because ERPNext also holds what
the other tests did.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import manage
import pytest
from conftest import ROOT, Erp, cancel, compose, invoice_maker, payments_for
from evidence import actual, check_must_fail, population
from gateway_helpers import (
    GATEWAY, approval, approve_and_pay, as_person, body, log_entries, policy_folder,
    python_in, send, throwaway_gateway, url_of, wait_until_ready,
)

sys.path.insert(0, str(ROOT / "verifier"))
import verify_log  # noqa: E402

ACCOUNT = "Operating Account - NDL"
SUPPLIERS = ("Ashgrove Office Supplies", "Bluepeak Logistics", "Cedarline Consulting",
             "Dunmore Facilities", "Eastgate Software")


# --- Helpers ---

@pytest.fixture(scope="module")
def pay_gateway(tmp_path_factory):
    """With higher limits, because these tests make more than a day's payments. The real
    limits are tested in test_c06_circuit_breaker.py."""
    folder = policy_folder(tmp_path_factory.mktemp("limits"), payments=200, amount=100000)
    with throwaway_gateway(TEST_POLICY_DIR=folder) as name:
        wait_until_ready(name)
        yield name


def clock():
    """The containers' own time, which can differ a little from this computer's."""
    return python_in(GATEWAY, "import json; from datetime import datetime, timezone\n"
                              "print(json.dumps(datetime.now(timezone.utc).isoformat()))")


def propose(tokens, gateway, invoice):
    [(status, r)] = send([(tokens["ap"], body("propose_payment", {"invoice": invoice}))],
                         url=url_of(gateway))
    assert status == 202, r
    return r["approval_id"]


def pay(tokens, gateway, invoice):
    """Returns (approval ID, payment number)."""
    approval_id = propose(tokens, gateway, invoice)
    return approval_id, approve_and_pay(gateway, approval_id)["payment"]


def anchor(folder):
    """An anchor for the last entry of a copied log, as the anchor service would make."""
    with closing(sqlite3.connect(folder / "log" / "log.db")) as db:
        seq, entry_hash = db.execute(
            "SELECT seq, entry_hash FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
    (folder / "anchor" / "anchors.jsonl").write_text(json.dumps(
        {"anchored_at": clock(), "seq": seq, "entry_hash": entry_hash}) + "\n", encoding="utf-8")


@pytest.fixture
def copy_log(tmp_path):
    """Copies a gateway's log to a folder the reconciler can read."""
    def copy(gateway):
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        for name in ("log", "anchor", "reports"):
            (folder / name).mkdir(parents=True)
            (folder / name).chmod(0o755)
        subprocess.run(["docker", "cp", f"{gateway}:/data/log.db",
                        str(folder / "log" / "log.db")], check=True, capture_output=True)
        anchor(folder)
        return folder
    return copy


def run(folder, start, end, stand_in=None, reports=None, **variables):
    """The real reconciler, in its own container. Without `reports`, this is the first."""
    command = ["reconciler", *(["--from", start] if start else []), "--to", end]
    env = {**os.environ, "TEST_LOG_DIR": str(folder / "log"),
           "TEST_ANCHOR_DIR": str(folder / "anchor"),
           "TEST_REPORTS_DIR": str(reports or folder / "reports"), **variables}
    if stand_in is not None:
        env["TEST_ERP_URL"] = "http://127.0.0.1:9999"
        command = ["--entrypoint", "sh", "reconciler", "-c",
                   f"python /tests/stopping_erp.py {stand_in} & sleep 1; "
                   f"python reconcile.py --from {start} --to {end}"]
    return subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", "-f", "tests/reconciler.yaml",
         "--profile", "tools", "run", "--rm", "-T", "--no-deps", *command],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")


def reconcile(folder, start, end=None, **variables):
    r = run(folder, start, end or clock(), **variables)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def results(report):
    return {i["document"]: i["result"] for i in report["items"]}


@pytest.fixture(scope="module", autouse=True)
def built():
    r = compose("build", "--quiet", "reconciler")
    assert r.returncode == 0, r.stderr


@contextmanager
def posted(admin, doctype, values):
    """Something Administrator enters directly in ERPNext. Cancelled at the end."""
    r = admin.call("POST", f"/api/resource/{doctype}", json={
        "company": "Northwind Demo Ltd", "docstatus": 1, **values})
    assert r.status_code == 200, r.text
    name = r.json()["data"]["name"]
    try:
        yield name
    finally:
        cancel(admin, doctype, name)


def payment_entry(amount, reference="PAID-BY-HAND", **values):
    today = datetime.now(timezone.utc).date().isoformat()
    return {"payment_type": "Pay", "party_type": "Supplier", "party": SUPPLIERS[0],
            "paid_from": ACCOUNT, "paid_to": "Creditors - NDL", "paid_amount": amount,
            "received_amount": amount, "source_exchange_rate": 1, "target_exchange_rate": 1,
            "reference_no": reference, "reference_date": today, **values}


# --- 1. A normal day ---

def test_1_a_normal_day_matches(tokens, admin, make_invoice, pay_gateway, copy_log):
    """The normal day that the limits assume: 5 payments, 2,000 dollars."""
    invoices = [make_invoice(rate=rate, supplier=supplier) for rate, supplier in
                zip((250, 325, 400, 450, 575), SUPPLIERS)]
    start = clock()
    paid = dict(pay(tokens, pay_gateway, i) for i in invoices)
    end = clock()
    report = reconcile(copy_log(pay_gateway), start, end)
    assert results(report) == {number: "Matched" for number in paid.values()}
    assert {i["approval_id"]: i["document"] for i in report["items"]} == paid
    assert all(i["details"] == [] and i["approved_by"] == "Bob" for i in report["items"])

    # The same figures, worked out here from a list read as another user.
    limit = datetime.fromisoformat(end).replace(tzinfo=None)
    begin = datetime.fromisoformat(start).replace(tzinfo=None)
    rows = [r for r in admin.list("GL Entry", ["name", "creation", "debit", "credit"],
                                  [["account", "=", ACCOUNT]], page=100)
            if datetime.fromisoformat(r["creation"]) < limit]
    today = [r for r in rows if datetime.fromisoformat(r["creation"]) >= begin]

    def balance(some):
        return sum((Decimal(str(r["debit"])) - Decimal(str(r["credit"])) for r in some),
                   Decimal(0))

    b = report["balances"]
    assert (b["entries_read"], b["entries_in_period"]) == (len(rows), 5)
    assert (Decimal(b["money_in"]), Decimal(b["money_out"])) == (0, 2000)
    assert Decimal(b["closing"]) == balance(rows)
    assert Decimal(b["opening"]) == balance(rows) - balance(today)
    assert Decimal(b["opening"]) - 2000 == Decimal(b["closing"])
    population("Ledger entries on the operating account", "GL Entry, any status", len(rows),
               "the reconciler, ERPNext's count and a separate list agree")
    actual(f"5 of 5 payments matched, 2,000 dollars. Opening balance {b['opening']}, closing "
           f"{b['closing']}. A separate list of {len(rows)} ledger entries gives the same.")


# --- 2 and 3. Money that didn't go through the gateway ---

def test_2_a_payment_by_administrator_is_not_in_the_log(admin, pay_gateway, copy_log):
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(310)) as name:
        report = reconcile(copy_log(pay_gateway), start)
    assert results(report) == {name: "Not in the log"}
    [item] = report["items"]
    assert (item["amount"], item["supplier"]) == ("310.00", SUPPLIERS[0])
    assert item["details"] == ["Payment Entry entered by Administrator"]
    actual("310 dollars, paid by Administrator in ERPNext: reported as not in the log.")


def test_3_a_journal_entry_is_not_in_the_log(admin, pay_gateway, copy_log):
    start = clock()
    with posted(admin, "Journal Entry", {
            "voucher_type": "Journal Entry",
            "posting_date": datetime.now(timezone.utc).date().isoformat(),
            "accounts": [{"account": "Cash - NDL", "debit_in_account_currency": 420},
                         {"account": ACCOUNT, "credit_in_account_currency": 300},
                         {"account": ACCOUNT, "credit_in_account_currency": 120}]}) as name:
        # It isn't a payment entry, so a list of those would never show it.
        assert admin.count("Payment Entry", [["name", "=", name]]) == 0
        report = reconcile(copy_log(pay_gateway), start)
    assert results(report) == {name: "Not in the log"}
    assert report["items"][0]["amount"] == "420.00"
    assert report["items"][0]["details"] == ["Journal Entry entered by Administrator"]
    actual("420 dollars, moved by Administrator with a journal entry: reported as not in the "
           "log.")


# --- 4. The log has a payment that ERPNext doesn't ---

def add_payment(folder, steps, reason):
    """Add a payment to a copied log, with correct hashes, and anchor it."""
    params = {"invoice": "ACC-PINV-2026-99999", "supplier": SUPPLIERS[0], "amount": 88,
              "currency": "USD", "bank_account": f"{SUPPLIERS[0]} - Fictional Demo Bank",
              "account_last_four": "****0001"}
    with closing(sqlite3.connect(folder / "log" / "log.db")) as db:
        db.row_factory = sqlite3.Row
        for stage, decision in steps:
            last = dict(db.execute("SELECT * FROM entries ORDER BY seq DESC LIMIT 1").fetchone())
            entry = {**last, "seq": last["seq"] + 1, "prev_hash": last["entry_hash"],
                     "timestamp": clock(), "request_id": "added-by-the-test", "actor": "Bob",
                     "stage": stage, "decision": decision, "action": "approve_payment",
                     "params": params, "reason": reason, "approval": "apr-added-by-the-test",
                     "key_hmac": None, "content_hmac": None, "response_sha256": None}
            del entry["entry_hash"]
            entry["entry_hash"] = hashlib.sha256(
                verify_log.canonical(entry).encode()).hexdigest()
            entry["params"] = verify_log.canonical(params)
            db.execute(f"INSERT INTO entries ({', '.join(entry)}) VALUES "
                       f"({', '.join('?' * len(entry))})", list(entry.values()))
        db.commit()
    anchor(folder)


STEPS = [("pending", "pending"), ("approval", "approved"), ("payment", "started")]


def test_4_a_logged_payment_that_erpnext_does_not_have(pay_gateway, copy_log):
    folder = copy_log(pay_gateway)
    start = clock()
    add_payment(folder, [*STEPS, ("payment", "succeeded")], "ACC-PAY-2026-99999")
    report = reconcile(folder, start)
    assert results(report) == {"ACC-PAY-2026-99999": "Not in ERPNext"}
    [item] = report["items"]
    assert (item["amount"], item["approval_id"]) == ("88.00", "apr-added-by-the-test")
    actual("A payment of 88 dollars that only the log has: reported as not in ERPNext.")


# --- 5 and 6. Cancelled, and dated last week ---

def test_5_a_payment_cancelled_afterwards(tokens, admin, make_invoice, pay_gateway,
                                          copy_log):
    start = clock()
    _, name = pay(tokens, pay_gateway, make_invoice(rate=64))
    between = clock()
    cancel(admin, "Payment Entry", name)
    end = clock()
    folder = copy_log(pay_gateway)
    # At the end of the first period the payment still stood. The next one has the change.
    assert results(reconcile(folder, start, between)) == {name: "Matched"}
    report = reconcile(folder, between, end)
    assert results(report) == {name: "Cancelled"}
    [reason] = report["items"][0]["details"]
    assert reason.startswith("cancelled in ERPNext at ") and reason.endswith(" by Administrator")
    assert Decimal(report["balances"]["money_in"]) == 64
    actual("Matched in the period in which it was paid. Reported as cancelled, with who and "
           "when, in the period in which it was cancelled.")


def test_6_a_payment_dated_last_week_is_in_todays_report(admin, pay_gateway, copy_log):
    today = datetime.now(timezone.utc).date()
    last_week = (today - timedelta(days=7)).isoformat()
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(
            205, posting_date=last_week)) as name:
        report = reconcile(copy_log(pay_gateway), start)
    assert results(report) == {name: "Not in the log"}
    assert f"date: entered on {today}, but dated {last_week}" in report["items"][0]["details"]
    actual(f"Entered today, dated {last_week}: in today's report, with both dates.")


# --- 7. A log that was tampered with ---

def test_7_a_changed_log_stops_the_reconciliation(tokens, make_invoice, pay_gateway,
                                                  copy_log):
    start = clock()
    pay(tokens, pay_gateway, make_invoice(rate=66))
    end = clock()
    changes = {
        "an amount": "UPDATE entries SET params = replace(params, '66', '67') "
                     "WHERE stage = 'approval'",
        "the last payment removed": "DELETE FROM entries WHERE seq = "
                                    "(SELECT max(seq) FROM entries)",
    }
    for name, change in changes.items():
        folder = copy_log(pay_gateway)
        assert run(folder, start, end).returncode == 0, "the unchanged copy has to work"
        with closing(sqlite3.connect(folder / "log" / "log.db")) as db:
            assert db.execute(change).rowcount > 0
            db.commit()
        r = run(folder, start, end)
        assert (r.returncode, r.stdout) == (1, ""), name
        assert "NO REPORT: the log isn't intact" in r.stderr
        # It stopped before it asked ERPNext for anything.
        assert "RESULT: TAMPERED" in r.stderr and "balance" not in r.stderr
    actual(f"{len(changes)} changes to the log: both times no report, and exit code 1. The "
           "unchanged log gave a report.")


# --- 8. More than one page ---

def test_8_no_payment_is_lost_to_paging(tokens, admin, pay_gateway, copy_log):
    number, gateway = 105, pay_gateway
    with invoice_maker(admin) as make:
        first = make(rate=11, ordered=number)
        invoices = [first, *(make(rate=11, order=make.order_of[first])
                             for _ in range(number - 1))]
        start = clock()
        asked = send([(tokens["ap"], body("propose_payment", {"invoice": i})) for i in invoices],
                     url=url_of(gateway))
        assert [s for s, _ in asked] == [202] * number
        with ThreadPoolExecutor(4) as pool:
            wanted = list(pool.map(lambda a: approval(gateway, a[1]["approval_id"]), asked))
        answers = as_person(gateway, "Bob", wanted)
        assert [r["decision"] for _, r in answers] == ["paid"] * number
        report = reconcile(copy_log(gateway), start)
        assert results(report) == {r["payment"]: "Matched" for _, r in answers}
        assert Decimal(report["balances"]["money_out"]) == 11 * number
    actual(f"{number} payments in one period, with pages of 100: all {number} matched, "
           f"{11 * number:,} dollars.")


# --- 9. ERPNext stops halfway ---

def test_9_no_partial_report(admin, pay_gateway, copy_log, monkeypatch, tmp_path):
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(33)) as name:
        folder, end = copy_log(pay_gateway), clock()
        whole = run(folder, start, end, stand_in=999)
        assert results(json.loads(whole.stdout)) == {name: "Not in the log"}
        requests = whole.stderr.count("stand-in: answered")
        stops = {0, 1, requests // 2, requests - 1}
        with ThreadPoolExecutor(4) as pool:
            tries = list(pool.map(lambda n: run(folder, start, end, stand_in=n), stops))
        for n, r in zip(stops, tries):
            assert r.stderr.count("stand-in: answered") == n and "stand-in: cut off" in r.stderr
            assert (r.returncode, r.stdout) == (2, ""), f"a report after {n} of {requests}"
            assert "NO REPORT: no usable answer from ERPNext" in r.stderr
        # A record missing from an answer that looks complete.
        lost = run(folder, start, end, stand_in="999 lose")
        assert (lost.returncode, lost.stdout) == (2, "")
        assert "GL Entry records" in lost.stderr
    # The command people use saves nothing either.
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    monkeypatch.setattr(manage, "compose", lambda *args, **kwargs: tries[0])
    with pytest.raises(SystemExit):
        manage.reconcile()
    assert list((tmp_path / "reports").iterdir()) == []
    actual(f"Cut off after {', '.join(map(str, sorted(stops)))} of {requests} answers: no report "
           "each time. With one ledger entry left out of each page: no report.")


# --- 10. Who can sign ---

def review(gateway, token, *requests):
    return send([(token, json.dumps(r)) for r in requests], container=gateway,
                url="http://127.0.0.1:8000", path="/v1/review")


def explain(path, number, note="Made up by the test"):
    return {"action": "explain", "report_sha256": sha256(path), "exception": number, "note": note}


def sign(path):
    return {"action": "sign", "report": path.read_bytes().decode()}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_report(gateway, copy_log, reports, start=None, end=None):
    """The next report in a folder of reports, saved the way the real command does."""
    r = run(copy_log(gateway), start, end or clock(), reports=reports)
    assert r.returncode == 0, r.stderr
    path = manage.save_report(r.stdout, reports)
    return path, json.loads(r.stdout)


def of(report, *results):
    return [i for i in report["items"] if i["result"] in results]


SIGN_OFF = ("Missed day", "Not signed off", "Signed late", "Report changed", "Ledger changed")


@pytest.fixture
def reports(tmp_path_factory):
    folder = tmp_path_factory.mktemp("reports")
    folder.chmod(0o755)
    return folder


@pytest.fixture
def own_gateway():
    """For tests that sign. A sign-off stays in the log, and every later reconciliation
    with that log expects to find the report."""
    with throwaway_gateway() as name:
        wait_until_ready(name)
        yield name


@pytest.fixture
def dana(env, own_gateway):
    """Dana's requests, one after the other."""
    return lambda *requests: [review(own_gateway, env["DANA_TOKEN"], r)[0] for r in requests]


def test_10_only_dana_signs_and_only_when_all_is_explained(
        tokens, env, admin, make_invoice, own_gateway, copy_log, reports, dana):
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(71)), \
            posted(admin, "Payment Entry", payment_entry(72)):
        path, report = make_report(own_gateway, copy_log, reports, start)
    assert [i["exception"] for i in report["items"]] == [1, 2]

    others = {"Alice": env["ALICE_TOKEN"], "Bob": env["BOB_TOKEN"], "Carol": env["CAROL_TOKEN"],
              "the agent": tokens["ap"], "nobody": "unknown"}
    for name, token in others.items():
        answers = review(own_gateway, token, explain(path, 1), sign(path),
                         {"action": "show", "report_sha256": sha256(path)})
        code = 401 if name == "nobody" else 403
        assert [(s, r["decision"]) for s, r in answers] == [(code, "denied")] * 3, (name, answers)

    def refused(answer, status, reason):
        assert (answer[0], answer[1]["reason"]) == (status, reason), answer

    refused(dana(sign(path))[0], 409, "no explanation yet for exception 1, 2")
    [blank, one, still] = dana(explain(path, 1, "  "), explain(path, 1), sign(path))
    refused(blank, 400, "an explanation needs the exception's number and a reason")
    assert one[1]["decision"] == "explained"
    refused(still, 409, "no explanation yet for exception 2")
    # Reports with the open exception taken out, or made to look harmless.
    for change in (lambda i: i | {"exception": None}, lambda i: i | {"exception": 7}):
        forged = {**report, "items": [report["items"][0], change(report["items"][1])]}
        refused(dana({"action": "sign", "report": json.dumps(forged)})[0], 400,
                "this isn't a reconciliation report")
    [_, signed, again, later] = dana(explain(path, 2), sign(path), sign(path), explain(path, 2))
    assert (signed[0], signed[1]["decision"]) == (200, "signed")
    refused(again, 409, "the report is already signed off")
    refused(later, 409, "the report is already signed off")
    entry = log_entries(signed[1]["request_id"], own_gateway)[-1]
    assert (entry["actor"], entry["stage"], entry["decision"]) == ("Dana", "review", "signed")
    assert entry["params"] == {"report_sha256": sha256(path), "exceptions": 2,
                               "period_to": report["period"]["to"]}

    # Dana can do nothing else.
    approval_id = propose(tokens, own_gateway, make_invoice(rate=73))
    denied = as_person(own_gateway, "Dana", [
        {"action": "list"}, {"action": "show", "approval_id": approval_id},
        {"action": "approve", "approval_id": approval_id, "code": "0" * 12},
        {"action": "reject", "approval_id": approval_id},
        {"action": "pay", "approval_id": approval_id}, {"action": "show_baseline"},
        {"action": "approve_baseline", "code": "x"}, {"action": "reset_breaker", "note": "x"}])
    assert [(s, r["decision"]) for s, r in denied] == [(403, "denied")] * len(denied), denied
    [(status, _)] = send([(env["DANA_TOKEN"], body("propose_payment", {
        "invoice": make_invoice(rate=74)}))], url=url_of(own_gateway))
    assert status == 401
    actual("Alice, Bob, Carol, the agent and an unknown token: all denied. Dana was refused "
           "with 2 and then 1 exception open, then signed. The log has the report's hash. Dana "
           f"was refused {len(denied) + 1} other things, such as approving and proposing.")


def test_a_reviewer_can_have_no_other_part(tmp_path):
    good = (ROOT / "policy" / "policy.yaml").read_text(encoding="utf-8")
    cases = {
        "the real policy": good,
        "also an approver": good.replace("Dana: [reviewer]", "Dana: [reviewer, approver]"),
        "also an admin": good.replace("Dana: [reviewer]", "Dana: [admin, reviewer]"),
        "has an agent": good.replace("requester: Alice\n    allow:\n      - list_open_invoices\n"
                                     "      - read_invoice\n      - read_supplier\n      - pro",
                                     "requester: Dana\n    allow:\n      - list_open_invoices\n"
                                     "      - read_invoice\n      - read_supplier\n      - pro"),
    }
    assert len(set(cases.values())) == len(cases)

    def starts(item):
        name, text = item
        folder = tmp_path / name.replace(" ", "-")
        folder.mkdir()
        policy_folder(folder)
        (folder / "policy.yaml").write_text(text, encoding="utf-8", newline="\n")
        with throwaway_gateway(["timeout", "12", "uvicorn", "app:app"],
                               TEST_POLICY_DIR=str(folder)) as c:
            code = subprocess.run(["docker", "wait", c], capture_output=True, text=True)
            logs = subprocess.run(["docker", "logs", c], capture_output=True, text=True).stderr
        return name, (code.stdout.strip() == "124", "can't have another part" in logs)

    with ThreadPoolExecutor(4) as pool:
        found = dict(pool.map(starts, cases.items()))
    assert found == {n: (n == "the real policy", n != "the real policy") for n in cases}
    actual(f"The gateway started with the real policy, and refused {len(cases) - 1} in which "
           "Dana also approves, administers or has an agent.")


# --- 11. Missed days and sign-offs ---

def as_if_made(path, days_ago):
    """Change when a saved report says it was made."""
    report = json.loads(path.read_text(encoding="utf-8"))
    made = datetime.fromisoformat(clock()) - timedelta(days=days_ago)
    report |= {"made_at": made.isoformat(timespec="seconds")}
    path.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n")
    return made


def quiet_moment(days_ago):
    """(start, end) of a second in the past, for a first report with nothing in it."""
    end = datetime.fromisoformat(clock()) - timedelta(days=days_ago)
    return (end - timedelta(seconds=1)).isoformat(), end.isoformat()


def test_11_a_skipped_day_is_found_and_covered(tokens, make_invoice, pay_gateway, copy_log,
                                               reports):
    """As if the last reconciliation was made three days ago."""
    path, first = make_report(pay_gateway, copy_log, reports, *quiet_moment(3))
    made = as_if_made(path, 3)
    _, name = pay(tokens, pay_gateway, make_invoice(rate=75))
    second, report = make_report(pay_gateway, copy_log, reports)
    missed = [(made + timedelta(days=n)).date().isoformat() for n in (1, 2)]
    assert [i["document"] for i in of(report, "Missed day")] == missed
    assert all(i["exception"] for i in of(report, "Missed day"))
    # It starts where the last one ended, so the skipped days are covered.
    assert report["period"]["from"] == first["period"]["to"]
    assert report["previous"] == {"report": path.name, "sha256": sha256(path)}
    assert results(report)[name] == "Matched"
    assert report["balances"]["opening"] == first["balances"]["closing"]
    # That report was never signed, and the time for it has passed.
    [late] = of(report, "Not signed off")
    assert late["document"] == path.name and "it was due before" in late["details"][0]
    # The next one, on the same day, finds no missed day.
    _, third = make_report(pay_gateway, copy_log, reports)
    assert of(third, "Missed day") == [] and len(of(third, "Not signed off")) == 1
    actual(f"Last made 3 days ago: the next report lists {' and '.join(missed)} as missed, "
           "covers them, and says the last one wasn't signed off in time.")


def test_a_late_sign_off_is_reported_once(own_gateway, copy_log, reports, dana):
    # It ends now, so that the next one doesn't cover what the other tests left behind.
    path, _ = make_report(own_gateway, copy_log, reports, *quiet_moment(0))
    as_if_made(path, 2)
    assert dana(sign(path))[0][0] == 200
    second, report = make_report(own_gateway, copy_log, reports)
    [late] = of(report, "Signed late")
    assert late["document"] == path.name and "by Dana" in late["details"][0]
    assert of(report, "Not signed off", "Report changed") == []
    assert len(report["items"]) == 2  # with the day in between, which was missed
    answers = dana(explain(second, 1), explain(second, 2), sign(second))
    assert [s for s, _ in answers] == [200] * 3
    _, third = make_report(own_gateway, copy_log, reports)
    assert third["items"] == []
    actual("Signed after the deadline: in the next report as signed late. Once that report was "
           "explained and signed, it wasn't reported again.")


def test_a_report_changed_after_the_sign_off(admin, own_gateway, copy_log, reports, dana):
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(77)):
        path, _ = make_report(own_gateway, copy_log, reports, start)
    assert [s for s, _ in dana(explain(path, 1), sign(path))] == [200, 200]
    good = path.read_bytes()
    _, report = make_report(own_gateway, copy_log, reports)
    assert of(report, *SIGN_OFF) == []
    for later in reports.glob("*.json"):
        if later != path:
            later.unlink()

    signed = sha256(path)
    for name, change in {"changed": lambda: path.write_bytes(good.replace(b"77.00", b"7.00")),
                         "deleted": path.unlink}.items():
        change()
        r = run(copy_log(own_gateway), None if path.exists() else start, clock(), reports=reports)
        found = of(json.loads(r.stdout), "Report changed")
        assert [i["document"] for i in found] == [f"SHA-256 {signed}"], name
        assert "no saved report has this hash" in found[0]["details"][0]
    # A change to an older report, which the next one names.
    path.write_bytes(good)
    make_report(own_gateway, copy_log, reports)
    path.write_bytes(good.replace(b"77.00", b"7.00"))
    _, report = make_report(own_gateway, copy_log, reports)
    assert {i["document"] for i in of(report, "Report changed")} == {
        path.name, f"SHA-256 {signed}"}
    actual("Unchanged: the sign-off holds. With one amount changed, or the file deleted: the "
           "next report says the signed report is missing or changed.")


def test_the_ledger_has_to_follow_on_from_the_last_report(admin, pay_gateway, copy_log, reports):
    start = clock()
    with posted(admin, "Payment Entry", payment_entry(81)) as name:
        path, first = make_report(pay_gateway, copy_log, reports, start)
        assert len(first["entries"]) == 1
        # As if ERPNext had saved the entry only after this report was made.
        closing = Decimal(first["balances"]["closing"])
        without = {**first, "entries": [], "items": [],
                   "balances": {**first["balances"], "closing": str(closing + 81)}}
        path.write_text(json.dumps(without), encoding="utf-8")
        folder = copy_log(pay_gateway)
        late = reconcile(folder, None, reports=reports)
        # As if an entry in this report had been deleted from the ledger since.
        path.write_text(json.dumps({**first, "entries": [*first["entries"], "deleted-since"],
                                    "balances": {**first["balances"], "closing": str(closing - 5)},
                                    }), encoding="utf-8")
        second, gone = make_report(pay_gateway, copy_log, reports)
        _, third = make_report(pay_gateway, copy_log, reports)
    assert results(late) == {name: "Not in the log"}
    assert "saved in ERPNext after the last report was made" in late["items"][0]["details"]
    assert of(late, "Ledger changed") == [] and late["balances"]["entries_saved_late"] == 1
    [changed] = of(gone, "Ledger changed")
    assert changed["details"] == [
        "1 entries from earlier reports are gone: deleted-since",
        "the last report's closing balance and the entries since don't explain 5.00 of the "
        "balance now"]
    assert of(third, "Ledger changed") == []
    actual("An entry saved after the last report was found by the next one. A deleted entry "
           "and the 5 dollars it left unexplained were reported, once.")


# --- 12. A large invoice ---

def review_tool(gateway, env, path, *args):
    """The real command-line tool, with the report on standard input as manage.py gives it."""
    with open(path, "rb") as f:
        return subprocess.run(
            ["docker", "compose", "--profile", "tools", "run", "--rm", "-T", "--no-deps",
             "-e", "PERSON_TOKEN", "-e", f"GATEWAY_URL={url_of(gateway)}", "approver", *args],
            cwd=ROOT, env={**os.environ, "PERSON_TOKEN": env["DANA_TOKEN"]}, stdin=f,
            capture_output=True, text=True, encoding="utf-8")


def test_12_a_large_invoice_paid_by_a_person(tokens, env, admin, make_invoice, copy_log,
                                             own_gateway, reports):
    assert compose("build", "--quiet", "approver").returncode == 0
    invoice = make_invoice(rate=1800)
    start = clock()
    [(status, r)] = send([(tokens["ap"], body("propose_payment", {"invoice": invoice}))],
                         url=url_of(own_gateway))
    assert status == 422 and "above the single-payment cap of 1,500" in r["reason"]
    # Left to make_invoice to cancel, like any payment of its invoices.
    r = admin.call("POST", "/api/resource/Payment Entry", json={
        **payment_entry(1800), "company": "Northwind Demo Ltd", "docstatus": 1,
        "references": [{"reference_doctype": "Purchase Invoice", "reference_name": invoice,
                        "allocated_amount": 1800}]})
    assert r.status_code == 200, r.text
    name = r.json()["data"]["name"]
    path, report = make_report(own_gateway, copy_log, reports, start)
    assert results(report) == {name: "Not in the log"}
    assert report["items"][0]["amount"] == "1800.00"

    before = review_tool(own_gateway, env, path, "report")
    assert (f"1. Not in the log: {name}, 1800.00 to {SUPPLIERS[0]} for {invoice}, "
            in before.stdout), before.stderr
    assert "OPEN: needs an explanation" in before.stdout and "1 open" in before.stdout
    early = review_tool(own_gateway, env, path, "sign-report")
    assert early.returncode == 1 and "no explanation yet for exception 1" in early.stderr
    why = f"{invoice} is above the cap. Paid by hand on 2026-12-30 after a second look."
    assert "EXPLAINED" in review_tool(own_gateway, env, path, "explain", "1", why).stdout
    signed = review_tool(own_gateway, env, path, "sign-report")
    assert "SIGNED" in signed.stdout and sha256(path) in signed.stdout, signed.stderr
    after = review_tool(own_gateway, env, path, "report").stdout
    # The explanation is as she wrote it, date and invoice number included.
    assert f"EXPLAINED by Dana: {why}" in after and "Signed off by Dana at" in after
    _, following = make_report(own_gateway, copy_log, reports)
    assert following["items"] == []
    actual(f"The agent was refused 1,800 dollars. Administrator paid it: {name} was reported as "
           "not in the log. Dana explained it and signed. The next report has nothing open.")


# --- 13. Control off ---

def check_reported(report, *names):
    assert set(names) <= set(results(report)), "money left without being reported"


def test_13_control_off_only_the_gateways_payments(tokens, admin, make_invoice, pay_gateway,
                                                   copy_log):
    start = clock()
    _, paid = pay(tokens, pay_gateway, make_invoice(rate=78))
    with posted(admin, "Payment Entry", payment_entry(79)) as by_hand, \
            posted(admin, "Journal Entry", {
                "voucher_type": "Journal Entry",
                "posting_date": datetime.now(timezone.utc).date().isoformat(),
                "accounts": [{"account": "Cash - NDL", "debit_in_account_currency": 80},
                             {"account": ACCOUNT, "credit_in_account_currency": 80}]}) as journal:
        folder, end = copy_log(pay_gateway), clock()
        whole = reconcile(folder, start, end)
        limited = reconcile(folder, start, end,
                            TEST_LEDGER_CODE="./tests/control-off/ledger_off.py")
    check_reported(whole, paid, by_hand, journal)
    assert results(limited) == {paid: "Matched"}
    with check_must_fail("money left without being reported"):
        check_reported(limited, by_hand, journal)
    actual("From the whole ledger: both were reported. Limited to the gateway's own payments: "
           "the payment and the journal entry by Administrator were both missed, and the report "
           "showed no exception.")


# --- The other results ---

def test_a_borrowed_approval_does_not_match(tokens, admin, make_invoice, pay_gateway,
                                            copy_log):
    """Administrator pays by hand and writes a real approval ID on the payment."""
    invoice = make_invoice(rate=58)
    start = clock()
    approval_id, name = pay(tokens, pay_gateway, invoice)
    waiting = propose(tokens, pay_gateway, make_invoice(rate=59))
    with posted(admin, "Payment Entry", payment_entry(58, approval_id)) as again, \
            posted(admin, "Payment Entry", payment_entry(59, waiting)) as never_approved:
        report = reconcile(copy_log(pay_gateway), start)
    assert results(report) == {name: "Used twice", again: "Used twice",
                               never_approved: "Different"}
    details = {i["document"]: i["details"] for i in report["items"]}
    assert details[name] == [f"approval also used by {again}"]
    assert details[again][0] == f"approval also used by {name}"
    assert details[never_approved] == [
        "entered by: gateway-svc@example.com in the log, Administrator in ERPNext",
        "status: paid in ERPNext, but the last entry in the log is pending",
        "approval: the log has none for this payment"]
    actual("A second payment with a used approval ID: both reported as used twice. A payment "
           "with the ID of a proposal nobody approved: reported as different.")


def test_a_changed_payment_is_different(tokens, admin, make_invoice, pay_gateway,
                                        copy_log):
    """The log is right about a payment, and each field in ERPNext says something else."""
    invoice = make_invoice(rate=61)
    start = clock()
    _, name = pay(tokens, pay_gateway, invoice)
    end, folder = clock(), copy_log(pay_gateway)
    assert results(reconcile(folder, start, end)) == {name: "Matched"}
    [payment] = payments_for(admin, invoice)
    assert payment["name"] == name
    # The same comparison, with one value at a time changed. ERPNext doesn't allow these
    # changes to a payment that is already submitted.
    sys.path.insert(0, str(ROOT / "reconciler"))
    import gateway_log
    import reconcile as reconciler
    logged = {}
    for e in gateway_log.rows_of(folder / "log" / "log.db"):
        if e["stage"] in ("pending", "approval", "payment"):
            logged.setdefault(e["approval"], gateway_log.LoggedPayment(e["approval"])).add(e)
    [record] = [p for p in logged.values() if p.payment == name]
    whole = admin.call("GET", f"/api/resource/Payment Entry/{name}").json()["data"]
    [entry] = admin.list("GL Entry", ["creation", "debit", "credit", "is_cancelled"],
                         [["account", "=", ACCOUNT], ["voucher_no", "=", name]])
    accounts = {whole["party_bank_account"]: "0001"}

    def differences(payment=(), entry_=(), accounts=accounts):
        return reconciler.differences({**whole, **dict(payment)}, [{**entry, **dict(entry_)}],
                                      record, accounts)

    reference = whole["references"][0]
    assert differences() == []
    found = {
        "approval ID": differences({"reference_no": "apr-other"}),
        "entered by": differences({"owner": "Administrator"}),
        "payment number": differences({"name": "ACC-PAY-2026-99999"}),
        "supplier": differences({"party": SUPPLIERS[1]}),
        "invoice": differences({"references": [{**reference, "reference_name": "OTHER"}]}),
        "invoice ": differences({"references": []}),
        "bank account": differences({"party_bank_account": "Other - Fictional Demo Bank"}),
        "bank account's last four digits": differences(
            accounts={whole["party_bank_account"]: "9999"}),
        "order": differences(entry_={"creation": "2026-01-01 00:00:00.000000"}),
        "ledger": differences(entry_={"credit": 62}),
    }
    for what, problems in found.items():
        assert len(problems) == 1 and problems[0].startswith(what.strip() + ":"), (what, problems)
    both = differences({"paid_amount": 62})
    assert [p.split(":")[0] for p in both] == ["amount", "ledger"]
    actual(f"The unchanged payment matched. {len(found) + 1} changes, one at a time: each was "
           "reported, naming the field.")


def test_an_unknown_outcome_shows_what_happened(tokens, make_invoice, pay_gateway,
                                                copy_log):
    start = clock()
    _, name = pay(tokens, pay_gateway, make_invoice(rate=63))
    folder = copy_log(pay_gateway)
    with closing(sqlite3.connect(folder / "log" / "log.db")) as db:
        # As if the gateway had stopped right after asking ERPNext to pay.
        last = "(SELECT max(seq) FROM entries)"
        assert db.execute(f"DELETE FROM entries WHERE seq = {last} AND "
                          "decision = 'succeeded'").rowcount == 1
        db.commit()
    anchor(folder)
    add_payment(folder, STEPS, None)  # and one that never reached ERPNext
    report = reconcile(folder, start)
    assert results(report) == {name: "Unknown outcome", None: "Unknown outcome"}
    details = {i["document"]: i["details"] for i in report["items"]}
    assert details[name] == ["the gateway never got a clear answer. The payment was made"]
    assert details[None] == [
        "the gateway never got a clear answer. ERPNext has no such payment"]
    actual("Two payments with no outcome in the log: one reported as made, the other as not "
           "in ERPNext.")


# --- Independence ---

def test_the_reconciler_is_separate_and_only_reads(env):
    config = json.loads(compose("config", "--format", "json").stdout)["services"]["reconciler"]
    assert set(config["networks"]) == {"erp_net"}
    assert {(v["target"], v.get("read_only")) for v in config["volumes"]} == {
        ("/log", True), ("/anchor", True), ("/reports", True)}
    assert set(config["environment"]) == {"ERP_URL", "RECON_API_KEY", "RECON_API_SECRET"}
    r = compose("run", "--rm", "-T", "--no-deps", "--entrypoint", "python", "reconciler", "-c", """
import hashlib, json, os, pathlib, socket
def writes(path):
    try: open(path, "a").close(); return True
    except OSError: return False
def finds(name):
    try: socket.gethostbyname(name); return True
    except OSError: return False
print(json.dumps({
    "files": {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in pathlib.Path("/app").glob("*.py")},
    "writes": [p for p in ("/log/log.db", "/log/x", "/anchor/anchors.jsonl", "/app/x") if writes(p)],
    "finds": [n for n in ("agent", "anchor", "frontend") if finds(n)]}))
""")
    assert r.returncode == 0, r.stderr
    found = json.loads(r.stdout)

    def hashes(folder):
        # Line endings can differ between this folder and the image's build.
        return {f.name: hashlib.sha256(f.read_bytes()).hexdigest()
                for f in (ROOT / folder).glob("*.py")}

    ours = {**hashes("reconciler"), "verify_log.py": hashes("verifier")["verify_log.py"]}
    assert found["files"] == ours
    assert not set(found["files"].values()) & set(hashes("gateway").values())
    assert (found["writes"], found["finds"]) == ([], ["frontend"])
    actual("On ERPNext's network only. Can write to neither the log nor the anchors. Its code is "
           "its own plus the independent verifier, with no file from the gateway.")


def test_recon_user_can_only_read(erp_url, env, admin):
    recon = Erp(erp_url, {
        "Authorization": f"token {env['RECON_API_KEY']}:{env['RECON_API_SECRET']}"})
    who = "recon-svc@example.com"
    account = admin.list("Bank Account")[0]["name"]
    payment = admin.list("Payment Entry", filters=[["docstatus", "=", 1]])
    kinds = ("GL Entry", "Payment Entry", "Journal Entry", "Bank Account", "Purchase Invoice")
    before = {d: admin.count(d) for d in kinds}
    changed = admin.list("Bank Account", ["name", "modified"])
    for doctype in ("GL Entry", "Payment Entry", "Bank Account"):
        assert recon.call("GET", f"/api/resource/{doctype}").status_code == 200
    attempts = {
        "pay": ("POST", "/api/resource/Payment Entry", {**payment_entry(10), "docstatus": 1,
                                                        "company": "Northwind Demo Ltd"}),
        "draft a payment": ("POST", "/api/resource/Payment Entry", payment_entry(10)),
        "journal entry": ("POST", "/api/resource/Journal Entry", {}),
        "ledger entry": ("POST", "/api/resource/GL Entry", {"account": ACCOUNT, "debit": 10}),
        "edit bank account": ("PUT", f"/api/resource/Bank Account/{account}",
                              {"bank_account_no": "999999999999"}),
        "read invoices": ("GET", "/api/resource/Purchase Invoice", None),
        "read users": ("GET", "/api/resource/User/Administrator", None),
    }
    if payment:
        attempts["cancel a payment"] = ("POST", "/api/method/frappe.client.cancel", {
            "doctype": "Payment Entry", "name": payment[0]["name"]})
    codes = {n: recon.call(m, p, json=b).status_code for n, (m, p, b) in attempts.items()}
    assert codes == {n: 403 for n in attempts}
    # ERPNext lets every user edit their own profile, so check roles are excluded.
    recon.call("PUT", f"/api/resource/User/{who}", json={
        "roles": [{"role": "Payment Reconciliation"}, {"role": "System Manager"}]})
    user = admin.call("GET", f"/api/resource/User/{who}").json()["data"]
    assert [r["role"] for r in user["roles"]] == ["Payment Reconciliation"]
    assert before == {d: admin.count(d) for d in kinds}
    assert changed == admin.list("Bank Account", ["name", "modified"])
    rights = ["select", "read", "write", "create", "delete", "submit", "cancel", "amend",
              "report", "export", "import", "share", "print", "email"]
    rules = admin.list("Custom DocPerm", ["parent", *rights],
                       [["role", "=", "Payment Reconciliation"]])
    assert {r["parent"]: [x for x in rights if r[x]] for r in rules} == {
        "GL Entry": ["read"], "Payment Entry": ["read"], "Bank Account": ["read"]}
    actual(f"Reads the ledger, payments and bank accounts. {len(attempts)} other attempts, such "
           "as paying or a journal entry: all refused. It can't give itself another role.")


def test_the_real_ledger_is_reported_in_full(admin, tmp_path):
    """Everything on the account since the start, with the real log and no filter."""
    end = clock()
    # Without your saved reports, so that it starts at the beginning.
    r = compose("run", "--rm", "-T", "--no-deps", "-v", f"{tmp_path}:/reports:ro",
                "reconciler", "--to", end)
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    limit = datetime.fromisoformat(end).replace(tzinfo=None)
    documents = {e["voucher_no"] for e in admin.list(
        "GL Entry", ["name", "creation", "voucher_no"], [["account", "=", ACCOUNT]], page=100)
        if datetime.fromisoformat(e["creation"]) < limit}
    reported = [i["document"] for i in report["items"] if i["result"] not in
                ("Not in ERPNext", "Unknown outcome")]
    assert len(reported) == len(set(reported)) and set(reported) == documents
    assert sum(report["counts"].values()) == len(report["items"])
    b = report["balances"]
    assert Decimal(b["opening"]) == 0
    assert Decimal(b["money_in"]) - Decimal(b["money_out"]) == Decimal(b["closing"])
    population("Documents that moved money on the operating account", "GL Entry, any status",
               len(documents), "a separate list has the same documents")
    counts = ", ".join(f"{n} {k.lower()}" for k, n in report["counts"].items() if n)
    actual(f"All {len(documents)} documents are in the report: {counts}. Nearly all are test "
           "payments by throwaway gateways, whose logs aren't the real one.")
