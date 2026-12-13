"""Shared model port and existing deployment budgets."""

from typing import Protocol

from pydantic import BaseModel

from anthill.agents.models import AgentBlueprint

CASE_MODEL_CALL_LIMIT = 36
CASE_MODEL_SECONDS = 480


class StructuredModel(Protocol):
    @property
    def token_bound(self) -> int | None: ...

    async def invoke(
        self, definition: AgentBlueprint, context: dict, tools: list[dict], bound: int,
    ) -> tuple[dict, str, int | None, tuple[int, ...], tuple[str, ...]]: ...

    async def invoke_proposal[T: BaseModel](
        self, role: str, instructions: str, context: dict, schema: type[T], *, max_tokens: int,
    ) -> tuple[T | None, int | None]: ...
