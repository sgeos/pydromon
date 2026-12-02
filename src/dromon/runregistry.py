"""Operator run policies and canonical registry fingerprints.

A policy is an allow list. An absent policy retains the legacy access rules.
An explicitly empty policy permits no line. Role membership is read at each start.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from dromon.runparams import RunParameter
from dromon.model import check_id, InvalidField


@dataclass(frozen=True, slots=True)
class RunPolicy:
    lines: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name, values in (("lines", self.lines), ("roles", self.roles)):
            if len(values) > 128:
                raise InvalidField(f"policy {name} must hold at most 128 identifiers")
            for value in values:
                check_id(name, value)


def fingerprint(
    commands: Mapping[str, Sequence[str]],
    commits: Mapping[str, Sequence[str]],
    refs: Sequence[str],
    parameters: Mapping[str, Mapping[str, RunParameter]],
    slot: str | None,
    age: int,
    policies: Mapping[str, RunPolicy],
    gate_path: str | None = None,
) -> str:
    """Hash the whole validated registry, independently of table ordering."""
    document = {
        "commands": dict(commands),
        "commit_commands": dict(commits),
        "refs": sorted(refs),
        "parameters": {
            command: {name: asdict(value) for name, value in given.items()}
            for command, given in parameters.items()
        },
        "slot": slot,
        "age": age,
        "policies": {name: asdict(policy) for name, policy in policies.items()},
    }
    if gate_path is not None:
        document["gate_path"] = gate_path
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
