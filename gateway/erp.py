"""The gateway's only connection to ERPNext."""

import json
from urllib.parse import quote

import httpx


class ErpRefused(Exception):
    """ERPNext clearly said no, or the data ruled the action out. Nothing changed."""


class ErpUnknown(Exception):
    """No clear answer. If this was a payment, it may or may not exist."""


class Erp:
    PAGE = 100

    def __init__(self, url, key, secret):
        self._http = httpx.Client(
            base_url=url, timeout=30,
            headers={"Authorization": f"token {key}:{secret}", "Accept": "application/json"},
        )

    def _call(self, method, path, **kwargs):
        try:
            r = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise ErpUnknown(f"no answer from ERPNext ({type(e).__name__})") from e
        try:
            body = r.json()
        except ValueError as e:
            raise ErpUnknown(f"unreadable answer from ERPNext (HTTP {r.status_code})") from e
        if r.status_code == 200:
            return body
        # Error details can contain record contents, so only the type is kept.
        problem = f"ERPNext error {body.get('exc_type', 'unknown')} (HTTP {r.status_code})"
        raise (ErpRefused if r.status_code < 500 else ErpUnknown)(problem)

    def get(self, doctype, name):
        return self._call("GET", f"/api/resource/{quote(doctype)}/{quote(name, safe='')}")["data"]

    def create(self, doctype, values):
        return self._call("POST", f"/api/resource/{quote(doctype)}", json=values)["data"]

    def list_all(self, doctype, fields, filters, one_per_line=False):
        """Every matching record, checked against ERPNext's own count.

        A filter on a record's lines returns the record once for each matching line.
        `one_per_line` expects that, and returns each record once.
        """
        rows = []
        while True:
            batch = self._call("GET", f"/api/resource/{quote(doctype)}", params={
                "fields": json.dumps(fields), "filters": json.dumps(filters),
                "order_by": "name asc", "limit_start": len(rows),
                "limit_page_length": self.PAGE,
            })["data"]
            rows += batch
            if len(batch) < self.PAGE:
                break
        count = self._call("GET", "/api/method/frappe.client.get_count", params={
            "doctype": doctype, "filters": json.dumps(filters),
        })["message"]
        unique = {r["name"]: r for r in rows}
        if len(rows) != count or not one_per_line and len(unique) != count:
            raise ErpRefused(f"incomplete list: read {len(rows)} of {count} records")
        return list(unique.values())
