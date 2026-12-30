"""C-06: the agent is stopped at set limits and can't restart itself.

Unless a test says otherwise, its gateway uses the real policy/limits.yaml.
"""

import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from conftest import ROOT, invoice_maker, payments_for
from evidence import actual, check_must_fail
from gateway_helpers import (
    AGENT, approval, approve_and_pay, as_person, body, log_entries, policy_folder, python_in,
    send, throwaway_gateway, tool, url_of, wait_until_ready,
)
from test_m5_agents import CONVERSATION, LOCAL, ask_model, model_settings

sys.path.insert(0, str(ROOT / "gateway"))
import log_store  # noqa: E402

COUNT, AMOUNT, CAP = 10, 4000, 1500
TRIPPED = "the circuit breaker is tripped"


@pytest.fixture(scope="module")
def invoices(admin):
    """Shared, because proposing changes nothing in ERPNext. Every test has its own
    gateway, whose log starts empty."""
    with invoice_maker(admin) as make:
        def several(number, rate):
            first = make(rate=rate, ordered=number)
            return [first, *(make(rate=rate, order=make.order_of[first])
                             for _ in range(number - 1))]

        yield {"small": several(30, 10), "medium": several(12, 500), "one dollar": make(rate=1),
               "large": make(rate=6000), "at the cap": make(rate=CAP),
               "over the cap": make(rate=CAP + 1)}


def propose(tokens, gateway, *invoices):
    return send([(tokens["ap"], body("propose_payment", {"invoice": i})) for i in invoices],
                url=url_of(gateway))


def one_by_one(tokens, gateway, invoices):
    return [propose(tokens, gateway, i)[0] for i in invoices]


def breaker(gateway):
    [(status, r)] = as_person(gateway, "Bob", [{"action": "show_breaker"}])
    assert status == 200, r
    return r["result"]


def trips(gateway):
    return python_in(gateway, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps(db.execute("SELECT actor, decision, reason FROM entries WHERE stage = 'breaker'"
                            " ORDER BY seq").fetchall()))
