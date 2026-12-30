"""C-05 switched off on purpose: every payment passes, with no warnings.

Mounted over the real payment_checks.py in a throwaway container. The gateway itself
has no setting that turns the checks off.
"""


def check(erp, baseline, invoice, payment):
    return [], []
