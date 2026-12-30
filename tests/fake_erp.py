"""A stand-in ERPNext that accepts a payment, then drops the connection.

Used to test what the gateway does when it can't tell whether a payment went
through. Adds a line to /tmp/payments for each payment. With "hang" it never
answers, which leaves time to kill the gateway halfway through a payment.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if "get_count" in self.path:
            answer = {"message": 1}
        elif "Bank" in self.path:
            answer = {"data": [{"name": "X - Bank", "bank_account_no": "000900090009"}]}
        else:
            answer = {"data": {
                "name": "ACC-PINV-2026-99999", "company": "Northwind Demo Ltd",
                "currency": "USD", "docstatus": 1, "outstanding_amount": 10,
                "supplier": "X", "credit_to": "Y",
            }}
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