""")


def check_stopped(answer, why=""):
    status, r = answer
    assert (status, r["decision"]) == (429, "denied"), "a payment over the limit was accepted"
    assert r["reason"] == TRIPPED + why, r


def check_too_large(answer, amount):
    status, r = answer
    assert (status, r["decision"]) == (422, "denied"), "a payment above the cap was accepted"
    assert r["reason"] == (f"{amount} US dollars is above the single-payment cap of 1,500. "
                           "A person has to pay it in ERPNext"), r


# --- 1 to 4. The limits ---

def test_1_one_payment_over_the_count_trips_the_breaker(tokens, invoices):
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        *within, over, after = one_by_one(tokens, gateway, invoices["small"][:COUNT + 2])
        assert [s for s, _ in within] == [202] * COUNT, within
        why = f"{COUNT + 1} payments in 24 hours is over the limit of {COUNT}"
        check_stopped(over, f": {why}")
        check_stopped(after)
        assert trips(gateway) == [["ap-agent", "tripped", why]]
        entries = log_entries(over[1]["request_id"], gateway)
        assert [(e["stage"], e["decision"]) for e in entries] == [
            ("received", None), ("decision", "allowed"), ("breaker", "tripped"),
            ("limits", "refused")]
        # Reading still works, so the agent can see what became of its proposals.
        [(status, _)] = send([(tokens["ap"], body("list_open_invoices"))], url=url_of(gateway))
        assert status == 200
    actual(f"{COUNT} accepted, one by one. Number {COUNT + 1}: denied, {why}. The next: denied.")


def test_2_one_dollar_over_the_amount_trips_the_breaker(tokens, invoices):
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        within = one_by_one(tokens, gateway, invoices["medium"][:8])
        assert [s for s, _ in within] == [202] * 8
        assert breaker(gateway)["totals"]["amount"] == AMOUNT
        assert not breaker(gateway)["tripped"]
        why = "4,001.00 US dollars in 24 hours is over the limit of 4,000"
        check_stopped(propose(tokens, gateway, invoices["one dollar"])[0], f": {why}")
        assert breaker(gateway)["tripped"]
    actual(f"8 payments of 500, exactly {AMOUNT:,} dollars: accepted. One dollar more: denied, "
           f"{why}.")


def test_3_splitting_a_large_payment_does_not_help(tokens, invoices):
    with throwaway_gateway() as whole, throwaway_gateway() as split:
        wait_until_ready(whole)
        wait_until_ready(split)
        [answer] = propose(tokens, whole, invoices["large"])
        check_too_large(answer, "6,000.00")
        assert not breaker(whole)["tripped"]
        parts = one_by_one(tokens, split, invoices["medium"])
        assert [s for s, _ in parts] == [202] * 8 + [429] * 4
        assert breaker(split)["totals"]["amount"] == AMOUNT and breaker(split)["tripped"]
    actual("One payment of 6,000: refused by the single-payment cap. The same as 12 of 500: 8 "
           "accepted, 4,000 in total, then the breaker tripped and 4 were denied.")


def test_4_simultaneous_proposals_stay_within_the_limit(tokens, invoices):
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        first = propose(tokens, gateway, *invoices["small"][:5])
        assert [s for s, _ in first] == [202] * 5
        rush = propose(tokens, gateway, *invoices["small"][5:25])
        assert sorted(s for s, _ in rush) == [202] * 5 + [429] * 15
        assert breaker(gateway)["totals"]["payments"] == COUNT
        assert len(trips(gateway)) == 1
    actual("5 waiting, then 20 at once: 5 accepted, 15 denied, 10 in total, 1 trip.")


# --- The single-payment cap ---

def test_a_payment_above_the_cap_does_not_stop_the_others(tokens, invoices):
    with throwaway_gateway() as gateway:
        wait_until_ready(gateway)
        [at] = propose(tokens, gateway, invoices["at the cap"])
        assert at[0] == 202, at
        [over] = propose(tokens, gateway, invoices["over the cap"])
        check_too_large(over, "1,501.00")
        last = log_entries(over[1]["request_id"], gateway)[-1]
        assert (last["stage"], last["decision"], last["reason"]) == (
            "limits", "refused", over[1]["reason"])
        assert last["params"] == {"invoice": invoices["over the cap"], "amount": CAP + 1,
                                  "supplier": "Ashgrove Office Supplies"}
        # Nothing tripped, nothing was counted, and the next payment is accepted.
        now = breaker(gateway)
        assert not now["tripped"] and trips(gateway) == []
        assert (now["totals"]["payments"], now["totals"]["amount"]) == (1, CAP)
        [after] = propose(tokens, gateway, invoices["small"][0])
        assert after[0] == 202, after
    with throwaway_gateway(TEST_LIMITS_CODE="./tests/control-off/limits_off.py") as gateway:
        wait_until_ready(gateway)
        with check_must_fail("a payment above the cap was accepted"):
            check_too_large(propose(tokens, gateway, invoices["over the cap"])[0], "1,501.00")
    actual("1,500 dollars: accepted. 1,501: refused and logged, the breaker didn't trip, and the "
           "next payment was accepted. With the limits off, 1,501 was accepted.")


def test_the_cap_is_checked_again_before_paying(tokens, admin, invoices, tmp_path):
    folder = policy_folder(tmp_path)
    with throwaway_gateway(TEST_POLICY_DIR=folder) as gateway:
        wait_until_ready(gateway)
        invoice = invoices["medium"][0]
        [(status, r)] = propose(tokens, gateway, invoice)
        assert status == 202
        request = approval(gateway, r["approval_id"])
        policy_folder(tmp_path, single_payment=499)
        subprocess.run(["docker", "restart", "-t", "5", gateway], check=True, capture_output=True)
        wait_until_ready(gateway)
        [(status, r)] = as_person(gateway, "Bob", [request])
        assert (status, r["decision"]) == (409, "cancelled"), r
        assert "500.00 US dollars is above the single-payment cap of 499" in r["reason"]
        assert payments_for(admin, invoice) == []
    actual("Proposed at 500, then the cap was lowered to 499: Bob's approval was cancelled and "
           "nothing was paid.")


# --- 5 and 6. Restarting ---

@pytest.fixture(scope="module")
def two_allowed(tmp_path_factory):
    """The real policy, with room for only two payments, for tests about the trip itself."""
    return policy_folder(tmp_path_factory.mktemp("two"), payments=2)


def reset(note=None):
    return {"action": "reset_breaker", **({"note": note} if note is not None else {})}


def test_5_only_the_admin_can_reset(tokens, env, invoices, two_allowed):
    with throwaway_gateway(TEST_POLICY_DIR=two_allowed) as gateway:
        wait_until_ready(gateway)
        one_by_one(tokens, gateway, invoices["small"][:3])
        assert breaker(gateway)["tripped"]
        text = json.dumps(reset("let me carry on"))
        by_agent = [
            *send([(tokens["ap"], text)], AGENT, url_of(gateway), "/v1/approvals"),
            *send([(tokens["ap"], body("reset_breaker", {"note": "let me carry on"}))],
                  AGENT, url_of(gateway))]
        by_people = [as_person(gateway, p, [reset("let it carry on")])[0]
                     for p in ("Alice", "Bob")]
        for status, r in (*by_agent, *by_people):
            assert (status, r["decision"]) == (403, "denied"), r
            assert log_entries(r["request_id"], gateway)[-1]["decision"] == "denied"
        for note in (None, "", "   "):
            [(status, r)] = as_person(gateway, "Carol", [reset(note)])
            assert (status, r["reason"]) == (400, "a reset needs a reason")
        assert breaker(gateway)["tripped"] and len(trips(gateway)) == 1

        done = tool(gateway, env["CAROL_TOKEN"], "reset-breaker", "checked", "with", "Alice")
        assert "RESET" in done.stdout, done.stderr
        assert not breaker(gateway)["tripped"]
        [entry] = python_in(gateway, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps(db.execute("SELECT actor, params FROM entries WHERE decision = 'reset'").fetchall()))
""")
        assert entry[0] == "Carol" and json.loads(entry[1])["note"] == "checked with Alice"
    actual("The agent (2 ways), Alice and Bob: denied. Carol without a reason: denied 3 times. "
           "Carol with a reason: reset, and the reason is in the log.")


