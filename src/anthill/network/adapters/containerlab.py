r"""Containerlab 只读网关适配器（实现 `ReadGateway` 协议）。

适配器把一次 ``ReadRequest`` 变成一条有界的容器内 FRR 查询：

```text
ReadRequest
  -> 校验设备属于已发现实验清单
  -> 编译白名单 FRR 命令（固定 argv）
  -> docker inspect 核对实验标签 / 节点标签 / 运行状态 -> 容器 ID
  -> docker --host <endpoint> exec <容器 ID> vtysh ...
  -> 归档原始字节 -> 可选解析 -> ObservationRecord
```

**不变量**

1. **只连接已部署实验**：不部署、不重建、不销毁任何拓扑；容器不存在或未运行时
   只记录执行失败，不尝试修复。
2. **设备来自运行时发现**：设备必须出现在 ``docker ps`` 的 Containerlab 标签清单中，
   适配器不使用硬编码容器名。
3. **执行状态与语义事实解耦（INV-04）**：超时、连接失败和命令失败是执行层结果；
   回显不可识别是解析结果，绝不表示“没有该路由”或“邻居不存在”。
4. **回显不做补全**：成功回显交由 :mod:`anthill.network.frr` 归一化为能力载荷；
   无法确认作用域时记录解析失败，而不是返回空集合冒充“无数据”。
5. **版本标签来自接入快照**：成功载荷会并入接入时固定的
   ``config_epoch`` / ``state_epoch``（见 `LabSnapshot`），使同一 Case 内的证据
   可通过 L2 适用性检查；这两个标签是接入标识，不是从设备读出的配置版本。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import (
    ArchiveStatus,
    NormalizationStatus,
    OutputStream,
    RawOutputRef,
)
from anthill.evidence.observations import ObservationRecord
from anthill.network.cli_policy import (
    DEFAULT_CLI_SAFETY_POLICY,
    FRR_PLATFORM,
    CommandSafetyPolicy,
)
from anthill.network.containerlab import (
    Capture,
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    LabSnapshot,
    is_frr_image,
)
from anthill.network.frr import (
    FrrCommand,
    PeerNotFound,
    RouteViewUnsupported,
    compile_read,
    parse_read,
    salvage_truncated_read,
)
from anthill.network.raw_outputs import RawOutputError, RawOutputStore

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
        *,
        raw_outputs: RawOutputStore | None = None,
        raw_only_operations: frozenset[str] = frozenset(),
        cli_policy: CommandSafetyPolicy | None = None,
    ) -> None:
        self.topology = topology
        self.transport = transport
        self.snapshot = snapshot
        self.raw_outputs = raw_outputs
        self.raw_only_operations = raw_only_operations
        self._cli_policy = cli_policy or DEFAULT_CLI_SAFETY_POLICY

    @property
    def device_platforms(self) -> dict[str, str]:
        """Declared target platform per discovered topology device."""
        return {dev: FRR_PLATFORM for dev in self.topology.devices}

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
        if request.operation == READ_CLI:
            return await self._read_cli(request, device)
        command = compile_read(request)
        started = datetime.now(UTC)
        query_dispatched = False
        try:
            node = await self._verified_node(device)
            query_dispatched = True
            capture = await self.transport.exec_read_only(node.container_id, command.argv())
        except _AdapterFailure as failure:
            return self._record(
                request, failure.status, failure.error_code, failure.payload,
                started_at=started, query_dispatched=query_dispatched,
            )
        except TimeoutError:
            return self._record(
                request, ObservationStatus.TIMED_OUT, "TIMEOUT", {},
                started_at=started, query_dispatched=query_dispatched,
            )

        status = {
            "SUCCESS": ObservationStatus.SUCCEEDED,
            "TIMEOUT": ObservationStatus.TIMED_OUT,
        }.get(capture.status, ObservationStatus.FAILED)
        if capture.status == "OUTPUT_TRUNCATED" and capture.exit_code == 0:
            status = ObservationStatus.SUCCEEDED
        error = None if capture.status == "SUCCESS" else (
            "COMMAND_TIMEOUT" if capture.status == "TIMEOUT" else capture.status
        )

        if capture.truncated and status == ObservationStatus.SUCCEEDED:
            status = ObservationStatus.FAILED
            error = error or "OUTPUT_TRUNCATED"
        refs: tuple[RawOutputRef, ...] = ()
        archive_status: ArchiveStatus = "UNAVAILABLE"
        archive_error = None
        normalization: NormalizationStatus = "NOT_ATTEMPTED"
        normalization_error = None
        payload = (
            {"command": command.command}
            if capture.status not in {"SUCCESS", "OUTPUT_TRUNCATED"} else {}
        )
        if self.snapshot is not None:
            payload.update(self.snapshot.stamp())
        try:
            refs = self._archive(capture)
        except RawOutputError as exc:
            archive_status, archive_error = "FAILED", str(exc)
        else:
            if refs and self.raw_outputs is not None:
                archive_status = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"
            if capture.status in {"SUCCESS", "OUTPUT_TRUNCATED"}:
                parsed, normalization, normalization_error = self._normalize(
                    command, capture, raw_only=request.operation in self.raw_only_operations,
                )
                payload = parsed | payload

        return self._record(
            request, status, error, payload, truncated=capture.truncated,
            query_dispatched=True, started_at=started, exit_code=capture.exit_code,
            raw_archive_status=archive_status, raw_archive_error=archive_error,
            raw_output_refs=refs, normalization_status=normalization,
            normalization_error=normalization_error,
        )

    async def _read_cli(self, request: ReadRequest, device: str) -> ObservationRecord:
        """Execute an admitted general-purpose FRR CLI read without a business Parser."""
        if set(request.args.keys()) != {"command"} or not isinstance(
            request.args.get("command"), str
        ):
            raise ContractViolation("READ_CLI requires only a string 'command' argument")
        decision = self._cli_policy.admit(
            platform=FRR_PLATFORM, command=request.args["command"]
        )
        if not decision.admitted or decision.argv is None:
            raise PermissionDenied(f"{decision.reason_code}: {decision.reason}")

        started = datetime.now(UTC)
        query_dispatched = False
        try:
            node = await self._verified_node(device)
            query_dispatched = True
            capture = await self.transport.exec_read_only(
                node.container_id,
                decision.argv,
                allowed_argv_prefixes=(("vtysh", "-c"), ("vtysh", "-d")),
            )
        except _AdapterFailure as failure:
            return self._record(
                request, failure.status, failure.error_code, failure.payload,
                started_at=started, query_dispatched=query_dispatched,
            )
        except TimeoutError:
            return self._record(
                request, ObservationStatus.TIMED_OUT, "TIMEOUT", {},
                started_at=started, query_dispatched=query_dispatched,
            )

        status = {
            "SUCCESS": ObservationStatus.SUCCEEDED,
            "TIMEOUT": ObservationStatus.TIMED_OUT,
        }.get(capture.status, ObservationStatus.FAILED)
        if capture.status == "OUTPUT_TRUNCATED" and capture.exit_code == 0:
            status = ObservationStatus.SUCCEEDED
        error = None if capture.status == "SUCCESS" else (
            "COMMAND_TIMEOUT" if capture.status == "TIMEOUT" else capture.status
        )

        if capture.truncated and status == ObservationStatus.SUCCEEDED:
            status = ObservationStatus.FAILED
            error = error or "OUTPUT_TRUNCATED"
        refs: tuple[RawOutputRef, ...] = ()
        archive_status: ArchiveStatus = "UNAVAILABLE"
        archive_error = None
        payload: dict = {
            "requested_command": decision.requested_command,
            "executed_command": decision.normalized_command,
            "command_family": decision.command_family,
            "platform": decision.platform,
            "platform_version": None,
            "execution_mode": "vtysh",
            "output_format": decision.output_format,
            "safety_policy_version": decision.policy_version,
            "admission_decision": "ADMITTED",
        }
        if self.snapshot is not None:
            payload.update(self.snapshot.stamp())
        try:
            refs = self._archive(capture)
        except RawOutputError as exc:
            archive_status, archive_error = "FAILED", str(exc)
        else:
            if refs and self.raw_outputs is not None:
                archive_status = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"

        return self._record(
            request, status, error, payload, truncated=capture.truncated,
            query_dispatched=True, started_at=started, exit_code=capture.exit_code,
            raw_archive_status=archive_status, raw_archive_error=archive_error,
            raw_output_refs=refs, normalization_status="UNSUPPORTED",
            normalization_error="RAW_CLI_UNPARSED",
        )

    def _archive(self, capture: Capture) -> tuple[RawOutputRef, ...]:
        if self.raw_outputs is None or not capture.streams_observed:
            return ()
        streams: tuple[tuple[OutputStream, bytes, bool], ...] = (
            ("stdout", capture.stdout, capture.stdout_truncated),
            ("stderr", capture.stderr, capture.stderr_truncated),
        )
        unknown_truncation = capture.truncated and not (
            capture.stdout_truncated or capture.stderr_truncated
        )
        return tuple(
            RawOutputRef(
                stream=stream, digest=self.raw_outputs.put(data), captured_bytes=len(data),
                capture_complete=(
                    None if unknown_truncation else capture.streams_completed and not truncated
                ),
                truncated=truncated,
            )
            for stream, data, truncated in streams
            if data or (capture.streams_completed and not unknown_truncation) or truncated
        )

    @staticmethod
    def _normalize(
        command: FrrCommand, capture: Capture, *, raw_only: bool,
    ) -> tuple[dict, NormalizationStatus, str | None]:
        if raw_only:
            return {}, "UNSUPPORTED", "PARSER_UNAVAILABLE"
        try:
            if capture.truncated:
                salvaged = salvage_truncated_read(command, capture.stdout)
                if salvaged is None:
                    return {}, "FAILED", "OUTPUT_TRUNCATED"
                return salvaged, "PARTIAL", None
            return parse_read(command, capture.stdout), "READY", None
        except PeerNotFound:
            return {}, "FAILED", "PEER_NOT_FOUND"
        except RouteViewUnsupported as exc:
            # 设备/配置无法提供该视图（如 inbound soft-reconfiguration 未开启）：这是
            # “能力/视图不可用”，绝不是“没有路由”。归为 UNSUPPORTED，解释器把它映射
            # 成 EvidenceReadStatus.UNSUPPORTED，上游据此区分“查了但没有”与“根本查不了”。
            return {}, "UNSUPPORTED", exc.reason
        except (ValueError, KeyError, TypeError):
            return {}, "FAILED", "DEVICE_OUTPUT_UNRECOGNISED"
        except Exception:
            # Parser failures retain the raw source without copying its content into logs.
            return {}, "FAILED", "PARSER_FAILED"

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
        exit_code: int | None = None,
        raw_archive_status: ArchiveStatus = "UNAVAILABLE",
        raw_archive_error: str | None = None,
        raw_output_refs: tuple[RawOutputRef, ...] = (),
        normalization_status: NormalizationStatus = "NOT_ATTEMPTED",
        normalization_error: str | None = None,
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
            exit_code=exit_code,
            raw_archive_status=raw_archive_status,
            raw_archive_error=raw_archive_error,
            raw_output_refs=raw_output_refs,
            normalization_status=normalization_status,
            normalization_error=normalization_error,
        )


def _excerpt(raw: bytes) -> str:
    r"""截取用于诊断的原始输出片段（不进入能力载荷）。"""
    return raw[:_EXCERPT_BYTES].decode("utf-8", errors="replace")
