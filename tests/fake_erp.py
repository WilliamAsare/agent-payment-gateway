"""A stand-in ERPNext that accepts a payment, then drops the connection.

Used to test what the gateway does when it can't tell whether a payment went
through. Adds a line to /tmp/payments for each payment. With "hang" it never
answers, which leaves time to kill the gateway halfway through a payment.
"""

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote_plus

INVOICE = "ACC-PINV-2026-99999"
# In the approved baseline, with the account number it has there.
SUPPLIER = "Ashgrove Office Supplies"
COMMON = {"supplier": SUPPLIER, "company": "Northwind Demo Ltd", "currency": "USD",
          "docstatus": 1, "grand_total": 10, "rounded_total": 10}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = unquote_plus(self.path).partition("?")
        # A test can name a request to drop in /tmp/drop.
        if os.path.exists("/tmp/drop") and re.search(open("/tmp/drop").read(), path + "?" + query):
            self.connection.close()
            return
        one = path.count("/") > 3  # /api/resource/<type>/<name>
        if "get_count" in path:
            answer = {"message": 0 if '["name", "!=",' in query else 1}
        elif "/Bank Account" in path:
            answer = {"data": [{"name": f"{SUPPLIER} - Fictional Demo Bank",
                                "bank_account_no": "000100010001"}]}
        elif "/Supplier" in path:
            answer = {"data": {"name": SUPPLIER, "disabled": 0, "on_hold": 0, "is_frozen": 0}}
        elif "/Purchase Order" in path:
            answer = {"data": {**COMMON, "name": "PUR-ORD-2026-99999", "status": "To Bill"}}
        elif one:
            answer = {"data": {**COMMON, "name": INVOICE, "outstanding_amount": 10,
                               "credit_to": "Y", "bill_no": "F-1", "on_hold": 0,
                               "items": [{"purchase_order": "PUR-ORD-2026-99999"}]}}
        elif '["name", "!=",' in query:  # the supplier's other invoices
            answer = {"data": []}
        else:
            answer = {"data": [{**COMMON, "name": INVOICE}]}
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        with open("/tmp/payments", "a") as f:
            f.write("payment\n")
        if "hang" in sys.argv:
            time.sleep(60)
        self.connection.close()

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("127.0.0.1", 9999), Handler).serve_forever()
