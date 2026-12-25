from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import AwareDatetime

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import (
    ObservationOrigin,
    ObservationStatus,
    RawOutputRef,
    captured_line_count,
)
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.network.acquisition import AcquisitionResult, classify_origin, normalize_cli_status
from anthill.network.errors import cli_output_status
from anthill.network.reads import ReadRequest


class FakeResponse(StrictModel):
    r"""用于模拟网络测试夹具（Fixture）的预设响应模型。

    Attributes:
        status: 模拟的采集状态，默认为 `SUCCEEDED`。
        collected_at: 模拟的采集时间戳；若为 `None` 则在读取时采用系统当前 UTC 时间。
        error_code: 模拟的错误码。
    """

    stdout: str | None = None
    executed_command: str | None = None
    config_epoch: str | None = None
    state_epoch: str | None = None
    source: str | None = None
    platform: str | None = None
    command_family: str | None = None
    cli_status: str | None = None
    query_warning: str | None = None
    http_status: int | None = None
    http_body_capture: dict | None = None
    source_command: str | None = None
    capture_projection: dict | None = None
    status: ObservationStatus = ObservationStatus.SUCCEEDED
    collected_at: AwareDatetime | None = None
    error_code: str | None = None
    truncated: bool = False


class FakeReadGateway:
    """Replay device/command fixtures and record physical calls."""

    def __init__(
        self,
        responses: Mapping[tuple[str, str], dict | FakeResponse],
        *,
        raw_outputs: RawOutputStore | None = None,
        request_responses: Mapping[tuple[str, str], FakeResponse] | None = None,
    ) -> None:
        self.raw_outputs = raw_outputs
        self._responses = deepcopy(dict(responses))
        self._request_responses = deepcopy(dict(request_responses or {}))
        self._seen_requests: set[str] = set()
        self.calls: list[ReadRequest] = []

    async def read(self, request: ReadRequest) -> AcquisitionResult:
        r"""异步重放测试夹具，构造并返回一个模拟的 `ObservationRecord`。

        Args:
            request: 待执行的只读请求。

        Returns:
            根据配置夹具生成的模拟观测记录。
        """
        self.calls.append(request.model_copy(deep=True))
        response = self._request_responses.get((request.command, request.request_id))
        if response is None:
            fixture = self._responses.get((request.device, request.command))
            if fixture is None:
                response = FakeResponse(
                    status=ObservationStatus.UNSUPPORTED, error_code="NO_FIXTURE"
                )
            else:
                response = (
                    fixture if isinstance(fixture, FakeResponse) else FakeResponse(**fixture)
                )

        observation_id = f"obs:{request.request_id}"
        if request.request_id in self._seen_requests:
            observation_id = f"obs:retry:{uuid4()}"
        self._seen_requests.add(request.request_id)
        collected_at = response.collected_at or datetime.now(UTC)
        command = response.executed_command or request.command
        origin = classify_origin(response.source, command, response.command_family)
        if command != request.command:
            return AcquisitionResult(
                acquisition_id=observation_id, request_id=request.request_id,
                status=ObservationStatus.FAILED, collected_at=collected_at,
                origin=ObservationOrigin.UNKNOWN, error="RESPONSE_REQUEST_MISMATCH", dispatched=True,
            )
        refs = ()
        cli_status = response.cli_status
        if (stdout := response.stdout) is not None:
            cli_status = cli_output_status(request.command, stdout)
            if self.raw_outputs is not None:
                data = stdout.encode()
                refs = (
                    RawOutputRef(
                        stream="stdout",
                        digest=self.raw_outputs.put(data),
                        index_digest=self.raw_outputs.index_digest(data),
                        captured_bytes=len(data),
                        total_lines=captured_line_count(data),
                        truncated=response.truncated,
                        capture_complete=not response.truncated,
                    ),
                )
        if response.truncated and response.status is ObservationStatus.SUCCEEDED:
            status, error = ObservationStatus.FAILED, response.error_code or "OUTPUT_TRUNCATED"
        else:
            status, error = normalize_cli_status(response.status, cli_status, response.error_code)
        if status is not ObservationStatus.SUCCEEDED:
            origin = ObservationOrigin.UNKNOWN
        return AcquisitionResult(
            acquisition_id=observation_id, request_id=request.request_id,
            status=status,
            collected_at=collected_at,
            origin=origin,
            outputs=refs,
            error=error,
            truncated=response.truncated,
            dispatched=True,
            cli_status=cli_status,
            http_status=response.http_status,
            http_body_capture=response.http_body_capture,
        )
