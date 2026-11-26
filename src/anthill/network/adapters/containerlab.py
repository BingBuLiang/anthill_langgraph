r"""Containerlab 只读网关适配器（实现 `ReadGateway` 协议）。

适配器把一次 ``ReadRequest`` 变成一条有界的容器内 FRR 查询：

```text
ReadRequest
  -> 校验设备属于已发现实验清单
  -> 编译白名单 FRR 命令（固定 argv）
  -> docker inspect 核对实验标签 / 节点标签 / 运行状态 -> 容器 ID
  -> docker --host <endpoint> exec <容器 ID> vtysh ...
  -> 解析回显 -> ObservationRecord
```

**不变量**

1. **只连接已部署实验**：不部署、不重建、不销毁任何拓扑；容器不存在或未运行时
   只记录执行失败，不尝试修复。
2. **设备来自运行时发现**：设备必须出现在 ``docker ps`` 的 Containerlab 标签清单中，
   适配器不使用硬编码容器名。
3. **执行状态与语义事实解耦（INV-04）**：超时、连接失败、命令失败、回显不可识别
   都是执行层结果，绝不表示“没有该路由”或“邻居不存在”。
4. **回显不做补全**：成功回显交由 :mod:`anthill.network.frr` 归一化为能力载荷；
   无法确认作用域时记录失败，而不是返回空集合冒充“无数据”。
5. **版本标签来自接入快照**：成功载荷会并入接入时固定的
   ``config_epoch`` / ``state_epoch``（见 `LabSnapshot`），使同一 Case 内的证据
   可通过 L2 适用性检查；这两个标签是接入标识，不是从设备读出的配置版本。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import UnsupportedCapability
from anthill.contracts.network import ReadRequest
from anthill.evidence.observations import ObservationRecord
from anthill.network.containerlab import (
    Capture,
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    LabSnapshot,
    is_frr_image,
)
from anthill.network.frr import FrrCommand, compile_read, parse_read, salvage_truncated_read

_EXCERPT_BYTES = 4096


class _AdapterFailure(Exception):
    r"""适配器内部的执行失败，用于在生成观测记录前携带状态与错误码。"""

    def __init__(
        self, status: ObservationStatus, error_code: str, payload: dict | None = None
    ) -> None:
        self.status = status
        self.error_code = error_code
        self.payload = payload or {}
        super().__init__(error_code)


class ContainerlabReadGateway:
    r"""通过 Docker Engine 在已部署 Containerlab 容器内执行只读 FRR 查询。

    Attributes:
        topology: 运行时发现的实验节点清单。
        transport: 固定 argv、带超时的 Docker CLI 传输层。
        snapshot: 接入时固定的观测快照标签；``None`` 表示不给回显补充 epoch
            （此时证据因版本未知，无法通过 L2/L3 的适用性检查）。
    """

    def __init__(
        self,
        topology: ContainerlabTopology,
        transport: DockerExecTransport,
        snapshot: LabSnapshot | None = None,
    ) -> None:
        self.topology = topology
        self.transport = transport
        self.snapshot = snapshot

    @property
    def identity(self) -> str:
        r"""适配器身份字符串（P2-2 谱系的 `executor` 归属）。

        由可信网关读取并写入每次观测的 `executor` 字段；它只说明“这次回显由哪个
        适配器实际执行”，不携带任何凭据。
        """
        return f"containerlab:{self.topology.lab_name}"

    async def read(self, request: ReadRequest) -> ObservationRecord:
        r"""执行一次只读查询并返回观测记录。

        Args:
            request: 只读请求；``device`` 必须属于当前实验清单。

        Returns:
            观测记录；执行失败时状态与 ``error_code`` 描述物理原因。

        Raises:
            UnsupportedCapability: 设备不在实验清单中，或操作没有可用 FRR 模板。
            ContractViolation: 请求参数无法构成白名单内的命令。
        """
        device = request.device.upper()
        if device not in self.topology.devices:
            raise UnsupportedCapability(
                f"{request.device} is outside Containerlab topology {self.topology.lab_name}"
            )
        command = compile_read(request)
        started = datetime.now(UTC)
        query_dispatched = False
        truncated = False
        try:
            node = await self._verified_node(device)
            query_dispatched = True
            capture = await self.transport.exec_read_only(node.container_id, command.argv())
            truncated = capture.truncated
            payload, truncated = self._payload(command, capture)
        except _AdapterFailure as failure:
            return self._record(
                request, failure.status, failure.error_code, failure.payload,
                truncated=truncated or failure.error_code == "OUTPUT_TRUNCATED", started_at=started,
                query_dispatched=query_dispatched,
            )
        except TimeoutError:
            # 传输层内部已把超时归一化；此处只防御未归一的实现。
            return self._record(
                request, ObservationStatus.TIMED_OUT, "TIMEOUT", {}, started_at=started,
                query_dispatched=query_dispatched,
            )
        if self.snapshot is not None:
            payload = payload | self.snapshot.stamp()
        return self._record(
            request,
            ObservationStatus.SUCCEEDED,
            None,
            payload,
            truncated=truncated,
            started_at=started,
            query_dispatched=query_dispatched,
        )

    # ------------------------------------------------------------------ steps

    async def _verified_node(self, device: str):
        r"""在执行命令前核对容器身份、运行状态与镜像。"""
        container_name = self.topology.name_for(device)
        capture = await self.transport.inspect(container_name)
        if capture.status == "TIMEOUT":
            raise _AdapterFailure(
                ObservationStatus.TIMED_OUT,
                "INSPECT_TIMEOUT",
                {"container": container_name},
            )
        if capture.status == "CONNECTION_FAILED":
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                "CONNECTION_FAILED",
                {"container": container_name, "stderr": _excerpt(capture.stderr)},
            )
        if capture.status != "SUCCESS":
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                f"INSPECT_{capture.status}",
                {"container": container_name, "stderr": _excerpt(capture.stderr)},
            )
        try:
            node = self.topology.parse_inspect(device, capture.stdout)
        except LabConfigurationError as exc:
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                "IDENTITY_MISMATCH",
                {"container": container_name, "reason": str(exc)},
            ) from exc
        if node.state != "running":
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                "DEVICE_NOT_RUNNING",
                {"container": container_name, "state": node.state},
            )
        if not is_frr_image(node.image):
            raise _AdapterFailure(
                ObservationStatus.UNSUPPORTED,
                "UNSUPPORTED_PLATFORM",
                {"container": container_name, "image": node.image},
            )
        return node

    @staticmethod
    def _payload(command: FrrCommand, capture: Capture) -> tuple[dict, bool]:
        r"""把 Docker 执行结果转换为观测载荷。

        Returns:
            `(载荷, 是否截断)`。截断是**传输层事实**，与载荷声明的解析完整性
            （`completeness`）分开：截断后仍能打捞出完整目标条目时，载荷是
            `PARTIAL`，而这里的标记保留 `OUTPUT_TRUNCATED` 的诊断信息。

        Raises:
            _AdapterFailure: 执行失败、超时、越权，或截断且**无法安全打捞**时。
        """
        if capture.status == "TIMEOUT":
            raise _AdapterFailure(
                ObservationStatus.TIMED_OUT, "COMMAND_TIMEOUT", {"command": command.command}
            )
        if capture.status == "OUTPUT_TRUNCATED":
            # 截断不等于失败：先尝试从保留前缀里打捞“可证明完整”的单条记录。
            # 打捞结果是 PARTIAL，永远不足以证明“不存在”；打捞不出来就仍然失败，
            # 不用半截数据猜状态。
            salvaged = salvage_truncated_read(command, capture.stdout)
            if salvaged is None:
                raise _AdapterFailure(
                    ObservationStatus.FAILED,
                    "OUTPUT_TRUNCATED",
                    {"command": command.command, "stdout": _excerpt(capture.stdout)},
                )
            return salvaged, True
        if capture.status == "CONNECTION_FAILED":
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                "CONNECTION_FAILED",
                {"command": command.command, "stderr": _excerpt(capture.stderr)},
            )
        if capture.status != "SUCCESS":
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                capture.status,
                {
                    "command": command.command,
                    "exit_code": capture.exit_code,
                    "stderr": _excerpt(capture.stderr),
                },
            )
        try:
            return parse_read(command, capture.stdout), False
        except (ValueError, KeyError, TypeError) as exc:
            raise _AdapterFailure(
                ObservationStatus.FAILED,
                "DEVICE_OUTPUT_UNRECOGNISED",
                {
                    "command": command.command,
                    "reason": str(exc),
                    "stdout": _excerpt(capture.stdout),
                },
            ) from exc

    # ---------------------------------------------------------------- records

    @staticmethod
    def _record(
        request: ReadRequest,
        status: ObservationStatus,
        error_code: str | None,
        payload: dict,
        truncated: bool = False,
        query_dispatched: bool | None = None,
        *,
        started_at: datetime | None = None,
    ) -> ObservationRecord:
        ended = datetime.now(UTC)
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=status,
            collected_at=ended,
            collection_started_at=started_at,
            collection_ended_at=ended,
            payload=payload,
            error_code=error_code,
            request=request.model_copy(deep=True),
            truncated=truncated,
            query_dispatched=query_dispatched,
        )


def _excerpt(raw: bytes) -> str:
    r"""截取用于诊断的原始输出片段（不进入能力载荷）。"""
    return raw[:_EXCERPT_BYTES].decode("utf-8", errors="replace")
