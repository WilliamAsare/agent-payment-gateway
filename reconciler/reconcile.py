"""C-10: compare every movement on the bank account in ERPNext with the gateway's log.

Starts from the ledger, not from the list of payments, because money can also leave
through a journal entry. Shares no code with the gateway, has its own ERPNext user that
can't post anything, and can only read the log.

Prints the report as JSON, and a readable version on stderr. If anything can't be read
in full there is no report at all.

Usage: reconcile.py [--from TIME] [--to TIME]
Times are UTC, such as 2026-12-30T17:00:00. An entry belongs to the period in which it
was created. Default: everything up to two minutes ago.

Exit code: 0 = report made, with or without exceptions; 1 = the log isn't intact;
2 = something couldn't be read.
"""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import gateway_log
from bank_ledger import ACCOUNT, BankLedger, Incomplete, money

GATEWAY_USER = "gateway-svc@example.com"
# ERPNext stamps an entry a moment before it saves it, so the newest entries wait for the
# next report. A very slow one could still be stamped before the cut-off and saved after
# the report. A report from the beginning, which is the default, would include it.
SETTLE = timedelta(minutes=2)
# Paid in phase 1 on the author's system, before approvals existed. Other systems use the
# same payment numbers for other payments, so the reference has to match as well.
KNOWN_EXCEPTIONS = {
    ("ACC-PAY-2026-00029", "c3044c44-ddd4-4789-8381-f9e19ea6afcf"),
    ("ACC-PAY-2026-00093", "174dc8d4-f5be-4afc-bf89-b83f79bdb267"),
}
MATCHED, KNOWN = "Matched", "Known exception"
NOT_IN_LOG, NOT_IN_ERPNEXT, DIFFERENT, USED_TWICE, CANCELLED, UNKNOWN = EXCEPTIONS = (
    "Not in the log", "Not in ERPNext", "Different", "Used twice", "Cancelled",
    "Unknown outcome")


def utc(text):
    """Both sides as real times. ERPNext leaves out the zone, which was checked to be UTC."""
    time = datetime.fromisoformat(text)
    return time if time.tzinfo else time.replace(tzinfo=timezone.utc)


def erp_time(time):
    return time.strftime("%Y-%m-%d %H:%M:%S.%f")


