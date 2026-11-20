from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import uuid4

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.network import ReadRequest
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.capabilities import CapabilityRegistry


@runtime_checkable
class ReadGateway(Protocol):
    """只读网络数据采集网关端口（L2 Evidence Gateway）。

    网关只执行无副作用的网络采集操作，保留原始回显以供解释与追溯。
    超时、未授权及命令失败通过 ObservationStatus 表达。
    """

    async def read(self, request: ReadRequest) -> ObservationRecord: ...


class GatekeepingReadGateway:
    """Authorize and validate a case-scoped read before invoking the adapter."""

    def __init__(
        self,
        adapter: ReadGateway,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: ReadPermissionPolicy | None = None,
    ) -> None:
        self._adapter = adapter
        self._case = case.model_copy(deep=True)
        self._capabilities = capabilities
        self._observations = observations
        self._permissions = permissions or ReadPermissionPolicy(set(capabilities.operations))

    async def read(self, request: ReadRequest) -> ObservationRecord:
        request = request.model_copy(deep=True)
        try:
            if request.case_id != self._case.case_id:
                raise PermissionDenied("request belongs to a different case")
            self._permissions.check(self._case.task, request)
            self._capabilities.get(request.operation).validate_request(request)
        except PermissionDenied:
            record = self._failure(
                request, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED"
            )
        except UnsupportedCapability:
            record = self._failure(request, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION")
        except ContractViolation:
            record = self._failure(request, ObservationStatus.FAILED, "INVALID_REQUEST")
        else:
            record = await self._read_adapter(request)

        self._observations.append_once(record)
        return record

    async def _read_adapter(self, request: ReadRequest) -> ObservationRecord:
        try:
            record = await self._adapter.read(request.model_copy(deep=True))
        except TimeoutError:
            return self._failure(request, ObservationStatus.TIMED_OUT, "TIMEOUT")
        except PermissionDenied:
            return self._failure(request, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED")
        except UnsupportedCapability:
            return self._failure(request, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION")
        except Exception:
            return self._failure(request, ObservationStatus.FAILED, "ADAPTER_ERROR")

        if not isinstance(record, ObservationRecord) or not record.matches_request(request):
            return self._failure(request, ObservationStatus.FAILED, "RESPONSE_REQUEST_MISMATCH")
        return record.model_copy(deep=True, update={"request": request})

    @staticmethod
    def _failure(
        request: ReadRequest, status: ObservationStatus, error_code: str
    ) -> ObservationRecord:
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=status,
            collected_at=datetime.now(UTC),
            error_code=error_code,
            request=request,
        )
