"""Minimal contracts for agent-facing tools."""

from typing import Protocol

from pydantic import BaseModel

from anthill.contracts.base import StrictModel
from anthill.tools.context import ToolContext
from anthill.tools.feedback import ToolFeedback


class ToolInput(StrictModel):
    """Base model for a tool's input schema and runtime argument validation."""


class Tool(Protocol):
    """A tool owns its input model, execution and business feedback."""

    name: str
    description: str
    input_model: type[BaseModel]
    resident_fields: tuple[str, ...]
    foldable: bool

    def execute(self, arguments: dict, context: ToolContext) -> ToolFeedback: ...
