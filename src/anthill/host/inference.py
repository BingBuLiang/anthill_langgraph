"""Request-local facts shared with the SDK hook, outside Agent-visible input."""

from asyncio import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class Attempt:
    turn: str
    number: int
    reservation: str
    # None for scripted backends without a wire hook.
    authorized: bool | None = None
    binding: dict | None = None
    response: dict | None = None
    tokens: int | None = None
    reply: tuple | None = None
    error: BaseException | None = None
    launched: Future | None = None
    backoff: float = 0
    paper_validate: object | None = None
    pos_wink_shown: bool = False
    pos_wink_suppression: str | None = None

    @contextmanager
    def activate(self):
        """Scope to one projection or invocation, including exceptional exits."""
        token = current_attempt.set(self)
        try:
            yield
        finally:
            current_attempt.reset(token)


current_attempt: ContextVar[Attempt | None] = ContextVar("model_attempt", default=None)
