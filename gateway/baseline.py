"""The approved suppliers and their bank accounts, as Carol last approved them.

This is what ERPNext's records are compared with, so the gateway can only read the
file. It says what is in ERPNext now, and Carol decides whether that becomes the
baseline. Account numbers are in it only as keyed hashes and last four digits.
"""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from proposals import last_four


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Supplier(_Strict):
    bank_account: str
    account_hmac: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    account_last_four: str


class _File(_Strict):
    version: Literal[1]
    approved_by: str
    approved_at: str
    suppliers: dict[str, Supplier]


class Baseline:
    def __init__(self, path):
        """Without a file the gateway starts, but no payment can pass the checks."""
        self.sha256, self.suppliers = None, None
        if Path(path).exists():
            raw = Path(path).read_bytes()
            self.suppliers = _File.model_validate_json(raw).suppliers
            self.sha256 = hashlib.sha256(raw).hexdigest()


def read_suppliers(erp, keyed_hash):
    """Every supplier in ERPNext that could be approved, and why the others can't."""
    accounts = {}
    for a in erp.list_all("Bank Account", ["name", "party", "bank_account_no"],
                          [["party_type", "=", "Supplier"], ["disabled", "=", 0]]):
        accounts.setdefault(a["party"], []).append(a)
    good, left_out = {}, {}
    for s in erp.list_all("Supplier", ["name", "disabled", "on_hold", "is_frozen"], []):
        mine = accounts.get(s["name"], [])
        if s["disabled"] or s["on_hold"] or s["is_frozen"]:
            left_out[s["name"]] = "disabled, frozen or on hold"
        elif len(mine) != 1 or not mine[0]["bank_account_no"]:
            left_out[s["name"]] = "doesn't have exactly one active bank account"
        else:
            number = mine[0]["bank_account_no"]
            good[s["name"]] = {"bank_account": mine[0]["name"],
                               "account_hmac": keyed_hash(number.encode()),
                               "account_last_four": last_four(number)}
    return good, left_out


def code_for(suppliers):
    """Ties an approval to exactly the list that was shown."""
    return hashlib.sha256(json.dumps(suppliers, sort_keys=True).encode()).hexdigest()[:12]


def as_file(person, suppliers):
    return json.dumps({
        "version": 1, "approved_by": person,
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "suppliers": suppliers}, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
