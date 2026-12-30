"""The approvers' command-line tool.

list                    payments waiting for a decision
show <ID>               one payment, read from ERPNext now, and the invoice's text
approve <ID> <code>     approve and pay it. `show` gives the code
reject <ID> [reason]    refuse it, or withdraw an approval that hasn't been paid
pay <ID>                try again if ERPNext couldn't be reached after an approval
"""

import html
import json
import os
import re
import sys
import urllib.error
import urllib.request


def ask(request):
    q = urllib.request.Request(
        os.environ["GATEWAY_URL"] + "/v1/approvals", data=json.dumps(request).encode(),
        headers={"Authorization": f"Bearer {os.environ['PERSON_TOKEN']}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(q, timeout=120) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)
    except (OSError, ValueError) as e:
        sys.exit(f"No clear answer from the gateway ({type(e).__name__}). "
                 "Run `show` to see where the payment stands.")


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
    if result["changed"]:
        print(f"\nCHANGED since it was proposed: {', '.join(result['changed'])}. "
              "It can't be paid.")
    if code := result.get("code"):
        print(f"\nTo approve exactly this payment, use the code {code}")


def main(args):
    command, rest = (args[0], args[1:]) if args else ("", [])
    limits = {"list": (0, 0), "show": (1, 1), "approve": (2, 2), "reject": (1, 99), "pay": (1, 1)}
    if command not in limits or not limits[command][0] <= len(rest) <= limits[command][1]:
        sys.exit(__doc__)
    request = {"action": command}
    if rest:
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
                  f"{p['currency']}  {visible(p['supplier'])}  for {p['requester']}")
        print(f"{len(answer['result'])} waiting")
    elif command == "show":
        show(answer["result"])
    else:
        print(f"{answer['decision'].upper()}: {answer['reason']}"
              + (f" as {answer['payment']}" if "payment" in answer else ""))


main(sys.argv[1:])
