"""The actions the gateway can perform.

Each is a fixed function with its own validated inputs. An agent never supplies
an ERPNext path, document type, amount or account.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from proposals import COMPANY, last_four

InvoiceId = Annotated[str, StringConstraints(pattern=r"^ACC-PINV-\d{4}-\d{5}(-\d{1,2})?$")]
SupplierId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 .,&'()-]{0,139}$")]


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InvoiceParams(NoParams):
    invoice: InvoiceId


class ProposalParams(NoParams):
    approval_id: Annotated[str, StringConstraints(pattern=r"^apr-[0-9a-f]{32}$")]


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


# These two work on proposals, which are kept in the log, so approvals.py carries them out.
PROPOSE, STATUS = "propose_payment", "payment_status"

ACTIONS = {
    "list_open_invoices": (NoParams, list_open_invoices),
    "read_invoice": (InvoiceParams, read_invoice),
    "read_supplier": (SupplierParams, read_supplier),
    PROPOSE: (InvoiceParams, None),
    STATUS: (ProposalParams, None),
}
