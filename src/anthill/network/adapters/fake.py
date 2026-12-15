from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import ObservationRecord, ObservationStatus, RawOutputRef
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.network.errors import cli_output_status
from anthill.network.reads import READ_CLI, ReadRequest


class FakeResponse(StrictModel):
    r"""用于模拟网络测试夹具（Fixture）的预设响应模型。

    Attributes:
        payload: 模拟的原始回显或规范化响应字典。
        status: 模拟的采集状态，默认为 `SUCCEEDED`。
        collected_at: 模拟的采集时间戳；若为 `None` 则在读取时采用系统当前 UTC 时间。
        error_code: 模拟的错误码。
    """

    payload: dict = Field(default_factory=dict)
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

    async def read(self, request: ReadRequest) -> ObservationRecord:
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
                    fixture if isinstance(fixture, FakeResponse) else FakeResponse(payload=fixture)
                )

        observation_id = f"obs:{request.request_id}"
        if request.request_id in self._seen_requests:
            observation_id = f"obs:retry:{uuid4()}"
        self._seen_requests.add(request.request_id)
        collected_at = response.collected_at or datetime.now(UTC)
        payload = {"executed_command": request.command, **deepcopy(response.payload)}
        refs = ()
        archive = "UNAVAILABLE"
        if (stdout := payload.pop("stdout", None)) is not None:
            payload["cli_status"] = cli_output_status(request.command, stdout)
            if self.raw_outputs is not None:
                data = stdout.encode()
                archive = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"
                refs = (
                    RawOutputRef(
                        stream="stdout",
                        digest=self.raw_outputs.put(data),
                        captured_bytes=len(data),
                        truncated=response.truncated,
                        capture_complete=not response.truncated,
                    ),
                )
        return ObservationRecord(
            observation_id=observation_id,
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=READ_CLI,
            status=response.status,
            collected_at=collected_at,
            collection_started_at=response.collected_at,
            collection_ended_at=response.collected_at,
            payload=payload,
            raw_output_refs=refs,
            raw_archive_status=archive,
            error_code=response.error_code,
            truncated=response.truncated,
            request=request.model_copy(deep=True),
        )