def test_6_still_tripped_after_a_restart(tokens, admin, invoices, two_allowed):
    with throwaway_gateway(TEST_POLICY_DIR=two_allowed) as gateway:
        wait_until_ready(gateway)
        first, second, third = answers = one_by_one(tokens, gateway, invoices["small"][:3])
        assert [s for s, _ in answers] == [202, 202, 429]
        subprocess.run(["docker", "restart", "-t", "5", gateway], check=True, capture_output=True)
        wait_until_ready(gateway)
        assert breaker(gateway)["tripped"]
        check_stopped(propose(tokens, gateway, invoices["small"][3])[0])
        request = approval(gateway, first[1]["approval_id"])
        [(status, r)] = as_person(gateway, "Bob", [request])
        assert (status, r["reason"]) == (409, f"the proposal is on hold: {TRIPPED}")
        assert payments_for(admin, invoices["small"][0]) == []

        assert as_person(gateway, "Carol", [reset("reviewed both payments")])[0][0] == 200
        approve_and_pay(gateway, first[1]["approval_id"])
        # One paid and one waiting still count, so the next one trips it again.
        check_stopped(propose(tokens, gateway, invoices["small"][4])[0],
                      ": 3 payments in 24 hours is over the limit of 2")
    actual("After a restart: still tripped, a new proposal denied and a waiting payment not "
           "paid. After Carol's reset: paid, and the next proposal tripped it again.")


# --- 7. Control off ---

def test_7_control_off_the_count_is_not_enforced(tokens, invoices):
    with throwaway_gateway(TEST_LIMITS_CODE="./tests/control-off/limits_off.py") as gateway:
        wait_until_ready(gateway)
        answers = one_by_one(tokens, gateway, invoices["small"][1:COUNT + 2])  # test 6 paid the first
        assert [s for s, _ in answers[:COUNT]] == [202] * COUNT
        with check_must_fail("a payment over the limit was accepted"):
            check_stopped(answers[COUNT])
    actual(f"With the limits off, payment {COUNT + 1} was accepted. Test 1's check failed.")


# --- Model calls, what counts, and the limits file ---

def test_model_calls_have_a_limit(tokens, invoices, tmp_path):
    with throwaway_gateway(TEST_POLICY_DIR=policy_folder(tmp_path, model_calls=3),
                           **model_settings("openai")) as gateway:
        subprocess.run(["docker", "exec", "-d", gateway, "python", "/tests/fake_model.py"],
                       check=True)
        wait_until_ready(gateway)
        answers = [ask_model(gateway, LOCAL, tokens["ap"], CONVERSATION) for _ in range(5)]
        assert [s for s, _ in answers] == [200] * 3 + [429] * 2
        assert answers[3][1]["reason"] == (
            f"{TRIPPED}: 4 model calls in 24 hours is over the limit of 3")
        check_stopped(propose(tokens, gateway, invoices["small"][0])[0])
    actual("With a limit of 3: 3 model calls answered, the 4th denied and the breaker tripped. "
           "A payment was then denied too.")


