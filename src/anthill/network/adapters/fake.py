from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.evidence.status import ObservationStatus
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord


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


class FakeReadGateway:
    r"""基于内存测试夹具的模拟网络只读网关适配器（实现 `ReadGateway` 协议）。

    用于单元测试与回归测试环境中无真实网络连接时的测试驱动。
    支持按 `(device, operation)` 匹配基础夹具，以及按 `(operation, request_id)`
    覆盖特定请求的模拟响应，以验证重试、多次读取和谱系分化行为。

    **不变量**

    1. **记录调用历史**：每次读取请求的深拷贝都会存入 `self.calls` 供断言验证。
    2. **请求幂等与重试观测区分**：
       同一 `request_id` 的初次调用生成 `obs:{request_id}`；
       若同一 `request_id` 再次调用（重试），则生成带随机 UUID 的唯一 `obs:retry:{uuid}`
       以模拟不同的物理观测记录。
    """

    def __init__(
        self,
        responses: Mapping[tuple[str, str], dict | FakeResponse],
        *,
        request_responses: Mapping[tuple[str, str], FakeResponse] | None = None,
    ) -> None:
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
        response = self._request_responses.get((request.operation, request.request_id))
        if response is None:
            fixture = self._responses.get((request.device, request.operation), {})
            response = (
                fixture if isinstance(fixture, FakeResponse) else FakeResponse(payload=fixture)
            )

        observation_id = f"obs:{request.request_id}"
        if request.request_id in self._seen_requests:
            observation_id = f"obs:retry:{uuid4()}"
        self._seen_requests.add(request.request_id)
        collected_at = response.collected_at or datetime.now(UTC)
        return ObservationRecord(
            observation_id=observation_id,
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=response.status,
            collected_at=collected_at,
            collection_started_at=response.collected_at,
            collection_ended_at=response.collected_at,
            payload=deepcopy(response.payload),
            error_code=response.error_code,
            request=request.model_copy(deep=True),
        )
