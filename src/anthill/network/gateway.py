from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import uuid4

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.network import ReadRequest
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.capabilities import CapabilityRegistry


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
       返回的 `ObservationRecord` 必须包含完整原始回显，供后续提取 `EvidenceRef` 与 `EvidenceSpan`。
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
    - $G_{\mathrm{adapter}}$ 为底层网络执行适配器 `ReadGateway`。

    对输入的读取请求 $q = (\mathrm{rid}, \mathrm{cid}, d, o, \sigma, a)$，
    网关按以下守卫顺序执行检查：

    \[
    \operatorname{Gatekeep}(q) =
    \begin{cases}
    \operatorname{Fail}(q, \mathrm{PERMISSION\_DENIED}),
    & \mathrm{cid} \neq \mathrm{case.case\_id}
      \lor \neg \Pi_{\mathrm{read}}.\operatorname{Permit}(K, q), \\
    \operatorname{Fail}(q, \mathrm{UNSUPPORTED}),
    & o \notin \mathcal C.\operatorname{Operations}, \\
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

    Attributes:
        _adapter: 底层具体网络查询适配器实现。
        _case: 当前绑定的 Case 记录深拷贝。
        _capabilities: 系统已注册的只读能力注册表。
        _observations: 关联的全局观测记录存储库。
        _permissions: 只读权限与设备访问策略检查器。
    """

    def __init__(
        self,
        adapter: ReadGateway,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: ReadPermissionPolicy | None = None,
    ) -> None:
        self._adapter = adapter
        self._case = case.model_copy(deep=True)
        self._capabilities = capabilities
        self._observations = observations
        self._permissions = permissions or ReadPermissionPolicy(set(capabilities.operations))

    async def read(self, request: ReadRequest) -> ObservationRecord:
        r"""对请求进行门禁拦截、Schema 校验后异步执行网络只读查询。

        Args:
            request: 查询请求描述。

        Returns:
            统一格式化的 `ObservationRecord` 记录（包含成功或失败状态）。
        """
        request = request.model_copy(deep=True)
        try:
            if request.case_id != self._case.case_id:
                raise PermissionDenied("request belongs to a different case")
            self._permissions.check(self._case.task, request)
            self._capabilities.get(request.operation).validate_request(request)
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
            started = datetime.now(UTC)
            try:
                record = await self._read_adapter(request)
            finally:
                ended = datetime.now(UTC)
            record = record.model_copy(
                deep=True,
                update={
                    "collection_started_at": started,
                    "collection_ended_at": ended,
                },
            )

        self._observations.append_once(record)
        return record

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
            request=request,
        )
