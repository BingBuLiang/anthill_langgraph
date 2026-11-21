"""Persisted discovery progress and the detail needed to rebuild a Context Pack."""

from pydantic import Field

from anthill.case.discovery import DiscoveryIncrement, DiscoverySkip
from anthill.case.discovery_progress import DiscoveryAttempt, DiscoveryProgress
from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import ContextEpochs


class DiscoveryProgressEvent(StrictModel):
    """Durable progress produced by committing one discovery execution."""

    request_id: str = Field(min_length=1)
    round_number: int = Field(ge=1)
    progress: DiscoveryProgress
    scope_revision: int | None = Field(default=None, ge=0)
    attempt: DiscoveryAttempt | None = None
    increment: DiscoveryIncrement | None = None
    epochs: ContextEpochs | None = None


class DiscoveryRoundRecord(StrictModel):
    """Progress and query-policy state produced by one completed discovery round."""

    round_number: int = Field(ge=1)
    progress: DiscoveryProgress
    attempts: tuple[DiscoveryAttempt, ...] = ()
    scope_revision: int | None = Field(default=None, ge=0)
    skips: tuple[DiscoverySkip, ...] = ()
    deferred: tuple[str, ...] = ()
    resolved_need_ids: tuple[str, ...] = ()
    epochs: ContextEpochs | None = None
