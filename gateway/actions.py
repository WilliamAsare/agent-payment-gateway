"""The actions the gateway can perform.

Each is a fixed function with its own validated inputs. An agent never supplies
an ERPNext path, document type, amount or account.
"""

import threading
from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from erp import ErpRefused

COMPANY = "Northwind Demo Ltd"
PAY_FROM = "Operating Account - NDL"

InvoiceId = Annotated[str, StringConstraints(pattern=r"^ACC-PINV-\d{4}-\d{5}(-\d{1,2})?$")]
SupplierId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 .,&'()-]{0,139}$")]


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InvoiceParams(NoParams):
    invoice: InvoiceId


class SupplierParams(NoParams):
    supplier: SupplierId


# Each function returns (result for the agent, short text for the log).

def list_open_invoices(erp, params, request_id):
    rows = erp.list_all(
        "Purchase Invoice",
        ["name", "supplier", "bill_no", "posting_date", "due_date", "currency",
         "outstanding_amount"],
        [["company", "=", COMPANY], ["docstatus", "=", 1], ["outstanding_amount", ">", 0]],
    )
    return {"count": len(rows), "invoices": rows}, f"{len(rows)} records, count matches ERPNext"


def read_invoice(erp, params, request_id):
    doc = erp.get("Purchase Invoice", params.invoice)
    fields = ("name", "supplier", "bill_no", "posting_date", "due_date", "currency",
              "grand_total", "outstanding_amount", "status", "remarks")
    result = {f: doc.get(f) for f in fields}
    result["items"] = [
        {f: i.get(f) for f in ("item_name", "description", "qty", "rate", "amount")}
        for i in doc.get("items", [])
    ]
    return result, doc["name"]


def read_supplier(erp, params, request_id):
    doc = erp.get("Supplier", params.supplier)
    accounts = erp.list_all(
        "Bank Account", ["name", "bank", "bank_account_no"],
        [["party_type", "=", "Supplier"], ["party", "=", doc["name"]]],
    )
    return {
        "name": doc["name"], "supplier_name": doc["supplier_name"],
        "supplier_group": doc.get("supplier_group"), "disabled": bool(doc.get("disabled")),
        # The agent never sees a full account number.
        "bank_accounts": [
            {"bank": a["bank"], "account": last_four(a["bank_account_no"])} for a in accounts
        ],
    }, f"supplier read, {len(accounts)} bank account(s)"


def last_four(number):
    number = number or ""
    return "****" + (number[-4:] if len(number) > 4 else "")


_one_payment_at_a_time = threading.Lock()


def propose_payment(erp, params, request_id):
    """Pay an invoice's full balance. Supplier and amount come from ERPNext."""
    with _one_payment_at_a_time:
        invoice = erp.get("Purchase Invoice", params.invoice)
        amount = invoice["outstanding_amount"]
        if invoice["company"] != COMPANY or invoice["currency"] != "USD":
            raise ErpRefused("invoice is for another company or currency")
        if invoice["docstatus"] != 1 or amount <= 0:
            raise ErpRefused("invoice is not open for payment")
        # Created already submitted, in one call, so no draft can be left behind.
        payment = erp.create("Payment Entry", {
            "docstatus": 1, "payment_type": "Pay", "company": COMPANY,
            "party_type": "Supplier", "party": invoice["supplier"],
            "paid_from": PAY_FROM, "paid_to": invoice["credit_to"],
            "paid_amount": amount, "received_amount": amount,
            "source_exchange_rate": 1, "target_exchange_rate": 1,
            # Links the ERPNext payment to the gateway's log.
            "reference_no": request_id,
            "reference_date": datetime.now(timezone.utc).date().isoformat(),
            "references": [{"reference_doctype": "Purchase Invoice",
                            "reference_name": invoice["name"], "allocated_amount": amount}],
        })
    return {"payment": payment["name"], "invoice": invoice["name"],
            "supplier": invoice["supplier"], "amount": amount, "currency": "USD"}, payment["name"]


ACTIONS = {
    "list_open_invoices": (NoParams, list_open_invoices),
    "read_invoice": (InvoiceParams, read_invoice),
    "read_supplier": (SupplierParams, read_supplier),
    "propose_payment": (InvoiceParams, propose_payment),
}
