import asyncio
import json
import logging
import os
import sqlite3
from asyncio import timeout
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol, runtime_checkable
from uuid import uuid4

from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.observations import (
    InMemoryObservationStore,
    ObservationRecord,
    ObservationStatus,
)
from anthill.evidence.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.errors import CliCommandDenied, UnsupportedRead
from anthill.network.reads import READ_CLI, ReadRequest


@runtime_checkable
class ReadGateway(Protocol):
    async def read(self, request: ReadRequest) -> ObservationRecord: ...


class GatekeepingReadGateway:
    """Case-scoped authorization, idempotency and trusted adapter provenance."""

    def __init__(
        self,
        adapter: ReadGateway,
        *,
        case_id: str,
        raw_outputs: RawOutputStore | None = None,
        observations: InMemoryObservationStore,
        authorize: Callable[[ReadRequest], None],
        initiator: str | None = None,
        cli_policy: CommandSafetyPolicy | None = None,
        device_platforms: Mapping[str, str] | None = None,
    ) -> None:
        self._adapter = adapter
        self._case_id = case_id
        if raw_outputs is not None and raw_outputs.case_id != case_id:
            raise PermissionDenied("archive belongs to a different case")
        self._output_store = raw_outputs
        self._requests: dict[str, tuple[ReadRequest, ObservationRecord | None]] = {}
        self._request_lock = asyncio.Lock()
        self._observations = observations
        self._last_adapter_request_id: str | None = None
        self._authorize = authorize
        self._initiator = initiator
        self._executor = getattr(self._adapter, "identity", None) or type(self._adapter).__name__
        self._cli_policy = cli_policy
        raw_platforms = (
            device_platforms
            if device_platforms is not None
            else getattr(self._adapter, "device_platforms", {})
        )
        self._device_platforms: dict[str, str] = {
            str(dev).upper(): str(plat).lower() for dev, plat in raw_platforms.items()
        }

    def admit_cli_request(self, request: ReadRequest) -> tuple[ReadRequest, CliAdmissionDecision]:
        """Validate Case, permission, and platform CommandSafetyPolicy for `READ_CLI`."""
        if request.case_id != self._case_id:
            raise PermissionDenied("request belongs to a different case")
        self._authorize(request)
        if self._cli_policy is None or not self.supports_cli:
            raise UnsupportedRead("READ_CLI is not supported by this adapter")
        platform = self._device_platforms.get(request.device.upper())
        decision = self._cli_policy.admit(
            platform=platform,
            command=request.command,
            device=request.device,
        )
        if not decision.admitted:
            if decision.reason_code == "UNSUPPORTED_PLATFORM":
                raise UnsupportedRead(decision.reason)
            raise CliCommandDenied(
                code=decision.reason_code,
                reason=decision.reason,
                device=request.device,
            )
        if not decision.normalized_command:
            raise ContractViolation("missing normalized command")
        normalized = request.model_copy(update={"command": decision.normalized_command})
        if normalized != request:
            self._authorize(normalized)
        return normalized, decision

    @property
    def supports_refresh(self) -> bool:
        """Replay catalogs describe a snapshot unless the adapter explicitly says otherwise."""
        declared = getattr(self._adapter, "supports_refresh", None)
        if isinstance(declared, bool):
            return declared
        return getattr(self._adapter, "command_catalog", None) is None

    @property
    def supports_cli(self) -> bool:
        """Availability only: each command still needs task, device and policy admission."""
        return self._cli_policy is not None and getattr(self._adapter, "supports_cli", True)

    def replay_commands(
        self,
        device: str,
        *,
        case_id: str,
        authorized: bool,
        permits: Callable[[ReadRequest], bool] | None,
    ) -> tuple[str, ...] | None:
        """Project only catalog entries admitted by the current CLI policy and role grant."""
        catalog = getattr(self._adapter, "command_catalog", None)
        if catalog is None:
            return None
        if not authorized or not self.supports_cli:
            return ()
        allowed = []
        for command in catalog.get(device, ()):
            try:
                admitted, _ = self.admit_cli_request(
                    ReadRequest(
                        case_id=case_id,
                        request_id="command-catalog-check",
                        device=device,
                        command=command,
                    )
                )
            except (PermissionDenied, ContractViolation, UnsupportedRead):
                continue
            if permits is None or permits(admitted):
                allowed.append(admitted.command)
        return tuple(dict.fromkeys(allowed))

    def was_dispatched(self, request_id: str) -> bool:
        """Distinguish network transport dispatch from adapter preflight."""
        return request_id == getattr(
            self._adapter,
            "last_dispatched_request_id",
            self._last_adapter_request_id,
        )

    async def read(
        self,
        request: ReadRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> ObservationRecord:
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        async with self._request_lock:
            try:
                request, _ = self.admit_cli_request(request)
            except PermissionDenied:
                return self._ledger_failure(
                    request, "PERMISSION_DENIED", ObservationStatus.PERMISSION_DENIED
                )
            except UnsupportedRead:
                return self._ledger_failure(
                    request, "UNSUPPORTED_OPERATION", ObservationStatus.UNSUPPORTED
                )
            except ContractViolation:
                return self._ledger_failure(request, "INVALID_REQUEST")
            key = request.request_id
            previous = self._requests.get(key)
            if previous is not None:
                if previous[0] != request:
                    raise ContractViolation(f"conflicting request ID: {key}")
                if previous[1] is None:
                    return self._ledger_failure(request, "RECONCILE_REQUIRED")
                return previous[1].model_copy(deep=True)
            if deadline is not None and monotonic() >= deadline:
                return self._ledger_failure(request, "CASE_DEADLINE", ObservationStatus.TIMED_OUT)
            serialized = None
            archive = self._output_store
            if archive is not None and archive.persistent:
                serialized = json.dumps(
                    request.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                try:
                    reserved, saved = self.reserve_request(
                        request.request_id,
                        serialized,
                    )
                except RawOutputError:
                    return self._ledger_failure(request, "REQUEST_STORE_UNAVAILABLE")
                if not reserved:
                    if saved is None:
                        return self._ledger_failure(request, "RECONCILE_REQUIRED")
                    try:
                        record = ObservationRecord.model_validate_json(saved)
                        if record.request != request or not record.matches_request(request):
                            return self._ledger_failure(request, "RECONCILE_REQUIRED")
                        if record.status == ObservationStatus.SUCCEEDED and (
                            record.payload.get("executed_command") != request.command
                        ):
                            return self._ledger_failure(request, "RECONCILE_REQUIRED")
                        if record.initiator != self._initiator or (
                            record.executor is not None and record.executor != self._executor
                        ):
                            return self._ledger_failure(
                                request,
                                "REPLAY_AUTHORITY_MISMATCH",
                                ObservationStatus.PERMISSION_DENIED,
                            )
                        for ref in record.raw_output_refs:
                            archive.verify(ref.digest, ref.captured_bytes)
                    except (ValidationError, RawOutputError):
                        return self._ledger_failure(request, "RECONCILE_REQUIRED")
                    self._observations.append_once(record)
                    self._requests[key] = (request, record.model_copy(deep=True))
                    return record
            self._requests[key] = (request, None)
            remaining = None if deadline is None else deadline - monotonic()
            record = await self._execute_read(request, timeout_seconds=remaining)
            if serialized is not None:
                try:
                    self.complete_request(
                        request.request_id,
                        serialized,
                        record.model_dump_json(),
                    )
                except RawOutputError:
                    record = record.model_copy(
                        update={
                            "status": ObservationStatus.FAILED,
                            "error_code": "RECONCILE_REQUIRED",
                        }
                    )
            self._observations.append_once(record)
            self._requests[key] = (request, record.model_copy(deep=True))
            return record

    def _ledger_failure(
        self,
        request: ReadRequest,
        error_code: str,
        status: ObservationStatus = ObservationStatus.FAILED,
    ) -> ObservationRecord:
        record = self._failure(request, status, error_code).model_copy(
            update={"initiator": self._initiator, "task_ref": request.task_ref},
        )
        self._observations.append_once(record)
        return record

    async def _execute_read(
        self,
        request: ReadRequest,
        *,
        timeout_seconds: float | None,
    ) -> ObservationRecord:
        if timeout_seconds is not None and timeout_seconds <= 0:
            return self._failure(request, ObservationStatus.TIMED_OUT, "CASE_DEADLINE").model_copy(
                update={"initiator": self._initiator, "task_ref": request.task_ref},
            )
        self._last_adapter_request_id = request.request_id
        started = datetime.now(UTC)
        try:
            async with timeout(timeout_seconds):
                record = await self._read_adapter(request)
        except TimeoutError:
            record = self._failure(request, ObservationStatus.TIMED_OUT, "CASE_DEADLINE")
        return record.model_copy(
            deep=True,
            update={
                "collection_started_at": started,
                "collection_ended_at": datetime.now(UTC),
                "initiator": self._initiator,
                "executor": self._executor,
                "task_ref": request.task_ref,
                "query_dispatched": (
                    record.query_dispatched
                    if record.query_dispatched is not None
                    else self.was_dispatched(request.request_id)
                ),
            },
        )

    async def _read_adapter(self, request: ReadRequest) -> ObservationRecord:
        try:
            record = await self._adapter.read(request.model_copy(deep=True))
        except TimeoutError:
            return self._failure(request, ObservationStatus.TIMED_OUT, "TIMEOUT")
        except PermissionDenied:
            return self._failure(request, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED")
        except UnsupportedRead:
            return self._failure(request, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION")
        except Exception:
            logging.exception("Adapter failed for read %s", request.request_id)
            return self._failure(request, ObservationStatus.FAILED, "ADAPTER_ERROR")

        if not isinstance(record, ObservationRecord) or not record.matches_request(request):
            return self._failure(request, ObservationStatus.FAILED, "RESPONSE_REQUEST_MISMATCH")
        if record.status == ObservationStatus.SUCCEEDED and (
            record.payload.get("executed_command") != request.command
        ):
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
            operation=READ_CLI,
            status=status,
            collected_at=datetime.now(UTC),
            error_code=error_code,
            raw_archive_status="UNAVAILABLE",
            request=request,
        )

    def _request_db(self) -> sqlite3.Connection:
        # Keep this index beside, but independent from, existing content blobs.
        try:
            if self._output_store is None or not self._output_store.persistent:
                raise RawOutputError("REQUEST_STORE_UNAVAILABLE")
            path = self._output_store.case_directory() / "requests.sqlite3"
            if path.is_symlink():
                raise RawOutputError("REQUEST_STORE_UNSAFE")
            db = sqlite3.connect(path, timeout=10)
            os.chmod(path, 0o600)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests "
                "(request_id TEXT PRIMARY KEY, request TEXT NOT NULL, observation TEXT)"
            )
            db.commit()
            return db
        except (OSError, sqlite3.Error) as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc

    def reserve_request(self, request_id: str, request: str) -> tuple[bool, str | None]:
        """Reserve once, or return the durable result; incomplete reservations fail closed."""
        try:
            with closing(self._request_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT request, observation FROM requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if row is None:
                    db.execute("INSERT INTO requests VALUES (?, ?, NULL)", (request_id, request))
                    return True, None
                if row[0] != request:
                    raise ContractViolation(f"conflicting request ID: {request_id}")
                return False, row[1]
        except sqlite3.Error as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc

    def complete_request(self, request_id: str, request: str, observation: str) -> None:
        try:
            with closing(self._request_db()) as db, db:
                cursor = db.execute(
                    "UPDATE requests SET observation=? "
                    "WHERE request_id=? AND request=? AND observation IS NULL",
                    (observation, request_id, request),
                )
                if cursor.rowcount != 1:
                    raise RawOutputError("REQUEST_RESERVATION_LOST")
        except sqlite3.Error as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc
