"""C-02 switched off on purpose: every agent may do everything.

Mounted over the real policy.py in a throwaway container. The gateway itself has
no setting that turns the policy off.
"""

import hashlib
from pathlib import Path


class Policy:
    approval_expires_hours = 24

    def __init__(self, path, known_actions):
        self.sha256 = hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def allows(self, agent, action):
        return True