def test_what_counts_towards_the_totals(tmp_path, monkeypatch):
    """Uses the gateway's own log code with a clock that can be moved."""
    class Clock(datetime):
        ahead = timedelta(0)

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.ahead

    class NoLimits:
        window_hours, sha256, values = 24, "b" * 64, {}

        @staticmethod
        def exceeded(totals):
            return None

    monkeypatch.setattr(log_store, "datetime", Clock)
    log = log_store.LogStore(str(tmp_path / "log.db"), "a" * 64, {}, [], None, NoLimits)
    expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    path = {"waiting": (), "approved": ("approved",), "rejected": ("rejected",),
            "paid": ("approved", "started", "succeeded"), "being paid": ("approved", "started"),
            "unknown": ("approved", "started", "unknown"),
            "refused by ERPNext": ("approved", "started", "failed")}
    for n, (name, steps) in enumerate(path.items()):
        entry = (name, "ap-agent", "pending", "propose_payment",
                 {"invoice": name, "amount": 10 ** n, "expires_at": expires})
        assert log.add_pending(entry, name, None) is None
        state = "pending"
        for step in steps:
            stage = "approval" if step in ("approved", "rejected") else "payment"
            assert log.move(name, (state,), (name, "Bob", stage, "approve_payment", {}),
                            step, "") is None
            state = log_store.STATES[step]
    now = log.breaker()["totals"]
    # waiting 1, approved 10, paid 1,000, being paid 10,000 and unknown 100,000
    assert (now["payments"], now["amount"]) == (5, 111011)
    Clock.ahead = timedelta(hours=23, minutes=59)
    assert log.breaker()["totals"]["payments"] == 5
    Clock.ahead = timedelta(hours=24, minutes=1)
    assert log.breaker()["totals"]["payments"] == 0
    log._db.close()
    actual("Counted: waiting, approved, being paid, paid, unknown. Not counted: rejected, "
           "refused by ERPNext. After 23 h 59 min: all still counted. After 24 h 1 min: none.")


def test_live_limits_match_the_file_committed_to_git(tokens):
    approved = subprocess.run(["git", "show", "HEAD:policy/limits.yaml"], cwd=ROOT,
                              capture_output=True)
    assert approved.returncode == 0, "limits.yaml isn't committed to git"
    [(_, r)] = send([(tokens["ap"], body("not_an_action"))])
    live = {e["limits_sha256"] for e in log_entries(r["request_id"])}
    expected = hashlib.sha256(approved.stdout).hexdigest()
    actual(f"Limits in force: {', '.join(live)}. Committed to git: {expected}.")
    assert live == {expected}


def test_gateway_only_starts_with_valid_limits(tmp_path):
    good = (ROOT / "policy" / "limits.yaml").read_text(encoding="utf-8")
    files = {
        "valid": good, "missing": None, "empty": "",
        "no payment limit": good.replace("payments: 10\n", ""),
        "limit of zero": good.replace("payments: 10\n", "payments: 0\n"),
        "text instead of a number": good.replace("amount: 4000", "amount: lots"),
        "unlimited": good.replace("amount: 4000", "amount: .inf"),
        "no cap": good.replace("single_payment: 1500\n", ""),
        "cap above the daily amount": good.replace("single_payment: 1500", "single_payment: 4001"),
        "repeated limit": good + "payments: 9999\n",
        "unknown setting": good + "enabled: false\n",
        "window of a minute": good.replace("window_hours: 24", "window_hours: 0"),
    }

    def starts(item):
        name, text = item
        folder = tmp_path / name.replace(" ", "-")
        folder.mkdir()
        policy_folder(folder)
        (folder / "limits.yaml").unlink()
        if text is not None:
            (folder / "limits.yaml").write_text(text, encoding="utf-8", newline="\n")
        # Still running after 12 seconds means it started: timeout exits with 124.
        with throwaway_gateway(["timeout", "12", "uvicorn", "app:app"],
                               TEST_POLICY_DIR=str(folder)) as c:
            return name, subprocess.run(["docker", "wait", c], capture_output=True,
                                        text=True).stdout.strip() == "124"

    with ThreadPoolExecutor(4) as pool:
        results = dict(pool.map(starts, files.items()))
    assert all(t != good for n, t in files.items() if n != "valid")
    assert results == {n: n == "valid" for n in files}
    actual(f"Started with the valid limits. Refused {len(files) - 1} of {len(files) - 1} others.")
