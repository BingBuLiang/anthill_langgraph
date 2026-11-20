from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import ReadRequest
from anthill.evidence.observations import ObservationRecord


class FakeResponse(StrictModel):
    payload: dict = Field(default_factory=dict)
    status: ObservationStatus = ObservationStatus.SUCCEEDED
    collected_at: AwareDatetime | None = None
    error_code: str | None = None


class FakeReadGateway:
    """Replay fixtures by operation, with optional overrides for individual requests."""

    def __init__(
        self,
        responses: Mapping[tuple[str, str], dict | FakeResponse],
        *,
        request_responses: Mapping[tuple[str, str], FakeResponse] | None = None,
    ) -> None:
        self._responses = deepcopy(dict(responses))
        self._request_responses = deepcopy(dict(request_responses or {}))
        self._seen_requests: set[str] = set()
        self.calls: list[ReadRequest] = []

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls.append(request.model_copy(deep=True))
        response = self._request_responses.get((request.operation, request.request_id))
        if response is None:
            fixture = self._responses.get((request.device, request.operation), {})
            response = (
                fixture if isinstance(fixture, FakeResponse) else FakeResponse(payload=fixture)
            )

        observation_id = f"obs:{request.request_id}"
        if request.request_id in self._seen_requests:
            observation_id = f"obs:retry:{uuid4()}"
        self._seen_requests.add(request.request_id)
        return ObservationRecord(
            observation_id=observation_id,
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=response.status,
            collected_at=response.collected_at or datetime.now(UTC),
            payload=deepcopy(response.payload),
            error_code=response.error_code,
            request=request.model_copy(deep=True),
        )
