"""Load and apply the policy file. Any doubt about the file is an error."""

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

import strict_yaml


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Agent(_Strict):
    requester: str  # the person this agent acts for
    allow: list[str]


class _PolicyFile(_Strict):
    version: Literal[1]
    default: Literal["deny"]
    approval_expires_hours: int = Field(ge=1, le=168)
    people: dict[str, list[Literal["approver", "admin", "reviewer"]]]
    agents: dict[str, _Agent]


class Policy:
    def __init__(self, path, known_actions):
        raw = Path(path).read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        parsed = _PolicyFile.model_validate(strict_yaml.load(raw))
        self.approval_expires_hours = parsed.approval_expires_hours
        self.people = parsed.people
        self._requesters = {name: a.requester for name, a in parsed.agents.items()}
        if strangers := set(self._requesters.values()) - set(self.people):
            raise ValueError(f"requesters who aren't listed as people: {sorted(strangers)}")
        for person, roles in self.people.items():
            if "reviewer" in roles and (len(roles) > 1 or person in self._requesters.values()):
                raise ValueError(f"{person} reviews payments, so can't have another part in them")
        self._allowed = {name: frozenset(a.allow) for name, a in parsed.agents.items()}
        unknown = set().union(*self._allowed.values()) - set(known_actions)
        if unknown:
            raise ValueError(f"policy names actions the gateway doesn't have: {sorted(unknown)}")

    def allows(self, agent, action):
        return action in self._allowed.get(agent, frozenset())

    def requester(self, agent):
        return self._requesters.get(agent)

    def roles(self, person):
        return self.people.get(person, [])
