from asyncio import timeout
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import uuid4

from anthill.case.records import CaseRecord
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.status import ObservationStatus
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.errors import CliCommandDenied, UnsupportedCapability
from anthill.network.reads import READ_CLI, ReadRequest

if TYPE_CHECKING:
    from anthill.host.permissions import ReadPermissionPolicy


@runtime_checkable
class ReadGateway(Protocol):
    r"""只读网络数据采集网关端口（L2 Evidence Gateway）。

    **形式化定义**

    设：

    - $\mathcal Q$ 为合法的 `ReadRequest` 空间；
    - $\mathcal O$ 为合法的 `ObservationRecord` 空间；
    - $\operatorname{read}: \mathcal Q \to \mathcal O$ 为异步只读采集映射。

    网关负责执行授权的网络只读查询，记录原始观测并返回结构化的 `ObservationRecord`。

    **不变量与关键语义**

    1. **只读保证（Read-Only Safety）**：
       网关只执行无副作用的只读采集操作（如 CLI show、RESTCONF GET、gNMI Get/Subscribe 等），
       绝对不得执行配置修改或状态写入。

    2. **物理异常与语义事实解耦（INV-04）**：
       网关执行超时（`TIMED_OUT`）、未授权（`PERMISSION_DENIED`）或网络不可达（`FAILED`）
       属于工具执行层状态，绝不能被上层诊断逻辑解释为“没有路由”或“对象不存在”。

    3. **可追溯性与完整原始记录**：
       返回的 `ObservationRecord` 必须包含完整原始回显，
       供后续提取 `EvidenceRecord` 与 `EvidenceSpan`。
    """

    async def read(self, request: ReadRequest) -> ObservationRecord:
        r"""异步执行一次只读网络查询。

        Args:
            request: 查询请求描述，包含设备、操作、作用域及参数。

        Returns:
            采集输出记录 `ObservationRecord`，包含原始 payload 及执行状态。
        """
        ...


