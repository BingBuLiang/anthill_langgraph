from datetime import UTC, datetime

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord


class FakeReadGateway:
    def __init__(self, responses: dict[tuple[str, str], dict]):
        self._responses = responses
        self.calls: list[ReadRequest] = []

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls.append(request)
        body = self._responses.get((request.device, request.operation), {})
        return ObservationRecord(
            observation_id=f"obs:{request.request_id}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=ObservationStatus.SUCCEEDED,
            collected_at=datetime.now(UTC),
            payload=body,
        )