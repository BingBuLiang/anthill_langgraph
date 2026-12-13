"""SDK-neutral definitions for configured agent roles."""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType

from anthill.contracts.errors import DomainError

_LIMIT_KEYS = frozenset({
    "seconds", "llm_calls", "model_raw_bytes", "reserve_llm_calls", "reserve_network_reads",
    "reserve_evidence_accesses", "reserve_archive_scan_bytes", "reserve_model_raw_bytes",
})


class InvalidRoleConfiguration(DomainError, ValueError):
    """An agent role is missing, duplicated, or invalid."""


@dataclass(frozen=True, slots=True)
class AgentBlueprint:
    """Immutable role definition used for SDK-neutral construction."""

    definition_id: str
    definition_version: int
    name: str
    instructions: str
    model: str
    description: str
    capabilities: tuple[str, ...]
    tool_tags: tuple[str, ...]
    max_turns: int
    max_seconds: int
    handoff_timeout_seconds: int | None = None
    initial_limits: Mapping[str, int] = field(default_factory=dict)
    delegated_limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.definition_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*", self.definition_id
        ):
            raise InvalidRoleConfiguration("definition_id must be a lower-case role ID")
        limits = ("definition_version", "max_turns", "max_seconds")
        if self.handoff_timeout_seconds is not None:
            limits += ("handoff_timeout_seconds",)
        for key in limits:
            value = getattr(self, key)
            if type(value) is not int or value <= 0:
                raise InvalidRoleConfiguration(f"{key} must be a positive integer")
        for profile in ("initial_limits", "delegated_limits"):
            values = getattr(self, profile)
            if not isinstance(values, Mapping) or values.keys() - _LIMIT_KEYS or any(
                type(value) is not int or value < (1 if key == "seconds" else 0)
                for key, value in values.items()
            ):
                raise InvalidRoleConfiguration(f"Invalid {profile} resource bounds")
            object.__setattr__(self, profile, MappingProxyType(dict(values)))
        for key in ("name", "instructions", "model", "description"):
            value = getattr(self, key)
            if not isinstance(value, str) or not value.strip():
                raise InvalidRoleConfiguration(f"{key} must be a nonempty string")
        if any(character.isspace() for character in self.model):
            raise InvalidRoleConfiguration("model must be an explicit model ID without whitespace")
        for key in ("capabilities", "tool_tags"):
            tags = getattr(self, key)
            if not isinstance(tags, tuple) or any(
                not isinstance(tag, str) or not tag or tag.strip() != tag for tag in tags
            ):
                raise InvalidRoleConfiguration(f"{key} must contain nonempty string tags")
            if len(set(tags)) != len(tags):
                raise InvalidRoleConfiguration(f"{key} contains duplicate tags")

    @property
    def configuration_fingerprint(self) -> str:
        """Identify the effective role configuration, including prompt contents."""
        optional = {"handoff_timeout_seconds", "initial_limits", "delegated_limits"}
        config = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name not in optional or value:
                config[item.name] = dict(value) if isinstance(value, Mapping) else value
        serialized = json.dumps(config, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
