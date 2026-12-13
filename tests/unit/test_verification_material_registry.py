from datetime import UTC, datetime

import pytest

from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.evidence.capture import capture_is_exact, capture_within_projection
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize(
    "capture, prefix, allowed",
    [
        ("PEER_VIEW", "10.10.10.0/24", False),
        ("TABLE", "10.10.10.0/24", False),
        ("PREFIX_AND_MORE_SPECIFICS", "10.10.10.0/24", False),
        ("PREFIX_AND_MORE_SPECIFICS", "10.10.10.1/32", True),
    ],
)
def test_physical_route_capture_must_not_exceed_exact_prefix_grant(
    tmp_path, capture, prefix, allowed
):
    case = CaseRecord(
        case_id="case:test",
        task=TaskContract(
            question="route",
            goal=DiagnosisGoal.single_symptom("missing"),
            readable_devices={"CE"},
            allowed_operations={"READ_BGP_ROUTE"},
        ),
    )
    store = SQLiteDomainStore(tmp_path / "case.sqlite")
    data = b"peer view contains routes\n"
    digest = store.raw_outputs(case.case_id).put(data)
    request = ReadRequest(
        case_id=case.case_id,
        request_id="r1",
        task_ref="r:fixture",
        device="CE",
        operation="READ_BGP_ROUTE",
        scope=ReadScope(
            vrf="default",
            afi_safi="ipv4",
            table="adj_rib_in_post_policy" if capture == "PEER_VIEW" else "loc_rib",
        ),
        args=(
            {"prefix": prefix, "semantics": "exact_prefix", "peer": "192.0.2.6"}
            if capture == "PEER_VIEW"
            else {"prefix": prefix, "semantics": "exact_prefix"}
        ),
    )
    observation = ObservationRecord(
        case_id=case.case_id,
        observation_id="obs:1",
        request_id="r1",
        device="CE",
        operation=request.operation,
        request=request,
        collected_at=datetime.now(UTC),
        status="SUCCEEDED",
        raw_archive_status="AVAILABLE",
        task_ref="r:fixture",
        payload={
            "capture_scope": {
                "view": request.scope.table,
                "vrf": "default",
                "afi_safi": "ipv4",
                "peer": "192.0.2.6" if capture == "PEER_VIEW" else None,
                "capture": capture,
                "capture_prefix": prefix if capture == "PREFIX_AND_MORE_SPECIFICS" else None,
                "requested_prefix": prefix,
                "requested_semantics": "exact_prefix",
            }
        },
        raw_output_refs=(RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data)),),
    )
    assert capture_is_exact(observation) is allowed
    assert capture_within_projection(observation) is allowed
    if allowed:
        for replacement in (
            {},
            {**observation.payload["capture_scope"], "capture_prefix": "10.10.10.2/32"},
            {**observation.payload["capture_scope"], "vrf": "other"},
            {**observation.payload["capture_scope"], "peer": "192.0.2.6"},
            {**observation.payload["capture_scope"], "requested_semantics": "full_table"},
        ):
            assert not capture_is_exact(
                observation.model_copy(
                    update={
                        "payload": {"capture_scope": replacement},
                    }
                )
            )
    assert not capture_is_exact(
        observation.model_copy(
            update={
                "request": request.model_copy(update={"args": {"prefix": "10.20.20.0/24"}}),
            }
        )
    )