def split(entries):
    """(what the document first did, the opposite entries that cancelled it)."""
    # ERPNext marks the first ones as cancelled too. If the opposite ones came after the
    # period, the payment still stood at the end of it, so the next report has them.
    if entries[0]["is_cancelled"] and len(entries) > 1 and left(entries) == 0:
        return entries[:len(entries) // 2], entries[len(entries) // 2:]
    return entries, []


def left(entries):
    """How much left the account. Negative if money came in."""
    return sum((money(e["credit"]) - money(e["debit"]) for e in entries), money(0))


def differences(payment, entries, logged, last_four):
    """What doesn't agree between a payment in ERPNext and its approval in the log."""
    found = []

    def compare(what, in_log, in_erpnext):
        if in_log != in_erpnext:
            found.append(f"{what}: {in_log} in the log, {in_erpnext} in ERPNext")

    compare("approval ID", logged.reference, payment["reference_no"])
    compare("entered by", GATEWAY_USER, payment["owner"])
    if logged.payment:
        compare("payment number", logged.payment, payment["name"])
    elif not logged.unknown:
        found.append(f"status: paid in ERPNext, but the last entry in the log is {logged.state}")
    if logged.approved_params is None:
        found.append("approval: the log has none for this payment")
    else:
        approved = logged.approved_params
        compare("supplier", approved["supplier"], payment["party"])
        compare("amount", money(approved["amount"]), money(payment["paid_amount"]))
        compare("invoice", [["Purchase Invoice", approved["invoice"], money(approved["amount"])]],
                [[r["reference_doctype"], r["reference_name"], money(r["allocated_amount"])]
                 for r in payment["references"]])
        compare("bank account", approved["bank_account"], payment["party_bank_account"])
        compare("bank account's last four digits", logged.proposed["account_last_four"],
                f"****{last_four.get(approved['bank_account'])}")
        if utc(logged.approved_at) >= utc(entries[0]["creation"]):
            found.append(f"order: approved at {logged.approved_at}, after the payment was made")
    if left(entries) != money(payment["paid_amount"]):
        found.append(f"ledger: {left(entries)} left the account, but the payment is for "
                     f"{money(payment['paid_amount'])}")
    return found


def examine(kind, number, entries, payment, logged, others, last_four):
    """One payment or journal entry: returns the result and the reasons for it."""
    entries, cancelled = split(entries)
    first, notes = entries[0], []
    created, posted = first["creation"][:10], first["posting_date"]
    if created != posted:
        notes.append(f"date: entered on {created}, but dated {posted}")
    if cancelled:
        notes.append(f"cancelled in ERPNext at {cancelled[0]['creation']} by "
                     f"{cancelled[0]['owner']}")
    if logged is None:
        return NOT_IN_LOG, [f"{kind} entered by {first['owner']}", *notes]
    if payment is None:
        return DIFFERENT, ["the ledger has it, but its payment entry is gone", *notes]
    if not cancelled and (number, payment["reference_no"]) in KNOWN_EXCEPTIONS:
        return KNOWN, ["paid in phase 1, before approvals existed"]
    different = differences(payment, entries, logged, last_four)
    if created != posted:
        different.append(notes.pop(0))
    if logged.unknown:
        notes.append("the gateway never got a clear answer. The payment was made")
    notes = different + notes
    if others:
        return USED_TWICE, [f"approval also used by {', '.join(others)}", *notes]
    if different:
        return DIFFERENT, notes
    if cancelled:
        return CANCELLED, notes
    return (UNKNOWN if logged.unknown else MATCHED), notes


def reconcile(ledger, logged, start, end):
    """Every payment, journal entry or other document that moved money in the period, and
    every logged payment that should have."""
    vouchers = defaultdict(list)
    for e in ledger["entries"]:  # oldest first
        vouchers[e["voucher_type"], e["voucher_no"]].append(e)
    payments = ledger["payments"]
    by_number = {p.payment: p for p in logged.values() if p.payment}
    records, used = {}, defaultdict(list)
    for kind, number in vouchers:
        payment = payments.get(number) if kind == "Payment Entry" else None
        record = None
        if kind == "Payment Entry":
            # By number as well, in case the approval ID was changed.
            record = logged.get((payment or {}).get("reference_no")) or by_number.get(number)
        records[kind, number] = payment, record
        if record:
            used[record.reference].append(number)

    items = []

    def add(result, notes, number, logged, amount, when, **more):
        approved = logged and (logged.approved_params or logged.proposed) or {}
        items.append({
            "result": result, "document": number, "approval_id": logged and logged.reference,
            "amount": str(amount), "supplier": more.get("supplier") or approved.get("supplier"),
            "invoice": approved.get("invoice"), "approved_by": logged and logged.approved_by,
            "time": when, "details": notes})

    for (kind, number), entries in vouchers.items():
        if not any(utc(e["creation"]) >= start for e in entries):
            continue
        payment, record = records[kind, number]
        others = [n for n in used[record.reference] if n != number] if record else []
        result, notes = examine(kind, number, entries, payment, record, others,
                                ledger["last_four"])
        add(result, notes, number, record, left(split(entries)[0]), entries[0]["creation"],
            supplier=(payment or {}).get("party") or entries[0]["against"])

    for record in logged.values():
        if not (record.payment or record.unknown) or used[record.reference]:
            continue
        if not start <= utc(record.changed_at) < end:
            continue
        amount = money((record.approved_params or record.proposed).get("amount"))
        if record.unknown:
            result, note = UNKNOWN, ("the gateway never got a clear answer. ERPNext has no such "
                                     "payment")
        elif record.payment in payments:
            result, note = DIFFERENT, f"{record.payment} never touched {ACCOUNT}"
        else:
            result, note = NOT_IN_ERPNEXT, "the log says it was paid"
        add(result, [note], record.payment, record, amount, record.changed_at)
    return sorted(items, key=lambda i: utc(i["time"]))


def visible(text):
    """Text from ERPNext can't control the terminal."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in str(text))


def show(report):
    b, period = report["balances"], report["period"]
    lines = [
        "", f"Reconciliation of {report['account']}",
        f"Entries created from {period['from'] or 'the beginning'} up to {period['to']} (UTC)", "",
        f"Opening balance {b['opening']:>14}", f"Money in        {b['money_in']:>14}",
        f"Money out       {b['money_out']:>14}", f"Closing balance {b['closing']:>14}",
        f"Ledger entries: {b['entries_read']} read, {b['entries_counted_by_erpnext']} by ERPNext's "
        f"count, {b['entries_in_period']} in this period",
        f"Log: intact, {report['log']['entries']} entries, "
        f"{report['log']['entries_not_anchored']} not anchored yet", ""]
    lines += [f"{result:16} {n:5}" for result, n in report["counts"].items()]
    for item in report["items"]:
        if item["result"] != MATCHED:
            lines += ["", f"{item['result'].upper()}: {item['document'] or 'no payment'}, "
                          f"{item['amount']} to {item['supplier']}, {item['time']}",
                      *(f"  approval {item['approval_id']}" for _ in [0] if item["approval_id"]),
                      *(f"  {d}" for d in item["details"])]
    print("\n".join(visible(line) for line in lines), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Compare the bank account with the log.")
    parser.add_argument("--from", dest="start", type=utc)
    parser.add_argument("--to", dest="end", type=utc)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    start = args.start or datetime(2000, 1, 1, tzinfo=timezone.utc)
    end = args.end or now - SETTLE
    if not start < end <= now:
        parser.error("the period has to end after it starts, and not in the future")
    try:
        with tempfile.TemporaryDirectory() as folder:
            logged, log = gateway_log.read("/log/log.db", "/anchor/anchors.jsonl", folder)
        ledger = BankLedger(os.environ["ERP_URL"], os.environ["RECON_API_KEY"],
                            os.environ["RECON_API_SECRET"]).read(erp_time(start), erp_time(end))
        items = reconcile(ledger, logged, start, end)
    except gateway_log.NotIntact:
        print("\nNO REPORT: the log isn't intact, so comparing with it would prove nothing.",
              file=sys.stderr)
        return 1
    except (Incomplete, OSError, sqlite3.Error, ValueError, KeyError, TypeError,
            IndexError) as e:
        why = e if isinstance(e, Incomplete) else f"{type(e).__name__}: {e}"
        print(f"\nNO REPORT: {why}", file=sys.stderr)
        return 2
    report = {
        "control": "C-10", "account": ACCOUNT, "made_at": now.isoformat(timespec="seconds"),
        "period": {"from": args.start and start.isoformat(), "to": end.isoformat()},
        "log": log, "balances": ledger["balances"],
        "counts": {r: sum(i["result"] == r for i in items) for r in (MATCHED, KNOWN, *EXCEPTIONS)},
        "items": items,
    }
    show(report)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
