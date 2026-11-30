"""Unified, request-idempotent gateway session for archived command output."""

import asyncio
import json
from time import monotonic

from pydantic import ValidationError

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.raw_outputs import RawOutputError, RawOutputStore

INLINE_OUTPUT_BYTES = 16 * 1024


class OutputSession(GatekeepingReadGateway):
    """One session owns request identities; observations retain independent identities."""

    def __init__(self, *args, raw_outputs: RawOutputStore | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._output_store = raw_outputs
        self._requests: dict[tuple[str, str], tuple[ReadRequest, ObservationRecord]] = {}
        self._request_lock = asyncio.Lock()

    async def read(
        self, request: ReadRequest, *, timeout_seconds: float | None = None,
    ) -> ObservationRecord:
        request = request.model_copy(deep=True)
        if request.case_id != self._case.case_id:
            return await super().read(request, timeout_seconds=timeout_seconds)
        # Replays must pass the current session's authorization, too.  A saved
        # response can contain raw output collected under a different policy.
        try:
            self.validate_request(request)
        except (PermissionDenied, UnsupportedCapability, ContractViolation):
            return await super().read(request, timeout_seconds=timeout_seconds)
        key = (request.case_id, request.request_id)
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        async with self._request_lock:
            if deadline is not None and monotonic() >= deadline:
                return await super().read(request, timeout_seconds=0)
            previous = self._requests.get(key)
            if previous is not None:
                if previous[0] != request:
                    raise ContractViolation(f"conflicting request ID: {request.request_id}")
                return previous[1].model_copy(deep=True)
            serialized = json.dumps(
                request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
            )
            persistent = self._output_store is not None and self._output_store.persistent
            if persistent:
                try:
                    reserved, saved = self._output_store.reserve_request(
                        request.request_id, serialized,
                    )
                except RawOutputError:
                    return self._ledger_failure(request, "REQUEST_STORE_UNAVAILABLE")
                if not reserved:
                    if saved is None:
                        return self._ledger_failure(request, "RECONCILE_REQUIRED")
                    try:
                        record = ObservationRecord.model_validate_json(saved)
                    except ValidationError:
                        return self._ledger_failure(request, "RECONCILE_REQUIRED")
                    if record.initiator != self._initiator or (
                        record.executor is not None and record.executor != self._executor
                    ):
                        return self._ledger_failure(
                            request, "REPLAY_AUTHORITY_MISMATCH", ObservationStatus.PERMISSION_DENIED,
                        )
                    self._observations.append_once(record)
                    self._requests[key] = (request, record.model_copy(deep=True))
                    return record
            remaining = None if deadline is None else deadline - monotonic()
            record = await self._execute_read(request, timeout_seconds=remaining)
            if persistent:
                try:
                    self._output_store.complete_request(
                        request.request_id, serialized, record.model_dump_json(),
                    )
                except RawOutputError:
                    # The capture is known in this process. Keep its provenance and
                    # report the missing durable receipt without repeating the read.
                    reconciled = record.model_copy(update={
                        "status": ObservationStatus.FAILED,
                        "error_code": "RECONCILE_REQUIRED",
                    })
                    self._observations.append_once(reconciled)
                    self._requests[key] = (request, reconciled.model_copy(deep=True))
                    return reconciled
            self._observations.append_once(record)
            self._requests[key] = (request, record.model_copy(deep=True))
            return record

    def _ledger_failure(
        self, request: ReadRequest, error_code: str,
        status: ObservationStatus = ObservationStatus.FAILED,
    ) -> ObservationRecord:
        record = self._failure(request, status, error_code).model_copy(
            update={"initiator": self._initiator, "task_ref": request.task_ref},
        )
        self._observations.append_once(record)
        return record

    async def _read_adapter(self, request: ReadRequest) -> ObservationRecord:
        record = await super()._read_adapter(request)
        # Typed payloads are consumed by strict capability schemas.
        if record.raw_output_refs and record.normalization_status not in {"READY", "PARTIAL"}:
            payload = {**record.payload, "output": self.describe_output(record)}
            record = record.model_copy(deep=True, update={"payload": payload})
        return record

    def describe_output(self, record: ObservationRecord) -> dict:
        """Return bounded display material while keeping the archive authoritative."""
        result = {}
        for ref in record.raw_output_refs:
            description = ref.model_dump()
            if self._output_store is not None and ref.captured_bytes < INLINE_OUTPUT_BYTES:
                try:
                    data = self._output_store._verified(ref.digest, ref.captured_bytes)
                except RawOutputError:
                    description["available"] = False
                else:
                    description["text"] = data.decode("utf-8", errors="replace")
            result[ref.stream] = description
        return result
