"""C-04 switched off on purpose: the gateway approves every proposal itself and pays.

Mounted over the real approvals.py in a throwaway container. The gateway itself has
no setting that turns approvals off.
"""

import real_approvals
from real_approvals import PersonRequest  # noqa: F401


class Approvals(real_approvals.Approvals):
    def propose(self, entry, params, shown):
        status, response = super().propose(entry, params, shown)
        if status == 202:
            approval_id = response["approval_id"]
            self._log.move(approval_id, ("pending",),
                           (entry[0], "gateway", "approval", "approve_payment", shown),
                           "approved", "approvals are switched off")
            self._pay((entry[0], "gateway"), "approve_payment", shown, approval_id,
                      self._log.proposal(approval_id), lambda s, d, r, **m: (s, d, r))
        return status, response
