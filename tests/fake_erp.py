"""A stand-in ERPNext that accepts a payment, then drops the connection.

Used to test what the gateway does when it can't tell whether a payment went
through. Prints one line per payment received.
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": {
            "name": "ACC-PINV-2026-99999", "company": "Northwind Demo Ltd", "currency": "USD",
            "docstatus": 1, "outstanding_amount": 10, "supplier": "X", "credit_to": "Y",
        }}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        with open("/tmp/payments", "a") as f:
            f.write("payment\n")
        self.connection.close()

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", 9999), Handler).serve_forever()
