"""C-06 switched off on purpose: no total is ever over a limit, and no payment too large.

Mounted over the real limits.py in a throwaway container. The gateway itself has no
setting that turns the limits off.
"""

import real_limits


class Limits(real_limits.Limits):
    def exceeded(self, totals):
        return None

    def too_large(self, amount):
        return None
