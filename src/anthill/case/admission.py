r"""Host Admission：把一项发现候选变成一次付得起、可审计的只读请求。

**它在链路里的位置**

```text
N_t ──规划──► DiscoveryPlan ──本模块──► ReadRequest ──Gateway──► Observation
```

规划已经回答了“哪项能力提供这类观测、参数能不能补齐、目标在不在足迹与授权内”。
准入在这里只回答 Host 才能回答的问题：

1. **作用域从哪来**：`ReadScope` 不是需求属性，而是**读模板**的属性。缺省时一律
   留缺口，不从“设备默认值”推断；
2. **操作是否被显式拒绝**：规划只看设备维度，`TaskContract.denied_operations`
   只能在拿到操作标识之后判；
3. **这一发请求付不付得起**：按**尝试**预留预算（`BudgetResource.NETWORK_READ`），
   读取失败也占用配额，否则失败重试就是免费的，后续“无进展检测”失去成本约束；
4. **请求身份是否已用过**：预留键一旦提交或释放就不可复用，这里把它翻译成一个明确
   的准入状态，而不是让账本抛契约异常。

**为什么再检查一次足迹与授权**

计划可能来自更早的范围版本，也可能是上一次规划留下的候选。准入不假设上游已经过滤
干净：它自己再判“在足迹内、在可读授权内”。空足迹因此在两层都拿不到设备级读权限——
这正是 `DISCOVERY_REQUIRED` 不能变成“可以读任何设备”的地方。

**它不做什么**

- 不发起查询：执行与预算提交属于 `anthill.case.discovery`；
- 不解释回显、不派生关系、不改 `ContextNeed.status`；
- 不比较“哪条候选更值得查”。候选顺序是确定性排序（按操作标识），收益判断属于
  General Diagnosis 的优先级排序，不是 Host 的合法性问题。准入只保证“这一次合法
  且付得起”。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from anthill.case.budget import BudgetLedger
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.base import StrictModel
from anthill.contracts.case import TaskContract
from anthill.contracts.discovery import DiscoveryCandidate, DiscoveryPlan, DiscoveryPlanStatus
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope
from anthill.network.capabilities import CapabilityRegistry

DEVICE_PARAMETER = "device"
r"""设备在参数约定中的键名：它被提升为 `ReadRequest.device`，不再重复进 `args`。"""

DEFAULT_READ_COST: Mapping[BudgetResource, int] = {BudgetResource.NETWORK_READ: 1}
r"""一次只读尝试的默认成本：一次网络读取配额。

