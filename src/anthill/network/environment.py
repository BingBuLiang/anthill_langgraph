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
- 本模块不执行任何写操作，也不修改 ``.env``。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.containerlab import (
    DEFAULT_DOCKER_ENDPOINT,
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    validate_docker_endpoint,
    validate_lab_name,
)
from anthill.network.gateway import GatekeepingReadGateway

NETWORK_MODE = "containerlab"
DEFAULT_DOTENV_PATH = Path(".env")


def load_env_file(path: str | Path) -> dict[str, str]:
    r"""读取 ``.env`` 文件为键值映射。

    解析规则（刻意保守，不做变量展开）：

    - 忽略空行与以 ``#`` 开头的行；
    - 允许 ``export KEY=value`` 前缀；
    - 值两侧成对的单引号或双引号会被去除，其余内容原样保留；
    - 缺少 ``=`` 的行直接忽略。

    Args:
        path: ``.env`` 文件路径。

    Returns:
        文件中的键值映射；文件不存在时返回空映射。

    Raises:
        LabConfigurationError: 文件存在但无法以 UTF-8 读取时。
    """
    file = Path(path)
    if not file.is_file():
        return {}
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LabConfigurationError(f"cannot read {file}: {exc}") from exc

    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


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
    timeout: float = 10.0
    docker_cli: str | None = None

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
        )


@dataclass(frozen=True, slots=True)
class ContainerlabSession:
    r"""一次实验接入会话：可信节点清单 + 已核对的传输层。

    Attributes:
        topology: 运行时发现的实验节点清单。
        transport: Docker CLI 传输层。
        engine_id: 已核对的 Engine ID；未配置核对时为 ``None``。
    """

    topology: ContainerlabTopology
    transport: DockerExecTransport
    engine_id: str | None = None

    def adapter(self) -> ContainerlabReadGateway:
        r"""构造只读网关适配器。"""
        return ContainerlabReadGateway(self.topology, self.transport)

    def gateway(
        self,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: ReadPermissionPolicy | None = None,
    ) -> GatekeepingReadGateway:
        r"""把实验适配器装入现有门禁网关。

        Args:
            case: 当前 Case；请求的 ``case_id`` 必须与之一致。
            capabilities: 已注册只读能力，用于请求 Schema 预检。
            observations: 观测存储库，所有执行结果都会追加。
            permissions: 可选的设备/操作授权策略。

        Returns:
            已接入真实实验的 `GatekeepingReadGateway`。
        """
        return GatekeepingReadGateway(
            self.adapter(),
            case=case,
            capabilities=capabilities,
            observations=observations,
            permissions=permissions,
        )


__all__ = [
    "DEFAULT_DOCKER_ENDPOINT",
    "ContainerlabSession",
    "LabConfigurationError",
    "LabEnvironment",
    "load_env_file",
    "resolve_environment",
]
