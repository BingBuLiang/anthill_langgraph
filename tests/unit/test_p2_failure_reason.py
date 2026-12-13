"""Read failures keep their structured reason and yield no evidence."""

from datetime import UTC, datetime

import pytest

from anthill.evidence.status import (
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.evidence.records import EvaluationContext
from anthill.network.reads import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry

NOW = datetime(2026, 11, 22, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")
CONTEXT = EvaluationContext(config_epoch="C1", state_epoch="S1", semantic_model_version="route-v1")


# --------------------------------------------------------------------------- #
# 1. 解释层：非 SUCCEEDED 观测把 error_code 上浮到 InterpretationResult
# --------------------------------------------------------------------------- #


def _registry() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="parser",
                semantic_model_version="route-v1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


def _request(*, request_id: str = "req") -> ReadRequest:
    return ReadRequest(
        request_id=request_id,
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": PREFIX},
    )


def _failing_observation(
    *, status: ObservationStatus, error_code: str | None
) -> ObservationRecord:
    request = _request()
    return ObservationRecord(
        observation_id="obs:fail",
        request_id=request.request_id,
        case_id=request.case_id,
        device=request.device,
        operation=request.operation,
        status=status,
        collected_at=NOW,
        payload={},
        error_code=error_code,
        request=request,
        truncated=(error_code == "OUTPUT_TRUNCATED"),
    )


@pytest.mark.parametrize(
    ("status", "error_code", "expected_read_status"),
    [
        (ObservationStatus.FAILED, "OUTPUT_TRUNCATED", EvidenceReadStatus.ERROR),
        (ObservationStatus.TIMED_OUT, "TIMEOUT", EvidenceReadStatus.ERROR),
        (ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED", EvidenceReadStatus.BLOCKED),
        (ObservationStatus.UNSUPPORTED, "OPERATION_UNSUPPORTED", EvidenceReadStatus.UNSUPPORTED),
    ],
)
def test_error_code_rises_into_interpretation_result(
    status, error_code, expected_read_status
) -> None:
    """取证的物理失败带着原始 error_code 上浮，不折叠成“没细节的取证状态”。"""
    request = _request()
    observation = _failing_observation(status=status, error_code=error_code)

    result = ObservationInterpreter(_registry()).interpret_result(request, observation)

    assert result.status is expected_read_status
    assert result.error_code == error_code
    assert result.records == ()


def test_succeeded_observation_has_no_error_code_and_parses() -> None:
    """成功观测的 `error_code` 为 `None`，正常走解析路径。"""
    request = _request()
    observation = _failing_observation(
        status=ObservationStatus.SUCCEEDED,
        error_code=None,
    ).model_copy(
        update={
            "payload": {
                "scope": {"device": "CE", "prefix": PREFIX, **READ_SCOPE.model_dump()},
                "routes": [{"prefix": PREFIX}],
                "completeness": "COMPLETE",
                "config_epoch": "C1",
                "state_epoch": "S1",
            }
        }
    )

    result = ObservationInterpreter(_registry()).interpret_result(request, observation)

    assert result.error_code is None
    assert result.records != ()
