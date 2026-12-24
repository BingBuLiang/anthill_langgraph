"""Restricted capability context passed to a tool instead of the Host instance."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolContext:
    case_id: str
    agent_id: str
    role: str
    skills: Any = None
