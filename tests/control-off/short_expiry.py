"""The real policy, but approvals expire after seconds instead of hours, so a test can
wait for it. Everything that acts on the expiry is the real code."""

import real_policy

SECONDS = 12


class Policy(real_policy.Policy):
    def __init__(self, path, known_actions):
        super().__init__(path, known_actions)
        self.approval_expires_hours = SECONDS / 3600
