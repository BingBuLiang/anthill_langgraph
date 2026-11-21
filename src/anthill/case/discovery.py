r"""Context Discovery 的运行：一次受准入的只读，和一轮有上限的发现。

**一次尝试的提交语义**

```text
准入（预留） ──► Gateway 执行 ──► ObservationRecord ──► 提交实际消耗
```

1. **观测记录出现即计费**：网关返回的失败（超时、权限拒绝、回显不可识别）也是一次
   真实的网络尝试，占用配额；只有“根本没派发出去”（网关抛异常、没有任何观测）才
   释放预留。
2. **执行成功不等于问题被回答**：`ObservationStatus.SUCCEEDED` 只说明通信与采集完成。
   本层不把“读到了什么”解释成上下文增量。
3. **本层不写业务状态**：不解释回显、不派生关系、不改 `ContextNeed.status`。
   这三件事属于 P3-C（Observation → Evidence → Relation → Need Evaluation）。

**一轮发现为什么有上限**

`max_reads` 是 Host 对本轮的硬上限。达到上限后剩余需求记为 `deferred`：既不占额度，
也不判 `BLOCKED`——预算耗尽不是“无路可走”，那是 P3-D 的判定。

**为什么需求状态不参与过滤**

`BLOCKED` 不是终态（授权、能力或实验环境恢复后可以回到 `ACTIVE`）。本层对每条未终态
需求都重新规划一次；规划是只读的，真正花额度的是执行。是否需要“不再重试”的判定，
由 P3-D 依据进度与预算决定，而不是在这里用一次硬编码过滤代替。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Self

from pydantic import Field, model_validator

from anthill.case.admission import (
    DiscoveryAdmission,
    DiscoveryAdmissionStatus,
    admit_discovery,
)
from anthill.case.budget import BudgetLedger
from anthill.case.discovery_planning import plan_context_discovery
from anthill.case.inventory import AttestedInventory
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import CaseContext
from anthill.contracts.discovery import DiscoveryPlanStatus
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import NetworkContextView
from anthill.network.gateway import ReadGateway


class DiscoveryExecution(StrictModel):
    r"""一条需求的一次发现执行结果 $e=(n,a,o,\beta)$。

    **不变量**

    1. **只有被准入的需求才会被执行**：

       \[
       o\neq\bot \iff a.\text{status}=\mathrm{ADMITTED};
       \]

    2. **有观测就有消耗**：`committed` 非空当且仅当 `observation` 存在；
    3. **执行结果不携带结论**：它只有观测引用，没有证据、关系或需求状态。

    Attributes:
        need_id: 被推进的需求身份。
        admission: 本次准入判定（含请求与预留键）。
        observation: 网关记录的观测；未执行时为空。
        committed: 本次实际提交的资源消耗。
    """

    need_id: str = Field(min_length=1)
    admission: DiscoveryAdmission
    observation: ObservationRecord | None = None
    committed: dict[BudgetResource, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def observation_matches_admission(self) -> Self:
        r"""观测与准入必须同时出现或同时缺席（见类文档不变量 1、2）。"""
        if self.observation is None:
            if self.committed:
                raise ValueError("an execution without an observation cannot charge budget")
            if self.admission.admitted:
                raise ValueError("an admitted discovery must record its observation")
            return self
        if not self.admission.admitted:
            raise ValueError("a refused discovery cannot have an observation")
        if not self.committed:
            raise ValueError("a recorded observation must charge its reservation")
        return self

    @property
    def admitted(self) -> bool:
        r"""本次是否进入执行。"""
        return self.admission.admitted

    @property
    def succeeded(self) -> bool:
        r"""网关是否成功完成采集（$\text{status}=\mathrm{SUCCEEDED}$）。

        成功只说明“这次读到了”，不说明需求已被回答。
        """
        return (
            self.observation is not None
            and self.observation.status is ObservationStatus.SUCCEEDED
        )

    @property
    def observation_ref(self) -> str | None:
        r"""观测记录引用；未执行时为空。"""
        return None if self.observation is None else self.observation.observation_id


class DiscoverySkip(StrictModel):
    r"""一条需求在本轮没有被执行的原因。

    Attributes:
        need_id: 被跳过的需求身份。
        plan_status: 规划停在哪一步。
        admission_status: 规划给出可执行候选后，准入拒绝的原因；否则为空。
        detail: 供人工复核的一句话说明。
    """

    need_id: str = Field(min_length=1)
    plan_status: DiscoveryPlanStatus
    admission_status: DiscoveryAdmissionStatus | None = None
    detail: str = ""

    @model_validator(mode="after")
    def admission_only_after_actionable_plan(self) -> Self:
        r"""只有规划给出可执行候选时才可能被准入拒绝。"""
        if (
            self.admission_status is not None
            and self.plan_status is not DiscoveryPlanStatus.OPTIONS_AVAILABLE
        ):
            raise ValueError(
                "admission is only reached when the plan has an actionable candidate"
            )
        return self


class DiscoveryPass(StrictModel):
    r"""一轮受控发现的整体结果。

    **它是一轮，不是一次结论**

    一轮可能什么都读不到（全部被跳过），也可能读到若干条观测。无论哪种情况，需求
    状态、关系视图与证据账本都可能原封不动——这正是本阶段要如实暴露的事实。

    Attributes:
        case_id: 所属 Case。
        reads: 本轮实际发生的只读次数；等于执行条目数。
        executions: 被执行的需求，按需求在 `CaseContext` 中的顺序。
        skips: 计划或准入阶段就被拦下的需求。
        deferred: 因本轮读取上限而未尝试的需求身份。
    """

    case_id: str = Field(min_length=1)
    reads: int = Field(default=0, ge=0)
    executions: tuple[DiscoveryExecution, ...] = ()
    skips: tuple[DiscoverySkip, ...] = ()
    deferred: tuple[str, ...] = ()

    @model_validator(mode="after")
    def counters_match_records(self) -> Self:
        r"""计数与记录一致，且同一条需求不会同时出现在执行、跳过与延后里。"""
        if self.reads != len(self.executions):
            raise ValueError("reads must equal the number of executions")
        executed = [execution.need_id for execution in self.executions]
        skipped = [skip.need_id for skip in self.skips]
        for label, ids in (("executed", executed), ("skipped", skipped)):
            if len(set(ids)) != len(ids):
                raise ValueError(f"a need cannot be {label} twice in one pass")
        if len(set(self.deferred)) != len(self.deferred):
            raise ValueError("deferred need ids must be unique")
        overlap = (set(executed) | set(skipped)) & set(self.deferred)
        if overlap:
            raise ValueError(
                "a need cannot be both attempted and deferred: " + ", ".join(sorted(overlap))
            )
        return self

    @property
    def observations(self) -> tuple[ObservationRecord, ...]:
        r"""本轮记录的观测（只含已执行的条目）。"""
        return tuple(
            execution.observation
            for execution in self.executions
            if execution.observation is not None
        )

    def execution_for(self, need_id: str) -> DiscoveryExecution | None:
        r"""按需求身份查找执行结果；没有执行过时返回 `None`。"""
        for execution in self.executions:
            if execution.need_id == need_id:
                return execution
        return None


async def execute_discovery(
    admission: DiscoveryAdmission,
    *,
    gateway: ReadGateway,
    budget: BudgetLedger,
) -> DiscoveryExecution:
    r"""执行一次已准入的只读查询，并按尝试提交预算。

    Args:
        admission: 准入判定；未准入时原样记录为一次未执行的结果。
        gateway: 只读网关；它负责最终记录观测（包括失败）。
        budget: 预算账本；本次预留键在这里提交。

    Returns:
        执行结果：观测引用与已提交消耗。

    Raises:
        ContractViolation: 准入判定声称被准入但缺少请求或预留键（不应发生）。
    """
    if not admission.admitted:
        return DiscoveryExecution(need_id=admission.need_id, admission=admission)

    request = admission.request
    key = admission.reservation_key
    if request is None or key is None:
        raise ContractViolation(
            f"admission for {admission.need_id} claims ADMITTED without a request"
        )

    try:
        observation = await gateway.read(request)
    except Exception:
        # 网关没有记录任何观测就失败：这不是一次网络尝试，释放预留而不是收费。
        budget.release(key)
        raise

    budget.commit(key, dict(admission.reserved))
    return DiscoveryExecution(
        need_id=admission.need_id,
        admission=admission,
        observation=observation,
        committed=dict(admission.reserved),
    )


async def run_context_discovery(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    context: CaseContext,
    network_view: NetworkContextView,
    ledger: InMemoryEvidenceLedger,
    capabilities: CapabilityRegistry,
    permissions: ReadPermissionPolicy,
    budget: BudgetLedger,
    gateway: ReadGateway,
    max_reads: int,
    inventory: AttestedInventory | None = None,
    query_scope: ReadScope | None = None,
    need_ids: Sequence[str] = (),
    request_id_prefix: str = "discovery",
) -> DiscoveryPass:
    r"""对未终态需求逐条规划、准入并（在预算内）执行一轮发现。

    **不做的事**：不解释回显、不派生关系、不改需求状态、不判定 `BLOCKED`。

    Args:
        case: 当前 Case；请求的 `case_id` 必须与之一致。
        scope: 当前调查范围 $\rho_t$。
        context: Case Context $N_t$；只读取未终态需求。
        network_view: 局部网络关系视图 $\widehat T_t$；用于判断需求是否已被回答。
        ledger: 证据账本 $\mathcal E_t$；同上。
        capabilities: 已注册只读能力集合。
        permissions: 只读授权策略。
        budget: 预算账本；准入预留，执行后提交。
        gateway: 只读网关。
        max_reads: 本轮最多执行几次只读；必须非负，0 表示只规划不执行。
        inventory: Host 核定的设备目录，用于解析目标设备身份。
        query_scope: 查询作用域（读模板属性）；为空时准入会给出 `MISSING_QUERY_SCOPE`。
        need_ids: 只处理这些需求；为空表示处理全部未终态需求。
        request_id_prefix: 请求身份前缀；`{前缀}:{need_id}` 作为本轮请求身份。

    Returns:
        本轮结果；需求顺序与 `CaseContext.needs` 一致。

    Raises:
        ValueError: `max_reads` 为负时。
    """
    if max_reads < 0:
        raise ValueError("max_reads must be non-negative")

    wanted = set(need_ids)
    executions: list[DiscoveryExecution] = []
    skips: list[DiscoverySkip] = []
    deferred: list[str] = []
    for need in context.open_needs:
        if wanted and need.need_id not in wanted:
            continue
        if len(executions) >= max_reads:
            deferred.append(need.need_id)
            continue

        plan = plan_context_discovery(
            need,
            network_view=network_view,
            ledger=ledger,
            scope=scope,
            task=case.task,
            capabilities=capabilities,
            inventory=inventory,
        )
        if plan.status is not DiscoveryPlanStatus.OPTIONS_AVAILABLE:
            skips.append(
                DiscoverySkip(
                    need_id=need.need_id, plan_status=plan.status, detail=plan.detail
                )
            )
            continue

        decision = admit_discovery(
            plan,
            scope=scope,
            task=case.task,
            capabilities=capabilities,
            permissions=permissions,
            budget=budget,
            request_id=f"{request_id_prefix}:{need.need_id}",
            query_scope=query_scope,
        )
        if not decision.admitted:
            skips.append(
                DiscoverySkip(
                    need_id=need.need_id,
                    plan_status=plan.status,
                    admission_status=decision.status,
                    detail=decision.detail,
                )
            )
            continue

        executions.append(
            await execute_discovery(decision, gateway=gateway, budget=budget)
        )

    return DiscoveryPass(
        case_id=case.case_id,
        reads=len(executions),
        executions=tuple(executions),
        skips=tuple(skips),
        deferred=tuple(deferred),
    )


__all__ = [
    "DiscoveryExecution",
    "DiscoveryPass",
    "DiscoverySkip",
    "execute_discovery",
    "run_context_discovery",
]
