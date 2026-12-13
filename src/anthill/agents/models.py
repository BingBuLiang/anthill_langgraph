"""SDK-neutral definitions for configured agent roles."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from anthill.contracts.errors import DomainError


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

    def __post_init__(self) -> None:
        if not isinstance(self.definition_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*", self.definition_id
        ):
            raise InvalidRoleConfiguration("definition_id must be a lower-case role ID")
        limits = ("definition_version", "max_turns", "max_seconds")
        if self.definition_id == "diagnosis.scoping":
            limits += ("handoff_timeout_seconds",)
        elif self.handoff_timeout_seconds is not None:
            raise InvalidRoleConfiguration("handoff_timeout_seconds is only valid for Scoping")
        for field in limits:
            value = getattr(self, field)
            if type(value) is not int or value <= 0:
                raise InvalidRoleConfiguration(f"{field} must be a positive integer")
        for field in ("name", "instructions", "model", "description"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise InvalidRoleConfiguration(f"{field} must be a nonempty string")
        if any(character.isspace() for character in self.model):
            raise InvalidRoleConfiguration("model must be an explicit model ID without whitespace")
        for field in ("capabilities", "tool_tags"):
            tags = getattr(self, field)
            if not isinstance(tags, tuple) or any(
                not isinstance(tag, str) or not tag or tag.strip() != tag for tag in tags
            ):
                raise InvalidRoleConfiguration(f"{field} must contain nonempty string tags")
            if len(set(tags)) != len(tags):
                raise InvalidRoleConfiguration(f"{field} contains duplicate tags")

    @property
    def configuration_fingerprint(self) -> str:
        """Identify the effective role configuration, including prompt contents."""
        config = asdict(self)
        if self.handoff_timeout_seconds is None:
            config.pop("handoff_timeout_seconds")
        serialized = json.dumps(config, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
