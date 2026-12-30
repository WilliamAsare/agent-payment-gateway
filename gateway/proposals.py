"""What a payment proposal contains.

The agent names an invoice. Everything else comes from ERPNext, and the hash ties
it together, so an approval can only ever be for exactly this payment.
"""

import hashlib
import json

from erp import ErpRefused

COMPANY = "Northwind Demo Ltd"
# The fields an approval covers.
COVERED = ("invoice", "supplier", "amount", "currency", "bank_account", "account_hmac")


def last_four(number):
    number = number or ""
    return "****" + (number[-4:] if len(number) > 4 else "")


def read_payment(erp, invoice_name, keyed_hash):
    """Read the payment for an invoice's full balance from ERPNext. Changes nothing.

    Returns (payment, the ledger account the invoice is owed from).
    """
    invoice = erp.get("Purchase Invoice", invoice_name)
    amount = invoice["outstanding_amount"]
    if invoice["company"] != COMPANY or invoice["currency"] != "USD":
        raise ErpRefused("invoice is for another company or currency")
    if invoice["docstatus"] != 1 or amount <= 0:
        raise ErpRefused("invoice is not open for payment")
    accounts = erp.list_all(
        "Bank Account", ["name", "bank_account_no"],
        [["party_type", "=", "Supplier"], ["party", "=", invoice["supplier"]],
         ["disabled", "=", 0]])
    # With several accounts it would be a guess which one is meant.
    if len(accounts) != 1 or not accounts[0]["bank_account_no"]:
        raise ErpRefused("the supplier must have exactly one active bank account")
    number = accounts[0]["bank_account_no"]
    payment = {
        "invoice": invoice["name"], "supplier": invoice["supplier"], "amount": amount,
        "currency": invoice["currency"], "bank_account": accounts[0]["name"],
        "account_hmac": keyed_hash(number.encode()),
    }
    text = json.dumps([payment[f] for f in COVERED], ensure_ascii=False)
    return {**payment, "account_last_four": last_four(number),
            "payment_sha256": hashlib.sha256(text.encode()).hexdigest()}, invoice["credit_to"]
