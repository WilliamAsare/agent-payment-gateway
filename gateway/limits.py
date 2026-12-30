"""C-06: the limits. Any doubt about the file is an error.

The totals they are compared with are worked out from the log, in log_store.py.
"""

import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

import strict_yaml


class _LimitsFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: Literal[1]
    window_hours: int = Field(ge=1, le=168)
    payments: int = Field(ge=1)
    amount: int = Field(ge=1)
    single_payment: int = Field(ge=1)
    model_calls: int = Field(ge=1)

    @model_validator(mode="after")
    def cap_fits_in_a_day(self):
        # Otherwise one allowed payment could trip the breaker by itself.
        if self.single_payment > self.amount:
            raise ValueError("single_payment is above amount")
        return self


class Limits:
    def __init__(self, path):
        raw = Path(path).read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.values = _LimitsFile.model_validate(strict_yaml.load(raw)).model_dump()
        self.window_hours = self.values["window_hours"]

    def too_large(self, amount):
        """Why the agent may not propose one payment of this amount, or None."""
        cap = self.values["single_payment"]
        if Decimal(str(amount)) > cap:
            return (f"{amount:,.2f} US dollars is above the single-payment cap of {cap:,}. "
                    "A person has to pay it in ERPNext")
        return None

    def exceeded(self, totals):
        """Which limit these totals go over, or None. Reaching one exactly is allowed."""
        for name, what in (("payments", "payments"), ("amount", "US dollars"),
                           ("model_calls", "model calls")):
            if totals[name] > Decimal(self.values[name]):
                shown = f"{totals[name]:,.2f}" if name == "amount" else totals[name]
                return (f"{shown} {what} in {self.window_hours} hours is over the limit of "
                        f"{self.values[name]:,}")
        return None
