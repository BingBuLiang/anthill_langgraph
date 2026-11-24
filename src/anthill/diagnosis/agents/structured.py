"""Structured proposal boundary shared by the three diagnosis roles."""

from typing import Protocol

from pydantic import BaseModel


class StructuredModel(Protocol):
    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T]
    ) -> T: ...
