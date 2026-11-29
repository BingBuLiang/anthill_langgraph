r"""已部署 Containerlab 实验的接入配置与网关装配。

**配置来源**

启动时按以下优先级读取：

1. 进程环境变量（``os.environ``，最高优先级）；
2. 仓库根目录的 ``.env``（与 ``.env.example`` 一一对应）。

支持的键：

======================================  ============================================
键                                      含义
======================================  ============================================
``ANTHILL_NETWORK_MODE``               固定为 ``containerlab``；其他值明确拒绝
``ANTHILL_CONTAINERLAB_NAME``          拓扑 YAML 顶层 ``name``，用于匹配 ``containerlab`` 标签
``ANTHILL_DOCKER_ENDPOINT``            ``unix://`` 绝对 socket 或 ``ssh://host``
``ANTHILL_DOCKER_ENGINE_ID``           可选；设置后先用 ``docker info`` 核对 Engine
``ANTHILL_DOCKER_CLI``                 可选；Docker CLI 绝对路径，未设置时使用 ``PATH``
======================================  ============================================

**职责边界**

- 只连接**已经部署并运行**的实验，不部署、不重建、不销毁拓扑；
- 本模块不执行任何写操作，也不修改 ``.env``；
- ``.env`` 由 ``python-dotenv`` 解析；进程环境变量始终覆盖文件值；
- ``connect()`` 会固定一个 `LabSnapshot`（部署标识 + 接入时刻），
  成功回显据此携带 ``config_epoch`` / ``state_epoch``，供 L2 适用性检查使用。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from dotenv import dotenv_values

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY, CommandSafetyPolicy
from anthill.network.containerlab import (
    DEFAULT_DOCKER_ENDPOINT,
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    LabSnapshot,
    is_frr_image,
    validate_docker_endpoint,
    validate_lab_name,
)
from anthill.network.output_session import OutputSession
from anthill.network.raw_outputs import RawOutputStore

NETWORK_MODE = "containerlab"
DEFAULT_DOTENV_PATH = Path(".env")


def load_env_file(path: str | Path) -> dict[str, str]:
    r"""用 ``python-dotenv`` 读取 ``.env`` 文件为键值映射。

    解析交给 ``dotenv_values``：支持 ``export`` 前缀、单双引号、行内注释、
    ``${VAR}`` 变量展开与空行/``#`` 注释。只声明了键名而没有值的行
    （``dotenv`` 解析为 ``None``）视为未配置，不出现在结果中。

    Args:
        path: ``.env`` 文件路径。

    Returns:
        文件中的键值映射；文件不存在时返回空映射。

    Raises:
        LabConfigurationError: 文件存在但无法读取或解码时。
    """
    file = Path(path)
    if not file.is_file():
        return {}
    try:
        parsed = dotenv_values(file, encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LabConfigurationError(f"cannot read {file}: {exc}") from exc
    return {key: value for key, value in parsed.items() if key and value is not None}


def resolve_environment(
    env: Mapping[str, str] | None = None, *, dotenv_path: str | Path | None = DEFAULT_DOTENV_PATH
) -> dict[str, str]:
    r"""合并 ``.env`` 与进程环境变量，进程环境变量优先。

    Args:
        env: 显式提供的环境映射；为 ``None`` 时读取 ``.env`` 与 ``os.environ``。
        dotenv_path: ``.env`` 路径；``None`` 表示不读取文件。

    Returns:
        合并后的环境映射。
    """
    if env is not None:
        return {key: str(value) for key, value in env.items()}
    merged: dict[str, str] = {}
    if dotenv_path is not None:
        merged.update(load_env_file(dotenv_path))
    merged.update(os.environ)
    return merged


@dataclass(frozen=True, slots=True)
class LabEnvironment:
    r"""一个已部署实验的接入配置。

    Attributes:
        lab_name: 拓扑 YAML 顶层 ``name``。
        docker_endpoint: Docker Engine endpoint。
        engine_id: 期望的 Engine ID；``None`` 表示不核对。
        timeout: 单次 Docker CLI 调用的整体超时（秒）。
        docker_cli: Docker CLI 路径；``None`` 表示从 ``PATH`` 查找。
    """

    lab_name: str
    docker_endpoint: str
    engine_id: str | None = None
    timeout: float = 20.0
    docker_cli: str | None = None
    raw_only_operations: frozenset[str] = frozenset()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        dotenv_path: str | Path | None = DEFAULT_DOTENV_PATH,
    ) -> LabEnvironment:
        r"""从环境变量（含 ``.env``）构造接入配置。

        Args:
            env: 显式环境映射；``None`` 时读取 ``.env`` 并叠加 ``os.environ``。
            dotenv_path: ``.env`` 路径。

        Returns:
            校验通过的 `LabEnvironment`。

        Raises:
            LabConfigurationError: 模式不是 ``containerlab``、缺少必需键、
                endpoint 或实验名非法时。
        """
        resolved = resolve_environment(env, dotenv_path=dotenv_path)
        mode = resolved.get("ANTHILL_NETWORK_MODE", NETWORK_MODE).strip() or NETWORK_MODE
        if mode != NETWORK_MODE:
            raise LabConfigurationError(
                f"ANTHILL_NETWORK_MODE={mode!r} is not supported; only {NETWORK_MODE!r} is"
            )
        missing = [
            key
            for key in ("ANTHILL_CONTAINERLAB_NAME", "ANTHILL_DOCKER_ENDPOINT")
            if not resolved.get(key, "").strip()
        ]
        if missing:
            raise LabConfigurationError(
                f"configure the deployed lab in .env: missing {', '.join(missing)}"
            )
        engine_id = resolved.get("ANTHILL_DOCKER_ENGINE_ID", "").strip() or None
        docker_cli = resolved.get("ANTHILL_DOCKER_CLI", "").strip() or None
        return cls(
            lab_name=validate_lab_name(resolved["ANTHILL_CONTAINERLAB_NAME"]),
            docker_endpoint=validate_docker_endpoint(resolved["ANTHILL_DOCKER_ENDPOINT"]),
            engine_id=engine_id,
            docker_cli=docker_cli,
            raw_only_operations=frozenset(
                name.strip() for name in resolved.get("ANTHILL_RAW_ONLY_OPERATIONS", "").split(",")
                if name.strip()
            ),
        )

    def transport(self) -> DockerExecTransport:
        r"""按当前配置构造 Docker 传输层（不发起任何调用）。"""
        return DockerExecTransport(
            self.docker_endpoint, timeout=self.timeout, executable=self.docker_cli
        )

    async def connect(self) -> ContainerlabSession:
        r"""连接已部署实验：核对 Engine、发现节点、固定清单。

        Returns:
            绑定实验清单与传输层的会话对象。

        Raises:
            LabConfigurationError: Engine 不可达、ID 不符或未发现实验节点时。
        """
        transport = self.transport()
        engine_id = (
            await transport.check_engine(self.engine_id) if self.engine_id is not None else None
        )
        devices = await transport.discover(self.lab_name)
        return ContainerlabSession(
            topology=ContainerlabTopology(self.lab_name, devices),
            transport=transport,
            engine_id=engine_id,
            raw_only_operations=self.raw_only_operations,
            snapshot=LabSnapshot.at_attach(
                self.lab_name, engine_id or self.docker_endpoint, datetime.now(UTC)
            ),
        )


@dataclass(frozen=True, slots=True)
class ContainerlabSession:
    r"""一次实验接入会话：可信节点清单 + 已核对的传输层 + 观测快照标签。

    Attributes:
        topology: 运行时发现的实验节点清单。
        transport: Docker CLI 传输层。
        engine_id: 已核对的 Engine ID；未配置核对时为 ``None``。
        snapshot: 接入时固定的观测快照标签；所有成功回显都会带上它。
    """

    topology: ContainerlabTopology
    transport: DockerExecTransport
    engine_id: str | None = None
    snapshot: LabSnapshot | None = None
    raw_outputs: RawOutputStore | None = None
    raw_only_operations: frozenset[str] = frozenset()
    capability_probe_issues: Mapping[str, str] = field(default_factory=dict)

    @property
    def inventory_source_ref(self) -> None:
        return None

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> ContainerlabSession:
        return replace(self, raw_outputs=raw_outputs)

    def adapter(self) -> ContainerlabReadGateway:
        r"""构造只读网关适配器。"""
        return ContainerlabReadGateway(
            self.topology, self.transport, self.snapshot, raw_outputs=self.raw_outputs,
            raw_only_operations=self.raw_only_operations,
        )

    async def probe_device_capabilities(
        self, *, devices: Collection[str] | None = None,
        on_dispatch: Callable[[str], None] | None = None,
    ) -> ContainerlabSession:
        """Non-intrusive read-only precheck of FRR BGP daemon availability per node.

        Only probes devices in ``devices`` (when provided) so Case authorization
        boundaries are respected. Only marks probe operations as UNSUPPORTED when the
        container explicitly reports that bgpd/vtysh is absent or not running;
        timeouts or unprobed errors stay UNKNOWN. The BGP summary does not attest
        zebra or kernel route capabilities.
        """
        probe_ops = (
            "READ_BGP_PEER_STATUS",
            "READ_BGP_PEER",
            "READ_BGP_ROUTE",
        )
        allowed = (
            {d.strip().upper() for d in devices}
            if devices is not None
            else set(self.topology.devices)
        )
        caps: dict[str, dict[str, str]] = {
            dev: dict(ops) for dev, ops in self.topology.device_capabilities.items()
        }
        issues = dict(self.capability_probe_issues)
        for device in sorted(self.topology.devices):
            if device not in allowed or all(
                caps.get(device, {}).get(op) in {"SUPPORTED", "UNSUPPORTED"}
                for op in probe_ops
            ):
                continue
            try:
                inspect_capture = await self.transport.inspect(self.topology.name_for(device))
                if inspect_capture.status != "SUCCESS":
                    issues[device] = f"INSPECT_{inspect_capture.status}"
                    continue
                node = self.topology.parse_inspect(device, inspect_capture.stdout)
                if node.state != "running" or not is_frr_image(node.image):
                    issues[device] = (
                        "DEVICE_NOT_RUNNING" if node.state != "running" else "UNSUPPORTED_PLATFORM"
                    )
                    continue
                if on_dispatch is not None:
                    on_dispatch(device)
                capture = await self.transport.exec_read_only(
                    node.container_id,
                    (
                        "vtysh",
                        "-d",
                        "bgpd",
                        "-c",
                        "show bgp vrf default ipv4 unicast summary json",
                    ),
                )
            except (OSError, LabConfigurationError) as exc:
                issues[device] = type(exc).__name__
                continue
            text = (
                (capture.stdout + b"\n" + capture.stderr)
                .decode("utf-8", errors="replace")
                .lower()
            )
            if capture.status == "SUCCESS" and capture.exit_code == 0:
                caps.setdefault(device, {}).update({op: "SUPPORTED" for op in probe_ops})
                issues.pop(device, None)
            elif (
                "failed to connect to any daemons" in text
                or "bgpd is not running" in text
                or "executable file not found" in text
            ):
                caps.setdefault(device, {}).update({op: "UNSUPPORTED" for op in probe_ops})
                issues[device] = "FRR_BGP_PROBE_UNSUPPORTED"
            else:
                issues[device] = f"PROBE_{capture.status}_EXIT_{capture.exit_code}"
        return replace(
            self,
            topology=ContainerlabTopology(
                self.topology.lab_name,
                self.topology.devices,
                device_capabilities=caps,
            ),
            capability_probe_issues=issues,
        )

    def gateway(
        self,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: ReadPermissionPolicy,
        initiator: str | None = "host",
        cli_policy: CommandSafetyPolicy | None = DEFAULT_CLI_SAFETY_POLICY,
    ) -> OutputSession:
        r"""把实验适配器装入现有门禁网关。

        Args:
            case: 当前 Case；请求的 ``case_id`` 必须与之一致。
            capabilities: 已注册只读能力，用于请求 Schema 预检。
            observations: 观测存储库，所有执行结果都会追加。
            permissions: **必填**的设备/操作授权策略。装配点必须显式传入
                （生产路径传 ``ReadPermissionPolicy(task.allowed_operations,
                task.denied_operations)``）。不提供默认值，避免“漏传即全量”的
                静默扩权（SDO-P0.4 / 审计 R-10）。
            initiator: **受信任**的发起者身份（Provenance 四要素的发起者维度）。
                这是 Host/Runtime 在装配点绑定下来的值，**不来自 Agent 自述**；
                网关会用它覆盖请求里携带的任何同名值。``None`` 表示未知，
                显式标记而不是猜测。缺省 ``"host"`` 表示由 Host 运行时发起。

        Returns:
            已接入真实实验的 `GatekeepingReadGateway`。
        """
        return OutputSession(
            self.adapter(),
            raw_outputs=self.raw_outputs,
            case=case,
            capabilities=capabilities,
            observations=observations,
            permissions=permissions,
            initiator=initiator,
            cli_policy=cli_policy,
        )


__all__ = [
    "DEFAULT_DOCKER_ENDPOINT",
    "ContainerlabSession",
    "LabConfigurationError",
    "LabEnvironment",
    "LabSnapshot",
    "load_env_file",
    "resolve_environment",
]
