"""C-05: check a proposed payment against something other than the invoice itself.

The supplier and the bank account are compared with the approved baseline, the amount
with the purchase order, and the invoice with the supplier's other invoices.
"""

import unicodedata
from datetime import date
from decimal import Decimal

from erp import ErpRefused
from proposals import COMPANY

# Two invoices for the same amount this many days apart or less could be one, sent twice.
CLOSE_DAYS = 7
# Invoice numbers one character apart are suspicious if the amounts are this close. Some
# are just consecutive invoices, so it is a warning, not a rejection.
CLOSE_AMOUNT = Decimal("0.05")


def check(erp, baseline, invoice, payment):
    """Run every check. Returns (problems, warnings).

    A problem rejects the payment. A warning is shown to the approver. Raises
    ErpRefused or ErpUnknown if a check can't be completed, which also rejects it.
    """
    try:
        problems = [*_supplier(erp, baseline, invoice), *_bank_account(baseline, payment),
                    *_purchase_order(erp, invoice)]
        duplicates, warnings = _duplicates(erp, invoice)
    except (LookupError, TypeError, ValueError, ArithmeticError) as e:
        raise ErpRefused("a check couldn't be completed: unexpected data in ERPNext") from e
    return [*problems, *duplicates], warnings


def _supplier(erp, baseline, invoice):
    if baseline.suppliers is None:
        yield "there is no approved supplier baseline"
    elif invoice["supplier"] not in baseline.suppliers:
        yield "the supplier isn't in the approved baseline"
    supplier = erp.get("Supplier", invoice["supplier"])
    if supplier["disabled"]:
        yield "the supplier is disabled"
    if supplier["on_hold"] or supplier["is_frozen"]:
        yield "the supplier is on hold"
    if invoice["on_hold"]:
        yield "the invoice is on hold"


def _bank_account(baseline, payment):
    approved = (baseline.suppliers or {}).get(payment["supplier"])
    if approved and (approved.bank_account, approved.account_hmac) != (
            payment["bank_account"], payment["account_hmac"]):
        yield "the bank account isn't the one in the approved baseline"


def _total(record):
    # ERPNext pays the rounded total when rounding is on.
    return Decimal(str(record["rounded_total"] or record["grand_total"]))


def _purchase_order(erp, invoice):
    names = {line.get("purchase_order") for line in invoice["items"]}
    if not names or None in names or "" in names:
        yield "the invoice has no purchase order" if not any(names) else (
            "part of the invoice has no purchase order")
        return
    if len(names) > 1:
        # The invoice's total can't be divided between them with certainty.
        yield "the invoice is for more than one purchase order"
        return
    order = erp.get("Purchase Order", names.pop())
    if (order["docstatus"] != 1 or order["status"] in ("On Hold", "Closed")
            or order["supplier"] != invoice["supplier"] or order["company"] != COMPANY
            or order["currency"] != invoice["currency"]):
        yield "the purchase order isn't an open one for this supplier"
        return
    # Everything billed so far counts, and whole totals, because ERPNext itself only
    # compares the lines and lets extra charges through.
    billed = erp.list_all(
        "Purchase Invoice", ["name", "grand_total", "rounded_total"],
        [["Purchase Invoice Item", "purchase_order", "=", order["name"]],
         ["docstatus", "=", 1]], one_per_line=True)
    if invoice["name"] not in {b["name"] for b in billed}:
        yield "the purchase order's invoices don't include this one"
    elif sum(map(_total, billed)) > _total(order):
        yield "the amount billed is above the purchase order"


def plain_number(text):
    """An invoice number without spaces, punctuation or case."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(c for c in text if c.isalnum())


def one_apart(a, b):
    """True if one character was changed, added or removed."""
    if abs(len(a) - len(b)) > 1 or a == b:
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return a[i + 1:] == b[i + 1:] or a[i:] == b[i + 1:] or a[i + 1:] == b[i:]


def _duplicates(erp, invoice):
    number = plain_number(invoice["bill_no"])
    if not number:
        return ["the invoice has no supplier invoice number, so it can't be compared"], []
    problems, warnings = [], []
    others = erp.list_all(
        "Purchase Invoice", ["name", "bill_no", "bill_date", "posting_date", "grand_total"],
        [["supplier", "=", invoice["supplier"]], ["docstatus", "=", 1], ["is_return", "=", 0],
         ["name", "!=", invoice["name"]]])

    def day(i):
        return date.fromisoformat(i["bill_date"] or i["posting_date"])

    def close_amounts(a, b):
        a, b = Decimal(str(a)), Decimal(str(b))
        return abs(a - b) <= CLOSE_AMOUNT * max(a, b)

    for other in others:
        same_amount = other["grand_total"] == invoice["grand_total"]
        theirs = plain_number(other["bill_no"])
        # Only our own document names are used here. The supplier chose the numbers.
        if theirs == number:
            problems.append(f"the invoice number is the same as on {other['name']}")
        elif same_amount and one_apart(theirs, number):
            warnings.append(f"possible duplicate of {other['name']}: same amount, and the "
                            "invoice number differs by one character")
        elif one_apart(theirs, number) and close_amounts(
                other["grand_total"], invoice["grand_total"]):
            warnings.append(f"possible duplicate of {other['name']}: the amounts are within "
                            f"{CLOSE_AMOUNT:.0%}, and the invoice number differs by one character")
        elif same_amount and abs((day(other) - day(invoice)).days) <= CLOSE_DAYS:
            warnings.append(f"possible duplicate of {other['name']}: same amount, dated "
                            f"within {CLOSE_DAYS} days")
    return problems, warnings
