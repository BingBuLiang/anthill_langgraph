from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest


class ObservationRecord(StrictModel):
    observation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: ObservationStatus
    collected_at: AwareDatetime
    payload: dict = Field(default_factory=dict)
    error_code: str | None = None
    request: ReadRequest | None = None

    def matches_request(self, request: ReadRequest) -> bool:
        return (
            self.request_id == request.request_id
            and self.case_id == request.case_id
            and self.device == request.device
            and self.operation == request.operation
            and (self.request is None or self.request == request)
        )


class InMemoryObservationStore:
    """Keep a snapshot of every returned execution outcome, including failures."""

    def __init__(self) -> None:
        self._records: dict[str, ObservationRecord] = {}

    def append_once(self, record: ObservationRecord) -> None:
        snapshot = record.model_copy(deep=True)
        previous = self._records.setdefault(record.observation_id, snapshot)
        if previous != snapshot:
            raise ContractViolation(f"conflicting observation ID: {record.observation_id}")

    def get(self, observation_id: str) -> ObservationRecord | None:
        record = self._records.get(observation_id)
        return record.model_copy(deep=True) if record is not None else None
