r"""已部署 Containerlab 实验的 Docker 只读传输层。

本模块只负责三件事：

1. **标识实验与节点**：从 Docker Engine 的容器标签
   （``containerlab=<实验名>`` 与 ``clab-node-name=<节点名>``）发现节点，
   并把节点名映射为 Containerlab 固定命名 ``clab-<实验名>-<节点名>``；
2. **核对身份**：通过 ``docker inspect`` 校验实验标签、节点标签、容器 ID 与
   运行状态，避免把同名但不同实验的容器当成诊断目标；
3. **执行只读命令**：由目标 Docker Engine 在目标容器内以固定 argv 运行
   ``vtysh``，带整体超时与输出上限。

**边界**

- 本模块不部署、重建或销毁拓扑，只连接“已经存在且正在运行”的实验；
- 本模块不解释 FRR 回显的业务语义（由 :mod:`anthill.network.frr` 负责），
  也不生成 ``ObservationRecord``（由适配器负责）；
- Docker CLI 一律以参数数组启动，不经过 shell，不接受拼接字符串命令。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from anthill.network.raw_outputs import MAX_CAPTURE_BYTES

DEFAULT_DOCKER_ENDPOINT: Final = "unix:///var/run/docker.sock"

# 容器状态取自 Docker Engine 的 State.Status 值域。
_CONTAINER_STATES: Final = frozenset(
    {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
)

_LAB_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NODE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DEVICE = re.compile(r"[A-Z][A-Z0-9_-]{0,63}")
_CONTAINER_NAME = re.compile(r"clab-[a-z0-9][a-z0-9_-]{0,87}")
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
_UNIX_ENDPOINT = re.compile(r"unix:///[^\s?#\x00-\x1f\x7f]+")
_SSH_ENDPOINT = re.compile(
    r"ssh://(?:[A-Za-z0-9][A-Za-z0-9._-]{0,63}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,95}(?::[0-9]{1,5})?"
)

# 用 Go template 让 docker 直接输出紧凑 JSON 数组，避免依赖本地化文本解析。
_INSPECT_FORMAT: Final = (
    "[{{json .Id}},{{json .Name}},{{json .Config.Image}},{{json .State.Status}},"
    '{{json (index .Config.Labels "containerlab")}},'
    '{{json (index .Config.Labels "clab-node-name")}}]'
)
_PS_FORMAT: Final = (
    '[{{json .Names}},{{json (.Label "containerlab")}},{{json (.Label "clab-node-name")}}]'
)

# 容器内 vtysh 缺少 /etc/frr/vtysh.conf 时只会打印该提示，不改变命令结果。
_MISSING_VTYSH_CONFIG: Final = (
    b"% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'."
)

_CONNECTION_ERRORS: Final = (
    b"error during connect",
    b"cannot connect to the docker daemon",
    b"failed to connect to the docker api",
    b"connection refused",
    b"permission denied while trying to connect",
    b"failed to connect to any daemons",
    b"is not running",
    b"is the daemon running",
    b"check if the path is correct",
    b"connection reset",
    b"ssh:",
    b"no route to host",
)


class LabConfigurationError(ValueError):
    r"""实验接入配置非法（endpoint、实验名或 Engine 身份不符）。

    该异常在**发起任何容器执行之前**抛出，调用方不得把它解释为网络状态。
    """


@dataclass(frozen=True, slots=True)
class LabSnapshot:
    r"""一次实验接入所固定的观测快照标签（config / state epoch）。

    **它是什么**

    - ``config_epoch``：本次接入绑定的实验部署标识（实验名 + Engine），
      表示这些观测都来自同一次部署；
    - ``state_epoch``：接入时刻，表示本次会话从这一刻起观察运行状态。

    **它不是什么**

    - 不是从设备读出的配置版本：传输层只执行白名单只读命令，读不到配置修订号；
    - 不是“所有设备同一物理瞬间”的同步快照（INV-06）：相同 ``state_epoch``
      只说明观测属于同一次接入会话，不证明采集时间点一致。

    该标签的作用是让同一个 Case 内的证据通过 L2/L3 的版本适用性检查，
    并让不同接入（不同 Case）的证据因 epoch 不同而不可复用。真实环境若能从
    设备读到配置版本，应替换为设备侧版本。
    """

    config_epoch: str
    state_epoch: str

    @classmethod
    def at_attach(cls, lab_name: str, engine_ref: str, attached_at: datetime) -> LabSnapshot:
        r"""为一次接入生成快照标签。

        Args:
            lab_name: 拓扑 YAML 顶层的实验名。
            engine_ref: 已核对的 Engine ID；未核对时使用 endpoint。
            attached_at: 接入时刻（带时区）。

        Returns:
            快照标签；``state_epoch`` 精确到秒，避免同一会话内因亚秒差异分叉。
        """
        deployment = f"clab:{lab_name}:{engine_ref}"
        return cls(
            config_epoch=deployment,
            state_epoch=f"{deployment}@{attached_at.isoformat(timespec='seconds')}",
        )

    def stamp(self) -> dict[str, str]:
        r"""返回可直接并入观测载荷的 epoch 字段。"""
        return {"config_epoch": self.config_epoch, "state_epoch": self.state_epoch}


def validate_docker_endpoint(endpoint: str) -> str:
    r"""校验 Docker endpoint 并返回规范化字符串。

    支持三类 endpoint：

    - ``unix:///var/run/docker.sock`` 等绝对 Unix socket 路径；
    - Colima 的绝对 socket 路径，例如
      ``unix:///Users/<user>/.colima/default/docker.sock``；
    - Docker 原生 SSH endpoint，例如 ``ssh://server4``、
      ``ssh://ops@server4:22``。

    Args:
        endpoint: 待校验的 endpoint 字符串。

    Returns:
        去除首尾空白后的 endpoint。

    Raises:
        LabConfigurationError: endpoint 为空、相对路径或协议不受支持时。
    """
    value = endpoint.strip()
    if not value:
        raise LabConfigurationError("ANTHILL_DOCKER_ENDPOINT is empty")
    if _UNIX_ENDPOINT.fullmatch(value) or _SSH_ENDPOINT.fullmatch(value):
        return value
    raise LabConfigurationError(
        "ANTHILL_DOCKER_ENDPOINT must be unix:///<absolute socket path> or ssh://<host>"
    )


def validate_lab_name(lab_name: str) -> str:
    r"""校验 Containerlab 拓扑名（拓扑 YAML 顶层的 ``name``）。

    Args:
        lab_name: 待校验的实验名。

    Returns:
        规范化后的实验名。

    Raises:
        LabConfigurationError: 实验名为空、超长或含非法字符时。
    """
    value = lab_name.strip()
    if not value or len(value) > 48 or _LAB_NAME.fullmatch(value) is None:
        raise LabConfigurationError(f"invalid Containerlab topology name: {lab_name!r}")
    return value


def is_frr_image(image: str) -> bool:
    r"""判断镜像引用是否来自 FRR 官方仓库 ``frrouting/frr``。

    digest 与 tag 都允许出现；只校验仓库路径，不锁定版本，避免把镜像升级
    误判为“不支持”。

    Args:
        image: ``docker inspect`` 返回的 ``Config.Image``。

    Returns:
        仓库路径以 ``frrouting/frr`` 结尾时返回 ``True``。
    """
    repository = image.split("@", 1)[0].rsplit(":", 1)[0]
    return repository.rstrip("/").endswith("frrouting/frr")


@dataclass(frozen=True, slots=True)
class Capture:
    r"""一次 Docker CLI 调用的有界执行结果。

    Attributes:
        stdout: 标准输出原始字节（受 ``max_stream_bytes`` 限制）。
        stderr: 标准错误原始字节（同一上限）。
        exit_code: 进程退出码，负数表示信号终止。没有进程结果时为 ``None``。
        status: 归一化执行状态，见 :meth:`DockerExecTransport._classify`。
        truncated: 输出是否因超过上限被截断。
    """

    stdout: bytes
    stderr: bytes
    exit_code: int | None
    status: str
    truncated: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    streams_observed: bool = True

    @property
    def streams_completed(self) -> bool:
        return (
            self.streams_observed and self.status != "TIMEOUT"
            and self.exit_code is not None and self.exit_code >= 0
        )


@dataclass(frozen=True, slots=True)
class ContainerNode:
    r"""通过 ``docker inspect`` 核对后的 Containerlab 节点。

    Attributes:
        container_id: 完整容器 ID（64 位十六进制），后续 exec 只用它，
            不再使用容器名，避免名称复用导致打到错误容器。
        name: 容器名，形如 ``clab-<实验名>-<节点名>``。
        image: 容器镜像引用。
        state: Docker ``State.Status``。
    """

    container_id: str
    name: str
    image: str
    state: str


class ContainerlabTopology:
    r"""一个已部署 Containerlab 拓扑的可信节点清单。

    节点清单来自运行时发现（``docker ps`` 的标签），不写死实验名或容器名。
    设备标识使用节点名的大写形式（例如节点 ``ce`` 对应设备 ``CE``），
    与现有 ``ReadRequest.device`` 的命名习惯一致。
    """

    def __init__(
        self,
        lab_name: str,
        devices: frozenset[str],
        device_capabilities: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.lab_name = validate_lab_name(lab_name)
        if not devices:
            raise LabConfigurationError("Containerlab inventory is empty")
        normalized = frozenset(device.upper() for device in devices)
        if any(_DEVICE.fullmatch(device) is None for device in normalized):
            raise LabConfigurationError("Containerlab inventory contains an invalid device name")
        if len(normalized) != len(devices):
            raise LabConfigurationError("Containerlab inventory contains duplicate devices")
        self.devices = normalized
        self.device_capabilities: dict[str, dict[str, str]] = {
            dev.upper(): dict(ops) for dev, ops in (device_capabilities or {}).items()
        }

    def name_for(self, device: str) -> str:
        r"""把设备标识映射为 Containerlab 容器名。

        Args:
            device: 设备标识，例如 ``CE``。

        Returns:
            固定命名 ``clab-<实验名>-<小写节点名>``。

        Raises:
            LabConfigurationError: 设备标识不在已发现清单中时。
        """
        key = device.upper()
        if key not in self.devices:
            raise LabConfigurationError(
                f"{device} is outside Containerlab topology {self.lab_name}"
            )
        return f"clab-{self.lab_name}-{key.lower()}"

    def parse_inspect(self, device: str, raw: bytes) -> ContainerNode:
        r"""解析并校验 ``docker inspect`` 的 JSON 输出。

        校验项：容器 ID 为 64 位十六进制、容器名与实验名/节点名一致、
        两个 Containerlab 标签与当前实验一致、状态属于 Docker 状态值域。

        Args:
            device: 期望的设备标识。
            raw: ``docker inspect --format`` 的原始输出。

        Returns:
            已核对的 `ContainerNode`。

        Raises:
            LabConfigurationError: 容器身份与实验清单不一致时。
        """
        try:
            values = _strict_json(raw)
        except ValueError as exc:
            raise LabConfigurationError("invalid docker inspect output") from exc
        if (
            not isinstance(values, list)
            or len(values) != 6
            or any(type(value) is not str for value in values)
        ):
            raise LabConfigurationError("invalid docker inspect output")
        container_id, name, image, state, lab, node_name = values
        container_name = self.name_for(device)
        if (
            _CONTAINER_ID.fullmatch(container_id) is None
            or name != "/" + container_name
            or lab != self.lab_name
            or node_name != container_name.removeprefix(f"clab-{self.lab_name}-")
            or state not in _CONTAINER_STATES
        ):
            raise LabConfigurationError("Containerlab container identity mismatch")
        return ContainerNode(container_id, container_name, image, state)


class DockerExecTransport:
    r"""以固定 argv 调用 Docker CLI 的只读传输层。

    **不变量**

    1. **不经过 shell**：所有命令以参数数组交给 ``asyncio.create_subprocess_exec``；
    2. **只读**：只允许 ``info``、``ps``、``inspect``、``exec`` 四个子命令；
       ``exec`` 的命令文本由 :mod:`anthill.network.frr` 的固定模板生成；
    3. **有界执行**：每次调用受整体超时与输出字节上限约束，超时后终止整个
       进程组，避免遗留子进程。
    """

    def __init__(
        self,
        endpoint: str = DEFAULT_DOCKER_ENDPOINT,
        *,
        timeout: float = 20.0,
        max_stream_bytes: int = 524_288,
        executable: str | None = None,
    ) -> None:
        self.endpoint = validate_docker_endpoint(endpoint)
        if not 0 < timeout <= 30:
            raise LabConfigurationError("Docker transport timeout must be within (0, 30]")
        if not 0 < max_stream_bytes <= MAX_CAPTURE_BYTES:
            raise LabConfigurationError("Docker transport output bound must be within (0, 1 MiB]")
        self.timeout = timeout
        self.max_stream_bytes = max_stream_bytes
        self._docker = executable or shutil.which("docker")

    @property
    def available(self) -> bool:
        r"""是否找到 Docker CLI 可执行文件。"""
        return self._docker is not None

    # ------------------------------------------------------------------ argv

    def ps_argv(self, lab_name: str) -> tuple[str, ...]:
        r"""构造实验节点列举参数（不含全局 ``--host``）。"""
        return (
            "ps",
            "--all",
            "--filter",
            f"label=containerlab={validate_lab_name(lab_name)}",
            "--filter",
            "label=clab-node-name",
            "--format",
            _PS_FORMAT,
        )

    def inspect_argv(self, container_name: str) -> tuple[str, ...]:
        r"""构造容器核对参数（不含全局 ``--host``）。"""
        if _CONTAINER_NAME.fullmatch(container_name) is None:
            raise LabConfigurationError(f"invalid Containerlab container name: {container_name!r}")
        return ("inspect", "--type", "container", "--format", _INSPECT_FORMAT, container_name)

    def exec_argv(self, container_id: str, command: tuple[str, ...]) -> tuple[str, ...]:
        r"""构造容器内只读命令参数（不含全局 ``--host``）。

        Args:
            container_id: 已由 ``docker inspect`` 核对的完整容器 ID。
            command: 容器内命令的固定 argv，例如
                ``("vtysh", "-d", "bgpd", "-c", "show ... json")``。

        Returns:
            ``("exec", <容器 ID>, *command)``。
        """
        if _CONTAINER_ID.fullmatch(container_id) is None:
            raise LabConfigurationError("container id must be a full 64-character hex id")
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise LabConfigurationError("container command must be a non-empty argv")
        return ("exec", container_id, *command)

    def full_argv(self, argv: tuple[str, ...]) -> tuple[str, ...]:
        r"""在子命令前插入全局 ``--host <endpoint>``。"""
        return ("--host", self.endpoint, *argv)

    # ----------------------------------------------------------------- calls

    async def check_engine(self, expected_engine_id: str) -> str:
        r"""核对目标 Docker Engine 的 ID。

        Args:
            expected_engine_id: ``.env`` 中声明的 Engine ID。

        Returns:
            核对通过的 Engine ID。

        Raises:
            LabConfigurationError: Engine 不可达、返回非 JSON 或 ID 不一致时。
        """
        capture = await self._run(("info", "--format", "{{json .ID}}"))
        if capture.status != "SUCCESS":
            raise LabConfigurationError(
                f"Docker Engine identity unavailable at {self.endpoint} ({capture.status})"
            )
        try:
            actual = _strict_json(capture.stdout)
        except ValueError as exc:
            raise LabConfigurationError("Docker Engine returned a non-JSON ID") from exc
        if actual != expected_engine_id:
            raise LabConfigurationError(
                "Docker Engine ID does not match ANTHILL_DOCKER_ENGINE_ID "
                f"({actual!r} != {expected_engine_id!r})"
            )
        return expected_engine_id

    async def discover(self, lab_name: str) -> frozenset[str]:
        r"""读取一个已部署拓扑的节点清单。

        Args:
            lab_name: 拓扑 YAML 顶层的 ``name``。

        Returns:
            大写设备标识集合，例如 ``{"CE", "ISP", "ORIGIN", "SERVER"}``。

        Raises:
            LabConfigurationError: Engine 不可达、清单行非法或未发现节点时。
        """
        capture = await self._run(self.ps_argv(lab_name))
        if capture.status != "SUCCESS":
            raise LabConfigurationError(
                f"Containerlab inventory unavailable on {self.endpoint} ({capture.status})"
            )
        devices: set[str] = set()
        for line in capture.stdout.splitlines():
            if not line.strip():
                continue
            try:
                row = _strict_json(line)
            except ValueError as exc:
                raise LabConfigurationError("invalid Containerlab inventory row") from exc
            if (
                not isinstance(row, list)
                or len(row) != 3
                or any(type(field) is not str for field in row)
            ):
                raise LabConfigurationError("invalid Containerlab inventory row")
            name, lab, node = row
            if (
                lab != lab_name
                or _NODE_NAME.fullmatch(node) is None
                or name != f"clab-{lab_name}-{node}"
            ):
                raise LabConfigurationError("Containerlab inventory identity mismatch")
            devices.add(node.upper())
        if not devices:
            raise LabConfigurationError(
                f"No running Containerlab nodes carry label containerlab={lab_name} "
                f"on {self.endpoint}"
            )
        return frozenset(devices)

    async def inspect(self, container_name: str) -> Capture:
        r"""核对单个容器（不下载、不启动、不修改任何容器）。"""
        return await self._run(self.inspect_argv(container_name))

    async def exec_read_only(
        self,
        container_id: str,
        command: tuple[str, ...],
        *,
        allowed_argv_prefixes: tuple[tuple[str, ...], ...] | None = None,
    ) -> Capture:
        r"""在目标容器内执行固定的只读 FRR 命令。"""
        if allowed_argv_prefixes is not None and not any(
            len(command) >= len(prefix) and command[: len(prefix)] == prefix
            for prefix in allowed_argv_prefixes
        ):
            raise LabConfigurationError("command argv prefix is not allowed by transport policy")
        return await self._run(self.exec_argv(container_id, command))

    # -------------------------------------------------------------- internal

    async def _run(self, argv: tuple[str, ...]) -> Capture:
        if self._docker is None:
            return Capture(
                b"", b"docker CLI not found", None, "CONNECTION_FAILED", streams_observed=False,
            )
        try:
            process = await asyncio.create_subprocess_exec(
                self._docker,
                *self.full_argv(argv),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return Capture(
                b"", str(exc).encode(), None, "CONNECTION_FAILED", streams_observed=False,
            )

        def stop() -> None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        async def capture_stream(reader: asyncio.StreamReader) -> tuple[bytes, bool]:
            data = bytearray()
            truncated = False
            while chunk := await reader.read(8192):
                room = self.max_stream_bytes - len(data)
                data.extend(chunk[:room])
                if len(chunk) > room:
                    truncated = True
                    stop()
            return bytes(data), truncated

        stdout_pipe = process.stdout
        stderr_pipe = process.stderr
        if stdout_pipe is None or stderr_pipe is None:
            stop()
            await process.wait()
            return Capture(
                b"", b"docker stream unavailable", None, "CONNECTION_FAILED",
                streams_observed=False,
            )

        readers = asyncio.gather(
            capture_stream(stdout_pipe),
            capture_stream(stderr_pipe),
            process.wait(),
        )
        timed_out = False
        try:
            async with asyncio.timeout(self.timeout):
                await asyncio.shield(readers)
        except TimeoutError:
            timed_out = True
            stop()
        except asyncio.CancelledError:
            stop()
            await readers
            raise
        (stdout, stdout_truncated), (stderr, stderr_truncated), exit_code = await readers
        truncated = stdout_truncated or stderr_truncated
        return Capture(
            stdout,
            stderr,
            exit_code,
            self._classify(exit_code, stdout, stderr, timed_out, truncated),
            truncated,
            stdout_truncated,
            stderr_truncated,
        )

    @staticmethod
    def _classify(
        exit_code: int | None, stdout: bytes, stderr: bytes, timed_out: bool, truncated: bool
    ) -> str:
        if timed_out:
            return "TIMEOUT"
        if truncated:
            return "OUTPUT_TRUNCATED"
        diagnostic = (stderr + b"\n" + stdout[:1024]).lower()
        warning_only = stderr.strip() == _MISSING_VTYSH_CONFIG
        if (
            exit_code == 0
            and (not stderr.strip() or warning_only)
            and not stdout.lstrip().startswith(b"%")
        ):
            return "SUCCESS"
        if b"no such object" in diagnostic or b"no such container" in diagnostic:
            return "TARGET_NOT_FOUND"
        if any(marker in diagnostic for marker in _CONNECTION_ERRORS):
            return "CONNECTION_FAILED"
        return "COMMAND_FAILED"


def _strict_json(raw: bytes) -> object:
    r"""解析严格 JSON，拒绝 ``NaN``/``Infinity`` 等非标准字面量。"""
    try:
        text = raw.decode("utf-8")
        return json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid JSON") from exc


def _reject_constant(value: str) -> object:
    raise ValueError(f"non-standard JSON constant: {value}")
