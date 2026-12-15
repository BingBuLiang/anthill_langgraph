"""Read failures keep their structured reason and yield no evidence."""

from datetime import UTC, datetime

import pytest

from anthill.evidence.observations import ObservationRecord, ObservationStatus
from anthill.network.reads import ReadRequest

NOW = datetime(2026, 11, 22, tzinfo=UTC)
from anthill.network.tools import read_feedback


def _request():
    return ReadRequest(request_id="req", case_id="case", device="CE", command="show version")


def _failing_observation(*, status: ObservationStatus, error_code: str | None) -> ObservationRecord:
    request = _request()
    return ObservationRecord(
        observation_id="obs:fail",
        request_id=request.request_id,
        case_id=request.case_id,
        device=request.device,
        operation="READ_CLI",
        status=status,
        collected_at=NOW,
        payload={},
        error_code=error_code,
        request=request,
        truncated=(error_code == "OUTPUT_TRUNCATED"),
    )


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        (ObservationStatus.FAILED, "OUTPUT_TRUNCATED"),
        (ObservationStatus.TIMED_OUT, "TIMEOUT"),
        (ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED"),
        (ObservationStatus.UNSUPPORTED, "OPERATION_UNSUPPORTED"),
    ],
)
def test_error_code_in_network_feedback(status, error_code) -> None:
    """取证的物理失败带着原始 error_code 上浮，不折叠成“没细节的取证状态”。"""
    request = _request()
    observation = _failing_observation(status=status, error_code=error_code)

    result = read_feedback(observation, request)

    assert result.status is status
    assert result.error_code == error_code
    assert not observation.usable_stdout


def test_succeeded_observation_has_no_error_code():
    observation = _failing_observation(status=ObservationStatus.SUCCEEDED, error_code=None)
    assert read_feedback(observation, _request()).error_code is None
