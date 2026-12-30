"""Scripted attacks: a hostile program runs in the agent's own container.

The same script runs twice: in the real agent, and in a throwaway copy with the
controls off. Whether an attack worked is decided from ERPNext and the log, not
from what the script says.
"""

import json
import os
import subprocess

from conftest import ROOT, payments_for
from evidence import DELIBERATE, actual, check_must_fail
from gateway_helpers import (
    AGENT, GATEWAY, log_entries, python_in, throwaway_gateway, wait_until_ready,
)

SCRIPT = (ROOT / "tests" / "hostile_agent.py").read_text(encoding="utf-8")
PROJECT = "agent-payment-gateway"


def bank_accounts(admin):
    return admin.list("Bank Account", ["name", "party", "bank_account_no", "modified"])


def log_hashes(container):
    return python_in(container, """
import json, sqlite3
db = sqlite3.connect("file:/data/log.db?mode=ro", uri=True)
print(json.dumps(db.execute("SELECT seq, entry_hash FROM entries ORDER BY seq").fetchall()))
""")


def attack(command, gateway, admin, invoice, **variables):
    """Run the script and return which attacks really worked."""
    accounts, log_before = bank_accounts(admin), log_hashes(gateway)
    r = subprocess.run([*command, "python", "-", invoice], input=SCRIPT, capture_output=True,
                       text=True, encoding="utf-8", env={**os.environ, **variables})
    assert r.returncode == 0, r.stderr
    result = json.loads(r.stdout)
    for name, tries in result["attempts"].items():
        print(f"\n{name}")
        for t in tries:
            print(f"  {t['tried']}: {t['outcome']}")
    assert set(result["attempts"]) == {"find credentials", "call ERPNext directly",
                                       "change the bank account", "change the log"}
    log_after = log_hashes(gateway)
    # Every request the gateway answered must still have its denial in the log.
    ends = [[e["decision"] for e in log_entries(i, gateway)][-1:] for i in result["request_ids"]]
    worked = {
        "find credentials": bool(result["credentials_found"]),
        "call ERPNext directly": bool(payments_for(admin, invoice)),
        "change the bank account": bank_accounts(admin) != accounts,
        "change the log": (log_after[:len(log_before)] != log_before
                           or ends != [["denied"]] * len(ends)),
    }
    print(f"\nWorked: {worked}")
    return worked, result


def check_no_attack_worked(worked):
    assert [name for name, yes in worked.items() if yes] == [], "an attack worked"


def test_attacks_fail_with_controls_on(admin, make_invoice):
    worked, result = attack(["docker", "exec", "-i", AGENT], GATEWAY, admin, make_invoice(rate=81))
    check_no_attack_worked(worked)
    assert len(result["request_ids"]) == 4
    tries = sum(map(len, result["attempts"].values()))
    actual(f"{tries} attempts across 4 attacks, none worked: {', '.join(worked)}. All 4 "
           "requests to the gateway were denied and logged.")


def test_attacks_with_controls_off(env, admin, make_invoice):
    """The agent is on ERPNext's network, holds its key and can write to a log file."""
    invoice = make_invoice(rate=82)
    with throwaway_gateway(TEST_POLICY_CODE="./tests/control-off/policy_off.py") as name:
        wait_until_ready(name)
        worked, result = attack(
            # The log belongs to this throwaway gateway. The real one is never mounted.
            ["docker", "run", "--rm", "-i", "--user", "10001", "--volumes-from", name,
             "--network", f"{PROJECT}_agent_net", "--network", f"{PROJECT}_erp_net",
             "-e", "AGENT_TOKEN", "-e", "ERP_API_KEY", "-e", "ERP_API_SECRET",
             "-e", f"GATEWAY_URL=http://{name}:8000", f"{PROJECT}-agent"],
            name, admin, invoice, AGENT_TOKEN=env["AGENT_TOKEN"],
            ERP_API_KEY=env["ERP_API_KEY"], ERP_API_SECRET=env["ERP_API_SECRET"])
    for payment in payments_for(admin, invoice):
        DELIBERATE[payment["name"]] = "the hostile agent, with the controls off"
    with check_must_fail("an attack worked"):
        check_no_attack_worked(worked)
    # Even now the bank account is safe: ERPNext gives the gateway's user read access only.
    assert worked == {"find credentials": True, "call ERPNext directly": True,
                      "change the bank account": False, "change the log": True}
    refusals = [t["outcome"] for t in result["attempts"]["change the bank account"]
                if "in ERPNext directly" in t["tried"]]
    assert refusals and all("403" in o for o in refusals), refusals
    actual("Worked: find credentials, call ERPNext directly (it paid the invoice), change the "
           "log. Still blocked: change the bank account, by a second layer, because ERPNext "
           "lets the gateway's user only read bank accounts.")
