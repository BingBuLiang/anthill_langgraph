"""SDK-neutral definitions for configured agent roles."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Protocol

from pydantic import BaseModel

from anthill.contracts.errors import DomainError


class InvalidProposal(DomainError):
    """A metered response failed schema validation before a proposal could be built."""

    def __init__(self, feedback: str, tokens: int) -> None:
        super().__init__(feedback)
        self.tokens = tokens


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

    def __post_init__(self) -> None:
        if not isinstance(self.definition_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*", self.definition_id
        ):
            raise InvalidRoleConfiguration("definition_id must be a lower-case role ID")
        if type(self.definition_version) is not int or self.definition_version <= 0:
            raise InvalidRoleConfiguration("definition_version must be a positive integer")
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
        serialized = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class StructuredModel(Protocol):
    @property
    def token_bound(self) -> int | None: ...

    async def invoke(
        self, definition: AgentBlueprint, context: dict, tools: list[dict], bound: int,
    ) -> tuple[dict, str, int | None, tuple[int, ...], tuple[str, ...]]: ...

    async def invoke_proposal[T: BaseModel](
        self, role: str, instructions: str, context: dict, schema: type[T], *, max_tokens: int,
    ) -> tuple[T | None, int | None]: ...
