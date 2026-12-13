from pydantic import Field, JsonValue

from anthill.contracts.base import StrictModel
from anthill.evidence.records import Coverage
from anthill.evidence.status import EvidenceReadStatus, ObservationStatus
from anthill.network.reads import ReadRequest


class ReadFeedback(StrictModel):
    request: ReadRequest
    observation_id: str
    status: ObservationStatus
    evidence_status: EvidenceReadStatus
    coverage: Coverage | None = None
    evidence_refs: tuple[str, ...] = ()
    error_code: str | None = None
    capture_scope: dict[str, str | None] | None = None
    archived_stdout: dict[str, JsonValue] | None = None
    truncated: bool = False
    adapter_calls: int = Field(ge=0, le=1)
    physical_reads: int | None = Field(default=None, ge=0, le=1)
    omitted_evidence_refs: int = Field(default=0, ge=0)
    reused: bool = False
