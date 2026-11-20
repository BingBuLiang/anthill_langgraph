from pydantic import AwareDatetime, Field
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObservationStatus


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