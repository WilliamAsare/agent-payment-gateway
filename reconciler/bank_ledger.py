"""Read the bank account from ERPNext, completely or not at all."""

import http.client
import json
from decimal import Decimal
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

ACCOUNT = "Operating Account - NDL"


class Incomplete(Exception):
    """ERPNext couldn't be read in full, so there can't be a report."""


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


class BankLedger:
    PAGE = 100

    def __init__(self, url, key, secret):
        self._url = url
        self._headers = {"Authorization": f"token {key}:{secret}", "Accept": "application/json"}

    def _get(self, path, **params):
        request = Request(f"{self._url}{quote(path)}?{urlencode(params)}", headers=self._headers)
        try:
            with urlopen(request, timeout=30) as r:
                return json.load(r, parse_float=Decimal)
        except (OSError, ValueError, http.client.HTTPException) as e:
            # Error details can contain record contents, so only the type is kept.
            code = f", HTTP {e.code}" if hasattr(e, "code") else ""
            raise Incomplete(f"no usable answer from ERPNext ({type(e).__name__}{code})") from e

    def _list(self, doctype, fields, filters):
        """Every matching record: page to the end, then compare with ERPNext's own count."""
        rows = []
        while True:
            batch = self._get(f"/api/resource/{doctype}", fields=json.dumps(fields),
                              filters=json.dumps(filters), order_by="creation asc, name asc",
                              limit_start=len(rows), limit_page_length=self.PAGE)["data"]
            rows += batch
            if len(batch) < self.PAGE:
                break
        count = self._get("/api/method/frappe.client.get_count", doctype=doctype,
                          filters=json.dumps(filters))["message"]
        if not len(rows) == len({r["name"] for r in rows}) == count:
            raise Incomplete(f"read {len(rows)} of {count} {doctype} records")
        return rows

    def _totals(self, before):
        """ERPNext's own count and sums, worked out in its database."""
        [row] = self._get("/api/resource/GL Entry", filters=json.dumps(self._filters(before)),
                          fields=json.dumps([{"COUNT": "name", "as": "entries"},
                                             {"SUM": "debit", "as": "debit"},
                                             {"SUM": "credit", "as": "credit"}]))["data"]
        return row["entries"], money(row["debit"]), money(row["credit"])

    @staticmethod
    def _filters(before):
        return [["account", "=", ACCOUNT], ["creation", "<", before]]

    def read(self, start, end):
        """Everything entered before `end`. Times are UTC, in ERPNext's own format.

        Older entries are read too: a payment can be cancelled, or its approval used
        again, long after it was made.
        """
        zone = self._get("/api/method/frappe.client.get_time_zone")["message"]["time_zone"]
        if zone != "UTC":
            raise Incomplete(f"ERPNext stores times in {zone}, not in UTC")
        # Cancelled entries are included. ERPNext cancels by adding the opposite entry, so
        # leaving either out would hide a movement.
        entries = self._list("GL Entry", [
            "name", "creation", "posting_date", "debit", "credit", "voucher_type", "voucher_no",
            "against", "is_cancelled", "owner"], self._filters(end))
        payments = self._list("Payment Entry", [
            "name", "creation", "docstatus", "owner", "reference_no", "payment_type", "party",
            "paid_amount", "party_bank_account",
            {"references": ["reference_doctype", "reference_name", "allocated_amount"]},
        ], [["docstatus", "!=", 0], ["creation", "<", end]])
        accounts = self._list("Bank Account", ["name", "bank_account_no"], [])

        mine = [e for e in entries if e["creation"] >= start]
        debits, credits = (sum((money(e[side]) for e in mine), money(0))
                           for side in ("debit", "credit"))
        old_count, old_debit, old_credit = self._totals(start)
        count, debit, credit = self._totals(end)
        opening, closing = old_debit - old_credit, debit - credit
        if (len(entries), len(mine)) != (count, count - old_count):
            raise Incomplete(f"read {len(entries)} of {count} ledger entries")
        if opening + debits - credits != closing:
            raise Incomplete(f"opening balance {opening} plus {debits} in and {credits} out "
                             f"isn't the closing balance {closing}")
        return {
            "entries": entries,
            "payments": {p["name"]: p for p in payments},
            "last_four": {a["name"]: (a["bank_account_no"] or "")[-4:] for a in accounts},
            "balances": {
                "opening": str(opening), "money_in": str(debits), "money_out": str(credits),
                "closing": str(closing), "entries_in_period": len(mine),
                "entries_read": len(entries), "entries_counted_by_erpnext": count},
        }
