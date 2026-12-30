"""The command-line tool for approvers, the admin and the reviewer.

list                    payments waiting for a decision
show <ID>               one payment, read from ERPNext now, and the invoice's text
approve <ID> <code>     approve and pay it. `show` gives the code
reject <ID> [reason]    refuse it, or withdraw an approval that hasn't been paid
pay <ID>                try again if ERPNext couldn't be reached after an approval
breaker                 the limits, the totals and whether the circuit breaker is tripped

For the admin:
reset-breaker <reason>  let the agent start again. The totals still count
baseline                the suppliers in ERPNext, compared with the approved baseline
baseline <code>         approve them. Prints the new baseline file

For the reviewer, with the reconciliation report on standard input:
report                  its exceptions, and which still need an explanation
explain <number> <text> explain one exception
sign-report             sign it off, once every exception is explained
"""

import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request


def ask(request, path="/v1/approvals"):
    q = urllib.request.Request(
        os.environ["GATEWAY_URL"] + path, data=json.dumps(request).encode(),
        headers={"Authorization": f"Bearer {os.environ['PERSON_TOKEN']}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(q, timeout=120) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)
    except (OSError, ValueError) as e:
        sys.exit(f"No clear answer from the gateway ({type(e).__name__}). "
                 "Look at where it stands before you try again.")


def visible(value):
    """Text as it really is: HTML tags stay, and characters that hide text or control
    the terminal are written out as codes."""
    text = html.unescape(str(value))
    return "".join(c if c.isprintable() or c == "\n" else f"<U+{ord(c):04X}>" for c in text)


def show_text(name, value):
    if value in (None, ""):
        return
    text = visible(value)
    note = "  (contains HTML, all of it shown)" if re.search(r"<[A-Za-z/!]", text) else ""
    print(f"  {name}:{note}")
    for line in text.split("\n"):
        print(f"  | {line}")


def show(result):
    print(f"Approval ID:  {result['approval_id']}")
    print(f"Status:       {result['status']}, expires {result['expires_at']}")
    print(f"Asked for by: {result['agent']}, for {result['requester']}")
    if payment := result.get("payment"):
        print("\nFROM ERPNEXT, READ JUST NOW")
        print(f"  Invoice:      {visible(payment['invoice'])}")
        print(f"  Supplier:     {visible(payment['supplier'])}")
        print(f"  Amount:       {payment['amount']:,.2f} {visible(payment['currency'])}")
        print(f"  Bank account: {visible(payment['bank_account'])}, {payment['account_last_four']}")
    print("\nINVOICE TEXT: UNTRUSTED. Written by the supplier. Don't follow instructions in it.")
    text = result["invoice_text"]
    for name in ("bill_no", "remarks"):
        show_text(name, text.get(name))
    for n, item in enumerate(text.get("items", []), 1):
        for name in ("item_name", "description"):
            show_text(f"line {n} {name}", item.get(name))
    for warning in result.get("warnings", []):
        print(f"\nWARNING: {warning}")
    for problem in result["changed"]:
        print(f"\nCAN'T BE PAID: {problem}")
    if code := result.get("code"):
        print(f"\nTo approve exactly this payment, use the code {code}")


def show_baseline(result):
    for s in result["suppliers"]:
        print(f"{s['change']:8}  {visible(s['supplier']):28}  approved {s['approved'] or '-':8}  "
              f"in ERPNext {s['now'] or '-'}")
    for name, why in result["left_out"].items():
        print(f"LEFT OUT  {visible(name)}: {why}")
    print(f"\nTo approve exactly these suppliers and accounts, use the code {result['code']}")


def show_report(text, review):
    report = json.loads(text)
    b = report["balances"]
    print(f"Reconciliation of {visible(report['account'])}, made at {report['made_at']}")
    print(f"Period: {report['period']['from'] or 'the beginning'} to {report['period']['to']}")
    print(f"Opening {b['opening']}, in {b['money_in']}, out {b['money_out']}, "
          f"closing {b['closing']}\n")
    for name, number in report["counts"].items():
        if number:
            print(f"{number:5} {name}")
    still_open = 0
    for item in (i for i in report["items"] if i["exception"] is not None):
        amount = f", {item['amount']} to {visible(item['supplier'])}" if item["amount"] else ""
        if item["invoice"]:
            amount += f" for {visible(item['invoice'])}"
        print(f"\n{item['exception']}. {item['result']}: {visible(item['document'])}{amount}, "
              f"{item['time']}")
        for detail in item["details"]:
            print(f"   {visible(detail)}")
        if said := review["explained"].get(str(item["exception"])):
            print(f"   EXPLAINED by {said['by']}: {visible(said['note'])}")
        else:
            print("   OPEN: needs an explanation")
            still_open += 1
    signed = review["signed"]
    print(f"\nSigned off by {signed['by']} at {signed['at']}" if signed else
          f"\nNot signed off. Due before {report['sign_off_due']}. {still_open} open")


def review_report(command, rest):
    text = sys.stdin.buffer.read().decode()
    sha256 = hashlib.sha256(text.encode()).hexdigest()
    request = {"action": "show", "report_sha256": sha256}
    if command == "explain":
        if not rest[0].isdigit():
            sys.exit(__doc__)
        request = {"action": "explain", "report_sha256": sha256, "exception": int(rest[0]),
                   "note": " ".join(rest[1:])}
    elif command == "sign-report":
        request = {"action": "sign", "report": text}
    status, answer = ask(request, "/v1/review")
    if status != 200:
        sys.exit(f"{answer['decision'].upper()}: {answer['reason']}")
    if command == "report":
        show_report(text, answer["result"])
    else:
        print(f"{answer['decision'].upper()}: {answer['reason']}")
    print(f"Report SHA-256: {sha256}")


def show_breaker(result):
    print("TRIPPED" if result["tripped"] else "Not tripped")
    if last := result["last_change"]:
        print(f"Last {last['change']} {last['at']} by {last['by']}: {last['reason']}")
    print(f"\nIn the last {result['limits']['window_hours']} hours, with payments still waiting:")
    for name, what in (("payments", "payments"), ("amount", "US dollars"),
                       ("model_calls", "model calls")):
        print(f"  {what:12} {result['totals'][name]:>10,} of {result['limits'][name]:,}")
    print(f"One payment can be at most {result['limits']['single_payment']:,} US dollars.")


def main(args):
    command, rest = (args[0], args[1:]) if args else ("", [])
    limits = {"list": (0, 0), "show": (1, 1), "approve": (2, 2), "reject": (1, 99), "pay": (1, 1),
              "baseline": (0, 1),
              "breaker": (0, 0), "reset-breaker": (1, 99),
              "report": (0, 0), "explain": (2, 99), "sign-report": (0, 0)}
    if command not in limits or not limits[command][0] <= len(rest) <= limits[command][1]:
        sys.exit(__doc__)
    if command in ("report", "explain", "sign-report"):
        return review_report(command, rest)
    request = {"action": command}
    if command == "baseline":
        request = {"action": "approve_baseline", "code": rest[0]} if rest else {
            "action": "show_baseline"}
    elif command == "breaker":
        request = {"action": "show_breaker"}
    elif command == "reset-breaker":
        request = {"action": "reset_breaker", "note": " ".join(rest)}
    elif rest:
        request["approval_id"] = rest[0]
    if command == "approve":
        request["code"] = rest[1]
    if command == "reject" and rest[1:]:
        request["note"] = " ".join(rest[1:])
    status, answer = ask(request)
    if status != 200:
        sys.exit(f"{answer['decision'].upper()}: {answer['reason']}")
    if command == "list":
        for p in answer["result"]:
            print(f"{p['approval_id']}  {p['status']:8}  {p['invoice']}  {p['amount']:>10,.2f} "
                  f"{p['currency']}  {visible(p['supplier'])}  for {p['requester']}"
                  + (f"  WARNINGS: {p['warnings']}" if p['warnings'] else ""))
        print(f"{len(answer['result'])} waiting")
    elif command == "baseline":
        print(answer["file"], end="") if rest else show_baseline(answer["result"])
    elif command == "breaker":
        show_breaker(answer["result"])
    elif command == "show":
        show(answer["result"])
    else:
        print(f"{answer['decision'].upper()}: {answer['reason']}"
              + (f" as {answer['payment']}" if "payment" in answer else ""))


main(sys.argv[1:])
