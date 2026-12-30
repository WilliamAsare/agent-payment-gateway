"""Passes requests on to ERPNext, until it stops halfway through an answer.

Usage: stopping_erp.py <number of requests to answer> [lose]
With "lose" it leaves the last record out of every page of ledger entries.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

answered = 0


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global answered
        request = Request("http://frontend:8080" + self.path,
                          headers={"Authorization": self.headers["Authorization"]})
        with urlopen(request) as r:
            body = r.read()
        if "lose" in sys.argv and "GL%20Entry?" in self.path and "voucher_no" in self.path:
            body = json.dumps({"data": json.loads(body)["data"][:-1]}).encode()
        stop = answered >= int(sys.argv[1])
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[:len(body) // 2] if stop else body)
        answered += 1
        print(f"stand-in: {'cut off' if stop else 'answered'}", file=sys.stderr, flush=True)

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", 9999), Handler).serve_forever()
