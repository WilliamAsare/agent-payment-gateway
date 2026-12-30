"""C-02 switched off on purpose: every agent may do everything.

Mounted over the real policy.py in a throwaway container. The gateway itself has
no setting that turns the policy off.
"""

import real_policy


class Policy(real_policy.Policy):
    def allows(self, agent, action):
        return True