它是“尝试”的价格，不是“成功回显”的价格。
"""


class DiscoveryAdmissionStatus(StrEnum):
    r"""一次准入判定停在哪一步。

    | 取值 | 含义 | 下一步 |
    | --- | --- | --- |
    | `ADMITTED` | 候选已变成一次合法请求并预留了预算 | 交给 Gateway 执行 |
    | `NO_ACTIONABLE_CANDIDATE` | 计划没有可执行候选 | 看计划状态，不要重试 |
    | `INCOMPLETE_CANDIDATE` | 候选缺设备身份或操作参数 | 先补对象身份，禁止猜 |
    | `UNSUPPORTED_OPERATION` | 候选引用了未注册/未获支持的操作 | 注册能力或改契约 |
    | `MISSING_QUERY_SCOPE` | 没有可用的查询作用域 | 由 Host 提供模板作用域 |
    | `OUT_OF_SCOPE_TARGET` | 目标不在当前足迹内 | 先扩域 |
    | `UNAUTHORIZED_TARGET` | 设备或操作不在授权内 | 需要授权变更 |
    | `INVALID_REQUEST` | 请求不满足能力 Schema | 修请求构造，不是重试 |
    | `BUDGET_EXHAUSTED` | 预留失败：配额不足 | 提预算或停止 |
    | `ALREADY_REQUESTED` | 该请求身份的预留键已提交或已释放 | 不要重复付费 |

    两个“失败”方向必须分开：`OUT_OF_SCOPE_TARGET` 由 Host 扩域就能解决，
    `UNAUTHORIZED_TARGET` 必须改任务契约；把它们合并成“拒绝”会让调用方无从下手。
    """

    ADMITTED = "ADMITTED"
    NO_ACTIONABLE_CANDIDATE = "NO_ACTIONABLE_CANDIDATE"
    INCOMPLETE_CANDIDATE = "INCOMPLETE_CANDIDATE"
    UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
    MISSING_QUERY_SCOPE = "MISSING_QUERY_SCOPE"
    OUT_OF_SCOPE_TARGET = "OUT_OF_SCOPE_TARGET"
    UNAUTHORIZED_TARGET = "UNAUTHORIZED_TARGET"
    INVALID_REQUEST = "INVALID_REQUEST"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    ALREADY_REQUESTED = "ALREADY_REQUESTED"


class DiscoveryAdmission(StrictModel):
    r"""一次准入判定的结果 $a=(\text{status}, q, \kappa, \beta)$。

    **不变量**

    1. **只有被准入的判定才携带请求**：

       \[
       \text{status}=\mathrm{ADMITTED}
       \iff q\neq\bot \ \land\ \kappa\neq\bot\ \land\ \beta\neq\varnothing .
       \]

       被拒绝的判定必须没有 `request`：一个“没被准入但带着请求”的结果，很容易被
       下游误当成可以执行的查询。
    2. **预留必须写明金额**：`reserved` 非空且每个金额为正；它与
       `reservation_key` 一起构成“这次准入占用了多少额度”的唯一记录。
    3. **说明不代替状态**：`detail` 只供人工复核，不参与任何判定。

    Attributes:
        need_id: 被推进的需求身份。
        case_id: 所属 Case。
        status: 准入判定结果。
        operation: 被准入的只读操作标识；未准入时为空。
        request: 构造出的只读请求；未准入时为空。
        reservation_key: 预算预留的幂等键；未准入时为空。
        reserved: 本次预留的资源金额。
        detail: 供人工复核的一句话说明。
    """

    need_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    status: DiscoveryAdmissionStatus
    operation: str | None = None
    request: ReadRequest | None = None
    reservation_key: str | None = None
    reserved: dict[BudgetResource, int] = Field(default_factory=dict)
    detail: str = ""

    @model_validator(mode="after")
    def admitted_requires_request_and_reservation(self) -> Self:
        r"""被准入 ⟺ 请求、预留键与预留金额同时存在（见类文档不变量 1、2）。"""
        pieces_present = (
            self.operation is not None
            and self.request is not None
            and self.reservation_key is not None
        )
        if self.status is DiscoveryAdmissionStatus.ADMITTED:
            if not pieces_present or not self.reserved:
                raise ValueError("an admitted discovery needs a request and a reservation")
            if any(amount <= 0 for amount in self.reserved.values()):
                raise ValueError("a reservation amount must be positive")
        elif pieces_present or self.reserved:
            raise ValueError("a refused discovery must not carry a request or a reservation")
        return self

    @property
    def admitted(self) -> bool:
        r"""是否已获准入：$\text{status}=\mathrm{ADMITTED}$。"""
        return self.status is DiscoveryAdmissionStatus.ADMITTED


def reservation_key(case_id: str, request_id: str) -> str:
    r"""预算预留键：同一 Case 内由请求身份唯一确定。

    键里带 `case_id` 是为了让不同 Case 的同名请求不会互相顶掉额度；不带时间戳是
    为了让“同一个请求身份重复准入”变成可检测的 `ALREADY_REQUESTED`，而不是悄悄
    再花一次钱。
    """
    return f"network-read:{case_id}:{request_id}"


def build_discovery_request(
    candidate: DiscoveryCandidate,
    *,
    case_id: str,
    request_id: str,
    query_scope: ReadScope,
) -> ReadRequest:
    r"""把一项候选展开成一次具体的只读请求。

    设备从 `target_device` 提升为 `ReadRequest.device`，其余已绑定参数原样进入
    `args`（设备键不重复出现）。缺设备或缺参数一律抛错：这个函数**不补默认值**。

    Args:
        candidate: 已通过足迹/授权过滤的候选。
        case_id: 请求所属 Case。
        request_id: 请求身份；同时是预算预留的幂等依据。
        query_scope: 规范化查询作用域（来自读模板，不是需求）。

    Returns:
        可直接交给能力校验与 Gateway 的请求。

    Raises:
        ContractViolation: 候选缺目标设备，或仍有未补齐的操作参数。
    """
    if candidate.target_device is None:
        raise ContractViolation("candidate has no target device")
    if not candidate.actionable:
        raise ContractViolation(
            "candidate is missing parameters: " + ", ".join(candidate.unbound_parameters)
        )
    args = {
        name: value
        for name, value in candidate.bound_parameters.items()
        if name != DEVICE_PARAMETER
    }
    return ReadRequest(
        request_id=request_id,
        case_id=case_id,
        device=candidate.target_device,
        operation=candidate.operation,
        scope=query_scope,
        args=args,
    )


def admit_discovery(
    plan: DiscoveryPlan,
    *,
    scope: InvestigationScope,
    task: TaskContract,
    capabilities: CapabilityRegistry,
    permissions: ReadPermissionPolicy,
    budget: BudgetLedger,
    request_id: str,
    query_scope: ReadScope | None = None,
    cost: Mapping[BudgetResource, int] | None = None,
) -> DiscoveryAdmission:
    r"""对一份计划做准入：选定候选、构造请求、校验授权与 Schema、预留预算。

    **判定顺序**（先便宜后昂贵，先授权后付费）

    1. 计划是否停在“有可执行候选”（否则连请求都不该构造）；
    2. 候选是否完整（设备身份与参数）；
    3. 能力是否注册、作用域是否可确定；
    4. 目标是否在足迹内、设备与操作是否获授权、请求是否符合能力 Schema；
    5. 请求身份是否已用过、预算是否够——只有前面全通过才占用额度。

    Args:
        plan: 规划结果；只读取 `status`、候选与 `detail`。
        scope: 当前调查范围 $\rho_t$，用于复核足迹。
        task: 冻结的任务契约；用于设备/操作授权与可读集合。
        capabilities: 已注册只读能力集合。
        permissions: 只读授权策略；显式拒绝操作在这里生效。
        budget: 预算账本；准入成功会预留 `cost`。
        request_id: 请求身份；必须是调用方选定且可复现的标识。
        query_scope: 查询作用域；省略表示当前没有可用的模板作用域。
        cost: 本次尝试的资源成本；默认一次网络读取。

    Returns:
        准入判定；`ADMITTED` 时携带请求、预留键与实际预留金额。

    Raises:
        ContractViolation: 计划与范围不属于同一 Case（`SCOPE_CASE_MISMATCH`）时；
            这是调用方的装配错误，不是“这次发现被拒绝”。
    """
    if plan.case_id != scope.case_id:
        raise ContractViolation(
            f"SCOPE_CASE_MISMATCH: plan {plan.need_id} is in {plan.case_id}, "
            f"scope is in {scope.case_id}"
        )

    def refuse(status: DiscoveryAdmissionStatus, detail: str) -> DiscoveryAdmission:
        return DiscoveryAdmission(
            need_id=plan.need_id, case_id=plan.case_id, status=status, detail=detail
        )

    if plan.status is not DiscoveryPlanStatus.OPTIONS_AVAILABLE:
        return refuse(
            DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE,
            f"plan stopped at {plan.status.value}: {plan.detail}",
        )
    candidate = plan.next_action
    if candidate is None:
        return refuse(
            DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE,
            "plan reports options but none is actionable",
        )
    if not candidate.actionable:
        return refuse(
            DiscoveryAdmissionStatus.INCOMPLETE_CANDIDATE,
            f"{candidate.operation} still misses: "
            + ", ".join(candidate.unbound_parameters or (DEVICE_PARAMETER,)),
        )

    try:
        capability = capabilities.get(candidate.operation)
    except UnsupportedCapability:
        return refuse(
            DiscoveryAdmissionStatus.UNSUPPORTED_OPERATION,
            f"{candidate.operation} is not registered; registering it is required",
        )

    if query_scope is None:
        return refuse(
            DiscoveryAdmissionStatus.MISSING_QUERY_SCOPE,
            f"{candidate.operation} needs an explicit query scope; "
            "the host must supply the read template's scope, not guess a device default",
        )

    device = candidate.target_device
    if device is None:  # 防御：`actionable` 已保证设备存在，这里不假设不会退化。
        return refuse(
            DiscoveryAdmissionStatus.INCOMPLETE_CANDIDATE,
            f"{candidate.operation} has no target device",
        )
    if not scope.ready:
        return refuse(
            DiscoveryAdmissionStatus.OUT_OF_SCOPE_TARGET,
            f"scope is {scope.readiness.value}; device reads require a ready scope",
        )
    if not scope.observes(device):
        return refuse(
            DiscoveryAdmissionStatus.OUT_OF_SCOPE_TARGET,
            f"{device} is outside the current footprint; a scope revision is required",
        )

    request = build_discovery_request(
        candidate, case_id=plan.case_id, request_id=request_id, query_scope=query_scope
    )
    try:
        permissions.check(task, request)
    except PermissionDenied as exc:
        return refuse(
            DiscoveryAdmissionStatus.UNAUTHORIZED_TARGET, f"{exc} ({candidate.operation})"
        )
    except UnsupportedCapability:
        return refuse(
            DiscoveryAdmissionStatus.UNSUPPORTED_OPERATION,
            f"{candidate.operation} is not supported by the read policy",
        )
    try:
        capability.validate_request(request)
    except ContractViolation as exc:
        return refuse(
            DiscoveryAdmissionStatus.INVALID_REQUEST,
            f"{candidate.operation} rejects the constructed request: {exc}",
        )

    key = reservation_key(plan.case_id, request_id)
    if key in budget.completed or key in budget.released:
        # 账本不允许复用已提交/已释放的键；这里翻译成准入状态，而不是抛异常。
        return refuse(
            DiscoveryAdmissionStatus.ALREADY_REQUESTED,
            f"request {request_id} was already charged or released; "
            "reuse of an idempotency key is not a new read",
        )
    price = dict(cost or DEFAULT_READ_COST)
    try:
        budget.reserve(key, price)
    except BudgetExceeded as exc:
        return refuse(
            DiscoveryAdmissionStatus.BUDGET_EXHAUSTED,
            f"cannot afford {candidate.operation} on {device}: {exc}",
        )

    return DiscoveryAdmission(
        need_id=plan.need_id,
        case_id=plan.case_id,
        status=DiscoveryAdmissionStatus.ADMITTED,
        operation=candidate.operation,
        request=request,
        reservation_key=key,
        reserved=price,
        detail=(
            f"{candidate.operation} on {device} "
            f"({request.scope.vrf}/{request.scope.afi_safi}) admitted; "
            f"budget reserved under {key}"
        ),
    )


__all__ = [
    "DEFAULT_READ_COST",
    "DEVICE_PARAMETER",
    "DiscoveryAdmission",
    "DiscoveryAdmissionStatus",
    "admit_discovery",
    "build_discovery_request",
    "reservation_key",
]
