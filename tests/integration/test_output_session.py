import asyncio
from datetime import UTC, datetime
from functools import partial

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import (
    InMemoryObservationStore,
    ObservationRecord,
    ObservationStatus,
    RawOutputRef,
)
from anthill.evidence.raw_outputs import RawOutputError, RawOutputStore
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest


class Policy(CommandSafetyPolicy):
    def admit(self, *, platform, command, device):
        assert device == "CE"
        return CliAdmissionDecision(True, platform, "test", command, normalized_command=command)


class Adapter:
    device_platforms = {"CE": "test"}

    def __init__(self, archive, data):
        self.archive, self.data, self.calls = archive, data, 0

    async def read(self, request):
        self.calls += 1
        await asyncio.sleep(0)
        ref = RawOutputRef(
            stream="stdout",
            digest=self.archive.put(self.data),
            captured_bytes=len(self.data),
            capture_complete=True,
        )
        return ObservationRecord(
            observation_id=f"obs:{self.calls}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation="READ_CLI",
            payload={"executed_command": request.command},
            status=ObservationStatus.SUCCEEDED,
            collected_at=datetime.now(UTC),
            request=request,
            raw_output_refs=(ref,),
            raw_archive_status="AVAILABLE",
        )


@pytest.mark.parametrize("size", [4, 16383, 16384, 16385])
async def test_session_idempotency_and_archived_output(tmp_path, size):
    archive = RawOutputStore(tmp_path / "raw", "case-1")
    adapter = Adapter(archive, b"x" * size)
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="test",
            goal=DiagnosisGoal.single_symptom("test"),
            readable_devices=frozenset({"CE"}),
            allowed_operations={READ_CLI},
        ),
    )
    store = InMemoryObservationStore()
    session = GatekeepingReadGateway(
        adapter,
        case_id=case.case_id,
        observations=store,
        authorize=partial((ReadPermissionPolicy({READ_CLI})).check, case.task),
        cli_policy=Policy(),
        raw_outputs=archive,
    )
    request = ReadRequest(request_id="req:1", case_id="case-1", device="CE", command="show test")
    first, second = await asyncio.gather(session.read(request), session.read(request))
    assert first == second and adapter.calls == 1
    assert len(store.all_for_case("case-1")) == 1
    assert "output" not in first.payload
    stdout = next(ref for ref in first.raw_output_refs if ref.stream == "stdout")
    assert stdout.captured_bytes == size
    reloaded = GatekeepingReadGateway(
        adapter,
        case_id=case.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial((ReadPermissionPolicy({READ_CLI})).check, case.task),
        cli_policy=Policy(),
        raw_outputs=RawOutputStore(tmp_path / "raw", "case-1"),
    )
    assert await reloaded.read(request) == first
    assert adapter.calls == 1
    with pytest.raises(ContractViolation, match="conflicting request ID"):
        await reloaded.read(request.model_copy(update={"command": "show other"}))
    with pytest.raises(ContractViolation, match="conflicting request ID"):
        await session.read(request.model_copy(update={"command": "show other"}))
    other = await session.read(request.model_copy(update={"request_id": "req:2"}))
    assert other.observation_id != first.observation_id
    assert other.raw_output_refs == first.raw_output_refs


async def test_incomplete_reservation_never_reexecutes(tmp_path):
    import json

    archive = RawOutputStore(tmp_path / "raw", "case-1")
    adapter = Adapter(archive, b"output")
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="test",
            goal=DiagnosisGoal.single_symptom("test"),
            readable_devices=frozenset({"CE"}),
            allowed_operations={READ_CLI},
        ),
    )
    request = ReadRequest(
        request_id="req:incomplete", case_id="case-1", device="CE", command="show test"
    )
    serialized = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    session = GatekeepingReadGateway(
        adapter,
        case_id=case.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial((ReadPermissionPolicy({READ_CLI})).check, case.task),
        cli_policy=Policy(),
        raw_outputs=archive,
    )
    assert session.reserve_request(request.request_id, serialized) == (True, None)
    result = await session.read(request)
    assert result.status is ObservationStatus.FAILED
    assert result.error_code == "RECONCILE_REQUIRED"
    assert result.executor is None
    assert adapter.calls == 0


async def test_receipt_commit_failure_preserves_capture_without_repeat_dispatch(
    tmp_path, monkeypatch
):
    archive = RawOutputStore(tmp_path / "raw", "case-1")
    adapter = Adapter(archive, b"output")
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="test",
            goal=DiagnosisGoal.single_symptom("test"),
            readable_devices=frozenset({"CE"}),
            allowed_operations={READ_CLI},
        ),
    )
    request = ReadRequest(
        request_id="req:receipt", case_id="case-1", device="CE", command="show test"
    )

    def new_session():
        return GatekeepingReadGateway(
            adapter,
            case_id=case.case_id,
            observations=InMemoryObservationStore(),
            authorize=partial((ReadPermissionPolicy({READ_CLI})).check, case.task),
            cli_policy=Policy(),
            raw_outputs=archive,
        )

    def fail(*_):
        raise RawOutputError("REQUEST_STORE_UNAVAILABLE")

    session = new_session()
    monkeypatch.setattr(session, "complete_request", fail)
    observation = await session.read(request)
    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "RECONCILE_REQUIRED"
    assert observation.raw_output_refs
    assert await session.read(request) == observation
    assert (await new_session().read(request)).error_code == "RECONCILE_REQUIRED"
    assert adapter.calls == 1


@pytest.mark.parametrize("change", ["revoked", "actor", "corrupt", "identity"])
async def test_persistent_replay_rechecks_authority_and_capture(tmp_path, change):
    import sqlite3

    from anthill.contracts.errors import PermissionDenied

    archive = RawOutputStore(tmp_path / "raw", "case")
    adapter = Adapter(archive, b"private")

    def authorize(request):
        if revoked:
            raise PermissionDenied("revoked")

    def session(actor="first"):
        return GatekeepingReadGateway(
            adapter,
            case_id="case",
            authorize=authorize,
            initiator=actor,
            raw_outputs=archive,
            observations=InMemoryObservationStore(),
            cli_policy=Policy(),
        )

    revoked = False
    request = ReadRequest(case_id="case", request_id="id", device="CE", command="show version")
    original = await session().read(request)
    revoked = change == "revoked"
    if change == "corrupt":
        [blob] = tmp_path.rglob(original.raw_output_refs[0].digest)
        blob.write_bytes(b"changed")
    if change == "identity":
        with sqlite3.connect(archive.case_directory() / "requests.sqlite3") as db:
            db.execute("UPDATE requests SET observation=json_set(observation,'$.device','other')")
    replay = await session("second" if change == "actor" else "first").read(request)
    assert replay.status == ("PERMISSION_DENIED" if change in ("revoked", "actor") else "FAILED")
    assert not replay.raw_output_refs and not replay.executor
    assert adapter.calls == 1
