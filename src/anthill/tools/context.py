"""Restricted capability context passed to a tool instead of the Host instance."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from anthill.knowledge.skills import LoadedSkill
    from anthill.topology.pool import Query


class SkillProvider(Protocol):
    """The only skill capability a tool context exposes."""

    def get(self, skill_id: str) -> LoadedSkill | None: ...


class TopologyQueryProvider(Protocol):
    """Authorized, budgeted access to a topology selection."""

    def query(self, query: Query) -> dict: ...

    def update(self, action, feedback_factory) -> tuple[dict, dict]: ...


class LedgerProvider(Protocol):
    """Restricted diagnostic-ledger capability exposed to its business tool."""

    def update(self, request) -> dict: ...


@dataclass(frozen=True)
class ToolContext:
    case_id: str
    agent_id: str
    role: str
    skills: SkillProvider | None = None
    topology: TopologyQueryProvider | None = None
    ledger: LedgerProvider | None = None
