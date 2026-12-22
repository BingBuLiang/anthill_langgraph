"""Independent assessment is not authority to borrow someone else's prior raw delivery."""

from datetime import UTC, datetime

from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire

from anthill.case.records import CaseStatus
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest


async def test_archive_rejects_different_executed_command(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    n = 0
    submitted = []
    observation_id = "O1"

    def respond(ctx):
        nonlocal n
        n += 1
        if n == 1:
            # Trusted adapter produced a broader fixture capture than its requested
            # CLI command. The raw archive may be retained for audit, not disclosed.
            raw = b"Other entries outside the requested CLI command.\n"
            digest = store.raw_outputs(CASE).put(raw)
            request = ReadRequest(
                case_id=CASE,
                request_id="fixture-read",
                device="EXAMPLE",
                command="show ip route 192.0.2.0/24",
            )
            with store.transaction() as tx:
                tx.append_observation(
                    ObservationRecord(
                        case_id=CASE,
                        request_id=request.request_id,
                        observation_id=observation_id,
                        device=request.device,
                        operation="READ_CLI",
                        status="SUCCEEDED",
                        request=request,
                        collected_at=datetime.now(UTC),
                        raw_archive_status="AVAILABLE",
                        raw_output_refs=(
                            RawOutputRef(
                                stream="stdout",
                                digest=digest,
                                captured_bytes=len(raw),
                                capture_complete=True,
                            ),
                        ),
                        payload={"executed_command":"show ip route", "config_epoch":"cfg", "state_epoch":"state"},
                    )
                )
            return [("read_observation", {"purpose": "Verify output.", "observation": observation_id})]
        if n == 2:
            [rejected] = feedback_from_wire(ctx, submitted[-1])
            assert rejected["outcome"] == "REJECTED"
            assert rejected["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"
            assert rejected["guidance"] and "result" not in rejected
        return [WAIT]

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({"READ_CLI"}),
        ),
    )
    assert result.status == CaseStatus.STOPPED
    assert len(wires) >= 2 and "Other entries outside" not in str(submitted)
    with store.transaction(write=False) as tx:
        assert tx.observation(CASE, observation_id) and not tx.spans(CASE)
