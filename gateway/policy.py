"""Load and apply the policy file. Any doubt about the file is an error."""

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML normally lets a repeated key silently replace the first one."""

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(k, deep=True) for k, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ValueError(f"repeated key in policy near line {node.start_mark.line + 1}")
        return super().construct_mapping(node, deep)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Agent(_Strict):
    requester: str  # the person this agent acts for
    allow: list[str]


class _PolicyFile(_Strict):
    version: Literal[1]
    default: Literal["deny"]
    approval_expires_hours: int = Field(ge=1, le=168)
    people: dict[str, list[Literal["approver", "admin"]]]
    agents: dict[str, _Agent]


class Policy:
    def __init__(self, path, known_actions):
        raw = Path(path).read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        parsed = _PolicyFile.model_validate(yaml.load(raw, Loader=_UniqueKeyLoader))
        self.approval_expires_hours = parsed.approval_expires_hours
        self.people = parsed.people
        self._requesters = {name: a.requester for name, a in parsed.agents.items()}
        if strangers := set(self._requesters.values()) - set(self.people):
            raise ValueError(f"requesters who aren't listed as people: {sorted(strangers)}")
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
