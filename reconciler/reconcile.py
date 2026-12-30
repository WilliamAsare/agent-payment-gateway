"""C-10: compare every movement on the bank account in ERPNext with the gateway's log.

Starts from the ledger, not from the list of payments, because money can also leave
through a journal entry. Shares no code with the gateway, has its own ERPNext user that
can't post anything, and can only read the log.

Prints the report as JSON, and a readable version on stderr. If anything can't be read
in full there is no report at all.

Usage: reconcile.py [--from TIME] [--to TIME]
Times are UTC, such as 2026-12-30T17:00:00. An entry belongs to the period in which it
was created. Each report starts where the last one ended and goes up to two minutes ago.
Only the first can have a --from. Without it, that one starts at the beginning.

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

import earlier_reports
import gateway_log
from bank_ledger import ACCOUNT, BankLedger, Incomplete, money

GATEWAY_USER = "gateway-svc@example.com"
# ERPNext stamps an entry a moment before it saves it, so the newest entries wait for the
# next report. A very slow one could still be stamped before the cut-off and saved after
# the report. The next report finds it, because each one lists the entries it covered.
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
LEDGER_CHANGED = "Ledger changed"
RESULTS = (MATCHED, KNOWN, *EXCEPTIONS, LEDGER_CHANGED, *earlier_reports.RESULTS)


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


def follow_on(ledger, earlier, start):
    """Fit the period to the reports before it. Returns (the names of the entries this
    report covers, those that are gone, [(result, what it is about, details)])."""
    entries, balances = ledger["entries"], ledger["balances"]
    covered = ({name for r in earlier for name in r["entries"]}
               - {name for r in earlier for name in r["entries_gone"]})  # reported already
    first = earlier[0]["period"]["from"] if earlier else None
    late = [e for e in entries if earlier and utc(e["creation"]) < start
            and e["name"] not in covered and (not first or utc(e["creation"]) >= utc(first))]
    mine = [*late, *(e for e in entries if utc(e["creation"]) >= start)]
    names = {e["name"] for e in mine}
    if not earlier:
        return names, [], []
    # Start from what the last report ended with, not from what ERPNext says about it now.
    opening = money(earlier[-1]["balances"]["closing"])
    money_in, money_out = (sum((money(e[side]) for e in mine), money(0))
                           for side in ("debit", "credit"))
    unexplained = money(balances["closing"]) - (opening + money_in - money_out)
    balances |= {"opening": str(opening), "money_in": str(money_in), "money_out": str(money_out),
                 "unexplained": str(unexplained), "entries_in_period": len(mine),
                 "entries_saved_late": len(late)}
    details = []
    if gone := sorted(covered - {e["name"] for e in entries}):
        details.append(f"{len(gone)} entries from earlier reports are gone: "
                       f"{', '.join(gone[:5])}{' and more' if gone[5:] else ''}")
    if unexplained:
        details.append(f"the last report's closing balance and the entries since don't explain "
                       f"{unexplained} of the balance now")
    return names, gone, [(LEDGER_CHANGED, ACCOUNT, details)] if details else []


def reconcile(ledger, logged, covers, start, end):
    """Every payment, journal entry or other document that moved money in the period, and
    every logged payment that should have. `covers` has the names of the period's entries."""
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
            "invoice": approved.get("invoice") or more.get("invoice"), "approved_by": logged and logged.approved_by,
            "time": when, "details": notes})

    for (kind, number), entries in vouchers.items():
        if not any(e["name"] in covers for e in entries):
            continue
        payment, record = records[kind, number]
        others = [n for n in used[record.reference] if n != number] if record else []
        result, notes = examine(kind, number, entries, payment, record, others,
                                ledger["last_four"])
        if any(e["name"] in covers and utc(e["creation"]) < start for e in entries):
            notes.append("saved in ERPNext after the last report was made")
        add(result, notes, number, record, left(split(entries)[0]), entries[0]["creation"],
            supplier=(payment or {}).get("party") or entries[0]["against"],
            invoice=", ".join(r["reference_name"] for r in (payment or {}).get("references", [])))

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
        f"Money out       {b['money_out']:>14}",
        *([f"Unexplained     {b['unexplained']:>14}"] if b.get("unexplained", "0.00") != "0.00"
          else []), f"Closing balance {b['closing']:>14}",
        f"Ledger entries: {b['entries_read']} read, {b['entries_counted_by_erpnext']} by ERPNext's "
        f"count, {b['entries_in_period']} in this period",
        f"Log: intact, {report['log']['entries']} entries, "
        f"{report['log']['entries_not_anchored']} not anchored yet",
        f"Report before this one: {(report['previous'] or {}).get('report', 'none')}", ""]
    if not report["previous"] and period["from"]:
        lines.insert(3, "This is the first report, so nothing has checked the entries before it")
    lines += [f"{result:16} {n:5}" for result, n in report["counts"].items()]
    for item in report["items"]:
        if item["result"] != MATCHED:
            number = f"{item['exception']}. " if item["exception"] else ""
            amount = f", {item['amount']} to {item['supplier']}" if item["amount"] else ""
            amount += f" for {item['invoice']}" if item["invoice"] else ""
            lines += ["", f"{number}{item['result'].upper()}: {item['document'] or 'no payment'}"
                          f"{amount}, {item['time']}",
                      *(f"  approval {item['approval_id']}" for _ in [0] if item["approval_id"]),
                      *(f"  {d}" for d in item["details"])]
    print("\n".join(visible(line) for line in lines), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Compare the bank account with the log.")
    parser.add_argument("--from", dest="start", type=utc)
    parser.add_argument("--to", dest="end", type=utc)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    end = args.end or now - SETTLE
    try:
        earlier = earlier_reports.load("/reports")
        if earlier and args.start:
            parser.error("only the first report can have --from. The next ones start where "
                         "the last one ended")
        start = (utc(earlier[-1]["period"]["to"]) if earlier else
                 args.start or datetime(2000, 1, 1, tzinfo=timezone.utc))
        if not start < end <= now:
            parser.error("the period has to end after it starts, and not in the future")
        with tempfile.TemporaryDirectory() as folder:
            logged, reviews, log = gateway_log.read("/log/log.db", "/anchor/anchors.jsonl", folder)
        ledger = BankLedger(os.environ["ERP_URL"], os.environ["RECON_API_KEY"],
                            os.environ["RECON_API_SECRET"]).read(erp_time(start), erp_time(end))
        covers, gone, others = follow_on(ledger, earlier, start)
        items = reconcile(ledger, logged, covers, start, end)
        others += earlier_reports.exceptions(earlier, reviews, now)
    except gateway_log.NotIntact:
        print("\nNO REPORT: the log isn't intact, so comparing with it would prove nothing.",
              file=sys.stderr)
        return 1
    except (Incomplete, OSError, sqlite3.Error, ValueError, KeyError, TypeError,
            IndexError) as e:
        why = e if isinstance(e, Incomplete) else f"{type(e).__name__}: {e}"
        print(f"\nNO REPORT: {why}", file=sys.stderr)
        return 2
    items += [{"result": result, "document": about, "approval_id": None, "amount": None,
               "supplier": None, "invoice": None, "approved_by": None,
               "time": now.isoformat(timespec="seconds"), "details": details}
              for result, about, details in others]
    # Each exception has a number, and needs an explanation before the report is signed off.
    items = [{"exception": None, **i} for i in items]
    for number, item in enumerate((i for i in items if i["result"] not in (MATCHED, KNOWN)), 1):
        item["exception"] = number
    report = {
        "control": "C-10", "account": ACCOUNT, "made_at": now.isoformat(timespec="seconds"),
        "period": {"from": start.isoformat() if earlier or args.start else None,
                   "to": end.isoformat()},
        "previous": {"report": earlier[-1]["name"], "sha256": earlier[-1]["sha256"]}
                    if earlier else None,
        "sign_off_due": earlier_reports.sign_off_due(now).isoformat(),
        "log": log, "balances": ledger["balances"],
        "counts": {r: sum(i["result"] == r for i in items) for r in RESULTS},
        "items": items,
        "entries": sorted(covers),
        "entries_gone": gone,
    }
    show(report)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
