"""C-10 limited on purpose to the payments that the gateway's own user made.

Mounted over the real bank_ledger.py in a test. The reconciler itself has no such setting.
It shows why C-10 starts from the ledger: what others entered is never looked at.
"""

from real_bank_ledger import *  # noqa: F403
import real_bank_ledger


class BankLedger(real_bank_ledger.BankLedger):
    def read(self, start, end):
        found = super().read(start, end)
        by_gateway = {n for n, p in found["payments"].items()
                      if p["owner"] == "gateway-svc@example.com"}
        found["entries"] = [e for e in found["entries"] if e["voucher_no"] in by_gateway]
        return found
