"""Restricted capability context passed to a tool instead of the Host instance."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from anthill.knowledge.skills import LoadedSkill


class SkillProvider(Protocol):
    """The only skill capability a tool context exposes."""

    def get(self, skill_id: str) -> LoadedSkill | None: ...


@dataclass(frozen=True)
class ToolContext:
    case_id: str
    agent_id: str
    role: str
    skills: SkillProvider | None = None