class GatekeepingReadGateway:
    r"""受权限门禁、Case 隔离与能力 Schema 校验约束的只读网络网关代理。

    **形式化定义**

    设：

    - $K = (g, \pi, \omega, \eta, \rho)$ 为当前 Case 的任务契约；
    - $\mathcal C$ 为已注册的能力集合 `CapabilityRegistry`；
    - $\Pi_{\mathrm{read}}$ 为只读权限策略 `ReadPermissionPolicy`；
    - $\mathcal M_{\mathrm{store}}$ 为观测存储库 `InMemoryObservationStore`；
    - $G_{\mathrm{adapter}}$ 为底层网络执行适配器 `ReadGateway`；
    - $A$ 为适配器声明的操作集合，未声明时不另行收窄已注册能力。

    对输入的读取请求 $q = (\mathrm{rid}, \mathrm{cid}, d, o, \sigma, a)$，
    网关按以下守卫顺序执行检查：

    \[
    \operatorname{Gatekeep}(q) =
    \begin{cases}
    \operatorname{Fail}(q, \mathrm{PERMISSION\_DENIED}),
    & \mathrm{cid} \neq \mathrm{case.case\_id}
      \lor \neg \Pi_{\mathrm{read}}.\operatorname{Permit}(K, q), \\
    \operatorname{Fail}(q, \mathrm{UNSUPPORTED}),
    & o \notin \mathcal C.\operatorname{Operations} \cap A, \\
    \operatorname{Fail}(q, \mathrm{INVALID\_REQUEST}),
    & \neg \mathcal C[o].\operatorname{Validate}(q), \\
    \operatorname{InvokeAdapter}(q), & \text{otherwise}.
    \end{cases}
    \]

    所有执行结果（包括上述守卫拦截、底层适配器超时、适配器抛出的异常以及正常回显）
    均被格式化为合法的 `ObservationRecord`，并在返回前单调追加至 $\mathcal M_{\mathrm{store}}$。

    **不变量与关键语义**

    1. **权限与 Case 严格隔离（INV-03）**：
       任何不属于当前 Case 绑定的请求、或者尝试访问未授权/显式拒绝设备的操作，
       均在网关层被拦截并生成 `PERMISSION_DENIED` 观测记录，绝不透传至底层设备。

    2. **能力参数契约预检**：
       在调用适配器前，必须经由 `CapabilityRegistry` 按照对应操作的 Operation Schema
       对参数（`args`）和作用域（`scope`）进行合法性校验，拒绝非法的参数或缺少必须作用域的请求。

    3. **物理异常防吞与不可篡改归档（INV-04）**：
       无论底层适配器抛出 `TimeoutError`、`PermissionDenied` 还是其他异常，
       网关均将其封装为对应的结构化失败观测，保证所有发起的只读行为均具备审计记录。

    4. **响应-请求身份对齐校验**：
       适配器返回的数据必须与原始请求在 `request_id`、`case_id`、`device`、`operation`
       上严格匹配（`record.matches_request(request) == True`），防止适配器返回错位的观测数据。

    5. **谱系归属由可信网关绑定（P2-2）**：
        观测的 `initiator`（发起者）与 `executor`（操作者）**不是来自 Agent 自述**，
        而是由网关在其构造点绑定：`initiator` 取构造参数（Host/Runtime 身份），
        `executor` 取实际执行采集的适配器身份。网关在归档前**覆盖**请求或适配器
        携带的任何同名值，因此 Agent 无法伪造“是谁发起的读”。`initiator` 不是
        凭据，不参与权限判定；`None` 表示未知，显式标记。

    6. **执行者只在真正执行时出现（P4 防伪造执行记录）**：
        被门禁拦截的请求（越权/不支持/非法）**从未派发到适配器**，因此其观测
        `executor` 保持 `None`、执行窗口（`collection_started_at` / `ended_at`）
        同样为 `None` —— 不产生“某个执行者跑过”的假记录。只有真正调用过适配器
        （含适配器超时/抛错）的观测才绑定 `executor`。

    7. **角色区分与请求端提示（P4 粒度）**：
        - `proposer`（提议者）只是请求上的规划层自述提示，网关**不落档**；
        - `initiator` / `executor` 是可信身份，由本网关绑定并覆盖自述值；
        - `task_ref`（任务维度）是请求携带的验证任务引用，网关作为**结构性
          溯源元数据**原样转发进记录（不是身份声明、不参与授权）。
        - 请求端四处：`proposer`、`initiator`、`executor`、`task_ref` 语义互为独立。

    8. **权限策略必须显式（SDO-P0.4 / R-10）**：
       `permissions` 是构造必填参数。缺省的“全部已注册能力”策略会让装配点在不
       报错的情况下获得比任务契约更宽的操作白名单，属于“漏配置即扩权”。构造期
       缺参数直接 `TypeError`，比运行期静默放宽更安全，也更可审计。

    Attributes:
        _adapter: 底层具体网络查询适配器实现。
        _case: 当前绑定的 Case 记录深拷贝。
        _capabilities: 系统已注册的只读能力注册表。
        _observations: 关联的全局观测记录存储库。
        _permissions: 只读权限与设备访问策略检查器（显式必填，无默认回退）。
        _initiator: 受信任的发起者身份（Host/Runtime 绑定）；`None` 表示未知。
        _executor: 实际执行采集的适配器身份（构造时从适配器解析）。
    """

    def __init__(
        self,
        adapter: ReadGateway,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: "ReadPermissionPolicy",
        initiator: str | None = None,
        cli_policy: CommandSafetyPolicy | None = None,
        device_platforms: Mapping[str, str] | None = None,
    ) -> None:
        self._adapter = adapter
        self._case = case.model_copy(deep=True)
        self._capabilities = capabilities
        self._observations = observations
        self._last_adapter_request_id: str | None = None
        # SDO-P0.4（审计 R-10）：`permissions` 是**必填**的显式策略，不再回退到
        # “全部已注册能力”。旧默认值会让漏传策略的装配点静默获得比
        # `TaskContract.allowed_operations` 更宽的权限（策略只白名单已注册能力，
        # 不看任务契约允许的操作集合）——那是一条“缺配置即扩权”的路径。
        # 离线测试若确实需要宽口径，必须自己构造并显式声明策略，而不是依赖默认值。
        self._permissions = permissions
        # 谱系归属（P2-2）：initiator 是可信 Host 在装配点固定下来的；executor 是
        # 实际执行回显的适配器身份。若适配器没有声明 `identity`，退化为类名——
        # 仍是适配器身份的诚实表示，不是 Agent 提供的字符串。
        self._initiator = initiator
        self._executor = getattr(self._adapter, "identity", None) or type(self._adapter).__name__
        self._cli_policy = cli_policy
        raw_platforms = (
            device_platforms
            if device_platforms is not None
            else getattr(self._adapter, "device_platforms", {})
        )
        self._device_platforms: dict[str, str] = {
            str(dev).upper(): str(plat).lower() for dev, plat in raw_platforms.items()
        }

    def admit_cli_request(self, request: ReadRequest) -> tuple[ReadRequest, CliAdmissionDecision]:
        """Validate Case, permission, and platform CommandSafetyPolicy for `READ_CLI`."""
        if request.case_id != self._case.case_id:
            raise PermissionDenied("request belongs to a different case")
        self._permissions.check(self._case.task, request)
        if self._cli_policy is None:
            raise UnsupportedCapability("READ_CLI safety policy is not configured on this gateway")
        if not self.supports_cli:
            raise UnsupportedCapability("READ_CLI is not supported by this adapter")
        if set(request.args.keys()) != {"command"} or not isinstance(
            request.args.get("command"), str
        ):
            raise ContractViolation("READ_CLI requires only a string 'command' argument")
        platform = self._device_platforms.get(request.device.upper())
        decision = self._cli_policy.admit(
            platform=platform, command=request.args["command"], device=request.device,
        )
        if not decision.admitted:
            if decision.reason_code == "UNSUPPORTED_PLATFORM":
                raise UnsupportedCapability(decision.reason)
            allowed_commands = ()
            commands_for: Callable[[str], tuple[str, ...]] | None = getattr(
                self._cli_policy, "commands_for", None
            )
            if decision.reason_code == "COMMAND_FAMILY_DENIED" and callable(commands_for):
                allowed_commands = tuple(commands_for(request.device))
            raise CliCommandDenied(
                code=decision.reason_code,
                reason=decision.reason,
                device=request.device.upper(),
                allowed_commands=allowed_commands,
            )
        normalized = request.model_copy(
            deep=True, update={"args": {"command": decision.normalized_command}}
        )
        return normalized, decision

    @property
    def device_platforms(self) -> Mapping[str, str]:
        return self._device_platforms.copy()

    @property
    def supported_operations(self) -> frozenset[str] | None:
        operations = getattr(self._adapter, "supported_operations", None)
        return None if operations is None else frozenset(operations)

    @property
    def supports_refresh(self) -> bool:
        """Replay catalogs describe a snapshot unless the adapter explicitly says otherwise."""
        declared = getattr(self._adapter, "supports_refresh", None)
        if isinstance(declared, bool):
            return declared
        return getattr(self._adapter, "command_catalog", None) is None

    @property
    def supports_cli(self) -> bool:
        """Availability only: each command still needs task, device and policy admission."""
        operations = self.supported_operations
        return (
            self._cli_policy is not None
            and getattr(self._adapter, "supports_cli", None) is not False
            and (operations is None or READ_CLI in operations)
        )

    def replay_commands(
        self, device: str, *, case_id: str, authorized: bool,
        permits: Callable[[ReadRequest], bool] | None,
    ) -> tuple[str, ...] | None:
        """Project only catalog entries admitted by the current CLI policy and role grant."""
        catalog = getattr(self._adapter, "command_catalog", None)
        if catalog is None:
            return None
        if not authorized or READ_CLI not in (self.supported_operations or ()):
            return ()
        allowed = []
        for command in catalog.get(device, ()):
            try:
                admitted, _ = self.admit_cli_request(ReadRequest(
                    case_id=case_id, request_id="command-catalog-check",
                    device=device, operation=READ_CLI, args={"command": command},
                ))
            except (PermissionDenied, ContractViolation, UnsupportedCapability):
                continue
            if permits is None or permits(admitted):
                allowed.append(admitted.args["command"])
        return tuple(dict.fromkeys(allowed))

    def cli_command_examples(self, device: str) -> tuple[str, ...]:
        """Finite candidates for checking whether an authorized device CLI path exists."""
        if not self.supports_cli:
            return ()
        catalog: Callable[[str], tuple[str, ...]] | None = getattr(
            self._cli_policy, "commands_for", None
        )
        if callable(catalog):
            return tuple(catalog(device))[:32]
        return ("show version",)

    def validate_request(self, request: ReadRequest) -> None:
        if request.case_id != self._case.case_id:
            raise PermissionDenied("request belongs to a different case")
        self._permissions.check(self._case.task, request)
        if request.operation == READ_CLI:
            self.admit_cli_request(request)
            return
        operations = self.supported_operations
        if operations is not None and request.operation not in operations:
            raise UnsupportedCapability(f"{request.operation} is not supported by this adapter")
        self._capabilities.get(request.operation).validate_request(request)

    def was_dispatched(self, request_id: str) -> bool:
        """Distinguish Containerlab transport dispatch from adapter preflight."""
        return request_id == getattr(
            self._adapter, "last_dispatched_request_id", self._last_adapter_request_id,
        )

    async def read(
        self, request: ReadRequest, *, timeout_seconds: float | None = None,
    ) -> ObservationRecord:
        r"""对请求进行门禁拦截、Schema 校验后异步执行网络只读查询。

        Args:
            request: 查询请求描述。

        Returns:
            统一格式化的 `ObservationRecord` 记录（包含成功或失败状态）。
        """
        record = await self._execute_read(request, timeout_seconds=timeout_seconds)
        self._observations.append_once(record)
        return record

    async def _execute_read(
        self, request: ReadRequest, *, timeout_seconds: float | None,
    ) -> ObservationRecord:
        request = request.model_copy(deep=True)
        executed = False
        try:
            if request.operation == READ_CLI:
                request, _ = self.admit_cli_request(request)
            else:
                self.validate_request(request)
            if timeout_seconds is not None and timeout_seconds <= 0:
                raise TimeoutError
        except TimeoutError:
            record = self._failure(request, ObservationStatus.TIMED_OUT, "CASE_DEADLINE")
        except PermissionDenied:
            record = self._failure(
                request, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED"
            )
        except UnsupportedCapability:
            record = self._failure(request, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION")
        except ContractViolation:
            record = self._failure(request, ObservationStatus.FAILED, "INVALID_REQUEST")
        else:
            # 只有真正派发到适配器的请求才有查询执行窗口。started/ended 记录的是
            # 查询执行占用的物理窗口，不是“事实有效区间”（契约 `ObservationRecord`
            # 对此有专门不变量）；被门禁拦截的请求没有查询，窗口保持 `None`。
            executed = True
            self._last_adapter_request_id = request.request_id
            started = datetime.now(UTC)
            try:
                async with timeout(timeout_seconds):
                    record = await self._read_adapter(request)
            except TimeoutError:
                record = self._failure(
                    request, ObservationStatus.TIMED_OUT, "CASE_DEADLINE",
                ).model_copy(update={"query_dispatched": self.was_dispatched(request.request_id)})
            finally:
                ended = datetime.now(UTC)
            record = record.model_copy(
                deep=True,
                update={
                    "collection_started_at": started,
                    "collection_ended_at": ended,
                },
            )

        # 谱系归属（P2-2 / P4）：`initiator` 是可信发起者（Host/Runtime）身份，任何
        # 分支都会绑定并覆盖请求/适配器携带的同名值；`executor` 只在真正派发到适配器
        # 时绑定（`executed=True`）——被门禁拦截的请求不产生“伪造执行记录”，保持
        # `None`。请求上的 `proposer`（规划层自述）遵循“Agent 自述永不落档”，**不**
        # 进入记录；`task_ref`（验证任务或 Scoping 委派引用）作为结构性溯源元数据原样转发。
        update: dict = {"initiator": self._initiator}
        if executed:
            update["executor"] = self._executor
        if request.task_ref is not None:
            update["task_ref"] = request.task_ref
        return record.model_copy(deep=True, update=update)

    async def _read_adapter(self, request: ReadRequest) -> ObservationRecord:
        try:
            record = await self._adapter.read(request.model_copy(deep=True))
        except TimeoutError:
            return self._failure(request, ObservationStatus.TIMED_OUT, "TIMEOUT")
        except PermissionDenied:
            return self._failure(request, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED")
        except UnsupportedCapability:
            return self._failure(request, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION")
        except Exception:
            return self._failure(request, ObservationStatus.FAILED, "ADAPTER_ERROR")

        if not isinstance(record, ObservationRecord) or not record.matches_request(request):
            return self._failure(request, ObservationStatus.FAILED, "RESPONSE_REQUEST_MISMATCH")
        return record.model_copy(deep=True, update={"request": request})

    @staticmethod
    def _failure(
        request: ReadRequest, status: ObservationStatus, error_code: str
    ) -> ObservationRecord:
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=status,
            collected_at=datetime.now(UTC),
            error_code=error_code,
            raw_archive_status="UNAVAILABLE",
            normalization_status="NOT_ATTEMPTED",
            request=request,
        )
