r"""Context Discovery 的运行：一次受准入的只读，和一轮有上限的发现。

**一次尝试的提交语义**

```text
准入（预留） ──► Gateway 执行 ──► ObservationRecord ──► 提交实际消耗
                                      │
                                      ▼
                         Evidence ──► Relation ──► Need Assessment
```

1. **观测记录出现即计费**：网关返回的失败（超时、权限拒绝、回显不可识别）也是一次
   真实的网络尝试，占用配额；只有“根本没派发出去”（网关抛异常、没有任何观测）才
   释放预留。
2. **执行成功不等于问题被回答**：`ObservationStatus.SUCCEEDED` 只说明通信与采集完成。
   证据、关系与需求回答是随后三个**独立**提交：

   \[
   \text{observation}\ \neq\ \text{evidence}\ \neq\ \text{relation}\ \neq\ \text{resolved need}.
   \]

3. **只提交可信增量**：解释失败只留缺口，不伪造证据；关系必须引用真实
   `evidence_id`；需求只在评估为 `SUFFICIENT` 时才进入 `RESOLVED`。本层不判
   `BLOCKED`；阻塞由本轮规划与实际可用路径决定。

**一轮发现为什么有上限**

`max_reads` 是 Host 对本轮只读的硬上限。规划本身不花额度，因此每一条需求都会先规划：
已被现有上下文回答的需求直接提交回答；需要新读取但额度已用完的需求记为 `deferred`。
`deferred` 留给后续轮次；账本准入失败单独记录。

**跨轮重试**

调用方传入上一轮结果后，Host 复用同一调查条件下的查询结果；相同查询每轮最多派发一次。
单次临时失败可重试，连续相同结果且没有新增材料时，改用其它候选或记录阻塞。

"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from time import monotonic
from typing import Protocol, Self

from pydantic import Field, model_validator

from anthill.case.admission import (
    DiscoveryAdmission,
    DiscoveryAdmissionStatus,
    admit_discovery,
    build_discovery_request,
)
from anthill.case.budget import BudgetLedger
from anthill.case.context import activate_context_need, add_context_needs, block_context_need
from anthill.case.discovery_planning import plan_context_discovery
from anthill.case.discovery_progress import (
    DiscoveryAttempt,
    DiscoveryProgress,
    new_evidence_refs,
    new_relation_refs,
    query_key,
    record_attempt,
)
from anthill.case.inventory import AttestedInventory
from anthill.case.need_evaluation import (
    ContextNeedAssessment,
    evaluate_context_need,
    resolve_need_if_sufficient,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.scoping import block_discovery_scope
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import (
    CaseContext,
    ContextBlockReason,
    ContextNeed,
    ContextNeedOrigin,
    ContextNeedStatus,
)
from anthill.contracts.discovery import DiscoveryPlanStatus
from anthill.contracts.enums import (
    BudgetResource,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation, ObservationProcessingError
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import (
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import (
    EvidenceInvalidation,
    InMemoryEvidenceLedger,
    supersede_stale_evidence,
)
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import NetworkContextView, register_relations
from anthill.network.derivation import DerivationGap, relations_from_observation_evidence
from anthill.network.gateway import GatekeepingReadGateway, ReadGateway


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


class DiscoveryIncrement(StrictModel):
    r"""一条观测提交后的可信上下文增量。

    **四个独立事实，不合并成一个“成功”**

    | 字段 | 回答什么 | 它**不**证明什么 |
    | --- | --- | --- |
    | `evidence_status` / `evidence_refs` | 回显是否被解释成证据 | 不证明需求已被回答 |
    | `relation_refs` | 从证据派生了哪些关系 | 不证明关系覆盖完整 |
    | `assessment` | 当前上下文是否足以回答这条需求 | 不自动等于 `RESOLVED` |
    | `processing_error` | 解释为什么中断 | 不证明对象不存在 |

    **关系必须有证据**

    `relation_refs` 非空时 `evidence_refs` 必须非空：关系记录可以引用
    `observation:<id>` 展示，但发现提交层只登记能被需求评估当作可信材料的
    `OBSERVATION_DERIVED` 关系。没有证据时宁可留 `NO_EVIDENCE` 缺口。

    Attributes:
        need_id: 本次执行推进的需求身份。
        observation_id: 证据与关系的来源观测身份。
        evidence_status: 解释器给出的取证状态。
        evidence_refs: 写入账本的证据身份。
        relation_refs: 本次观测派生出的全部关系记录身份（含已存在的幂等记录）。
        added_relation_refs: 其中本轮真正追加进视图的关系记录身份。
        derivation_gaps: 没有派生出关系的原因；缺口不是“关系不存在”。
        processing_error: 观测无法解释时的原因；此时没有证据与关系。
        assessment: 提交后用当前视图与账本做的需求评估；`None` 表示未评估。
    """

    need_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    evidence_status: EvidenceReadStatus
    evidence_refs: tuple[str, ...] = ()
    relation_refs: tuple[str, ...] = ()
    added_relation_refs: tuple[str, ...] = ()
    derivation_gaps: tuple[DerivationGap, ...] = ()
    processing_error: str | None = None
    assessment: ContextNeedAssessment | None = None

    @model_validator(mode="after")
    def increment_shape_is_consistent(self) -> Self:
        r"""证据、关系、错误与评估必须互相一致（见类文档）。"""
        for label, refs in (
            ("evidence", self.evidence_refs),
            ("relation", self.relation_refs),
        ):
            if len(set(refs)) != len(refs):
                raise ValueError(f"{label} refs must be unique")
        if not set(self.added_relation_refs) <= set(self.relation_refs):
            raise ValueError("added relations must be a subset of derived relations")
        if self.processing_error is not None:
            if self.evidence_status is not EvidenceReadStatus.ERROR:
                raise ValueError("a processing error must be recorded as ERROR")
            if self.evidence_refs or self.relation_refs:
                raise ValueError("a processing error cannot produce evidence or relations")
        if self.evidence_refs:
            if self.evidence_status not in (
                EvidenceReadStatus.ACQUIRED,
                EvidenceReadStatus.INCOMPLETE,
            ):
                raise ValueError("evidence records require ACQUIRED or INCOMPLETE")
        elif self.evidence_status is EvidenceReadStatus.ACQUIRED:
            raise ValueError("ACQUIRED requires at least one evidence record")
        if self.relation_refs and not self.evidence_refs:
            raise ValueError("relations must be backed by evidence")
        if self.assessment is not None and self.assessment.need_id != self.need_id:
            raise ValueError("assessment belongs to a different need")
        return self


class DiscoveryResolutionCause(StrEnum):
    r"""一次需求回答的依据来自哪里。

    | 取值 | 含义 |
    | --- | --- |
    | `OBSERVATION` | 本次读取产生的证据直接支撑了回答 |
    | `CURRENT_CONTEXT` | 读取之前已有的目录 / 关系 / 证据已经足以回答 |
    """

    OBSERVATION = "OBSERVATION"
    CURRENT_CONTEXT = "CURRENT_CONTEXT"


class DiscoveryResolution(StrictModel):
    r"""一条在本轮真正提交为 `RESOLVED` 的需求。

    **为什么单独记录**

    “读到观测”与“需求被回答”是两件事，零次读取也可能回答一条需求（设备目录已经
    给出对象身份，或前一条读取的关系已足够）。记录 `cause` 让展示层能区分
    “这次读出来的答案”与“本来就能回答、本轮才提交”。

    Attributes:
        need_id: 被回答的需求身份。
        cause: 回答依据来自本次观测还是已有上下文。
        resolution_refs: 写入 `ContextNeed.resolution_refs` 的可信材料引用。
        observation_id: `cause=OBSERVATION` 时的来源观测；否则为空。
    """

    need_id: str = Field(min_length=1)
    cause: DiscoveryResolutionCause
    resolution_refs: tuple[str, ...] = Field(min_length=1)
    observation_id: str | None = None

    @model_validator(mode="after")
    def cause_matches_observation(self) -> Self:
        r"""只有“本次观测回答”才携带观测身份，避免把旧证据说成本次读取的成果。"""
        if len(set(self.resolution_refs)) != len(self.resolution_refs):
            raise ValueError("resolution refs must be unique")
        if self.cause is DiscoveryResolutionCause.OBSERVATION:
            if self.observation_id is None:
                raise ValueError("an observation-backed resolution needs its observation")
        elif self.observation_id is not None:
            raise ValueError("a current-context resolution must not claim an observation")
        return self


class DiscoveryPass(StrictModel):
    r"""一轮受控发现的整体结果，以及它真正提交的上下文增量。

    **它是一轮，不是一次结论**

    一轮可能什么都读不到（全部被跳过），也可能读到若干条观测。无论哪种情况，
    需求状态、关系视图与证据账本都可能原封不动——这正是本阶段要如实暴露的事实。
    反过来，一次成功读取也可能只产生证据而没有关系，或有关联关系却仍不足以回答
    需求；`increments` 逐条保留这些差别。

    Attributes:
        case_id: 所属 Case。
        round_number: 延续同一次调查时递增的轮次。
        scope: 本轮结束时的范围版本。
        attempts: 可带到续轮的查询策略记录。
        progress: 本轮新增材料、状态变化与剩余缺口。
        reads: 本轮实际发生的只读次数；等于执行条目数。
        executions: 被执行的需求，按需求在 `CaseContext` 中的顺序。
        increments: 每条有观测的执行对应的提交记录，按执行顺序。
        skips: 计划或准入阶段就被拦下的需求。
        deferred: 因本轮读取上限而未尝试的需求身份。
        resolutions: 本轮真正提交为 `RESOLVED` 的需求。
        context: 本轮提交后的 Case Context $N_t$；没有提交时与输入相同。
        network_view: 本轮登记后的关系视图 $\widehat T_t$；没有新增时版本不变。
    """

    case_id: str = Field(min_length=1)
    round_number: int = Field(default=1, ge=1)
    scope: InvestigationScope | None = None
    attempts: tuple[DiscoveryAttempt, ...] = ()
    progress: DiscoveryProgress = Field(default_factory=DiscoveryProgress)
    reads: int = Field(default=0, ge=0)
    executions: tuple[DiscoveryExecution, ...] = ()
    increments: tuple[DiscoveryIncrement, ...] = ()
    skips: tuple[DiscoverySkip, ...] = ()
    deferred: tuple[str, ...] = ()
    resolutions: tuple[DiscoveryResolution, ...] = ()
    context: CaseContext
    network_view: NetworkContextView

    @model_validator(mode="after")
    def counters_match_records(self) -> Self:
        r"""计数、提交记录与需求状态必须互相一致。"""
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
        if self.scope is not None and self.scope.case_id != self.case_id:
            raise ValueError("the committed scope belongs to a different case")
        if len({attempt.query_key for attempt in self.attempts}) != len(self.attempts):
            raise ValueError("attempts must have unique query keys")
        if self.context.case_id != self.case_id:
            raise ValueError("the committed context belongs to a different case")
        if self.network_view.case_id != self.case_id:
            raise ValueError("the committed network view belongs to a different case")

        observed = {
            execution.need_id: execution.observation
            for execution in self.executions
            if execution.observation is not None
        }
        increments = {increment.need_id: increment for increment in self.increments}
        if len(increments) != len(self.increments):
            raise ValueError("a need cannot have two increments in one pass")
        if set(increments) != set(observed):
            raise ValueError("every observed execution needs exactly one increment")
        for need_id, observation in observed.items():
            if observation is None:  # pragma: no cover - dict 构造已排除
                continue
            if increments[need_id].observation_id != observation.observation_id:
                raise ValueError("increment must cite the observation it came from")

        resolutions = [resolution.need_id for resolution in self.resolutions]
        if len(set(resolutions)) != len(resolutions):
            raise ValueError("a need cannot be resolved twice in one pass")
        if set(resolutions) & set(self.deferred):
            raise ValueError("a deferred need cannot be resolved in the same pass")
        if set(resolutions) & set(skipped):
            raise ValueError("a skipped need cannot be resolved in the same pass")
        for resolution in self.resolutions:
            need = self.context.need(resolution.need_id)
            if need is None or need.status is not ContextNeedStatus.RESOLVED:
                raise ValueError("a resolution must be committed in the pass context")
            if need.resolution_refs != resolution.resolution_refs:
                raise ValueError("resolution refs must match the committed context")
            if resolution.cause is DiscoveryResolutionCause.OBSERVATION:
                increment = increments.get(resolution.need_id)
                if (
                    increment is None
                    or increment.observation_id != resolution.observation_id
                ):
                    raise ValueError(
                        "an observation-backed resolution needs the matching increment"
                    )
        sufficient = {
            increment.need_id
            for increment in self.increments
            if increment.assessment is not None and increment.assessment.sufficient
        }
        missing = sufficient - set(resolutions)
        if missing:
            raise ValueError(
                "a sufficient assessment must be committed as a resolution: "
                + ", ".join(sorted(missing))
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

    def increment_for(self, need_id: str) -> DiscoveryIncrement | None:
        r"""按需求身份查找提交记录；没有观测时返回 `None`。"""
        for increment in self.increments:
            if increment.need_id == need_id:
                return increment
        return None


async def execute_discovery(
    admission: DiscoveryAdmission,
    *,
    gateway: ReadGateway,
    budget: BudgetLedger,
    timeout_seconds: float | None = None,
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
        observation = (
            await gateway.read(request)
            if timeout_seconds is None or not isinstance(gateway, GatekeepingReadGateway)
            else await gateway.read(request, timeout_seconds=timeout_seconds)
        )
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


@dataclass(frozen=True, slots=True)
class DiscoveryCommit:
    r"""一次执行提交后的完整结果：增量记录 + 新上下文 + 新视图。

    三个返回值刻意分开：`increment` 是审计记录，`context` 与 `network_view`
    是新的权威状态。调用方不能只看 `increment.assessment.sufficient` 就假设
    需求已经推进——真正的状态以 `context` 与 `resolution` 为准。

    Attributes:
        increment: 本次观测的上下文增量。
        context: 提交后的 Case Context。
        network_view: 提交后的关系视图。
        resolution: 本次提交真正回答的需求；没有回答时为空。
        evidence: 本次提交写入账本的新证据记录（幂等追加）。
        invalidations: 本次提交触发的证据失效事件（仅在被**确认**的版本变化时非空；
            失效只追加，历史证据永远保留）。
    """

    increment: DiscoveryIncrement
    context: CaseContext
    network_view: NetworkContextView
    resolution: DiscoveryResolution | None = None
    evidence: tuple[EvidenceRecord, ...] = ()
    invalidations: tuple[EvidenceInvalidation, ...] = ()


class DiscoveryPersistence(Protocol):
    """Commit each executed read before the discovery loop publishes its result."""

    async def prepare_attempt(
        self,
        admission: DiscoveryAdmission,
        *,
        query_key: str,
        round_number: int,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> DiscoveryExecution | None: ...

    async def commit_attempt(
        self,
        execution: DiscoveryExecution,
        result: DiscoveryCommit,
        *,
        round_number: int,
        progress: DiscoveryProgress,
        attempt: DiscoveryAttempt,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> DiscoveryExecution: ...

    async def finish_round(
        self, result: DiscoveryPass, *, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None: ...


def commit_discovery(
    execution: DiscoveryExecution,
    *,
    need: ContextNeed,
    context: CaseContext,
    network_view: NetworkContextView,
    ledger: InMemoryEvidenceLedger,
    interpreter: ObservationInterpreter,
    inventory: AttestedInventory | None = None,
) -> DiscoveryCommit:
    r"""把一次已执行的观测提交为证据、关系与（可能的）需求回答。

    **提交顺序不可交换**

    ```text
    解释观测 ──► 追加证据 ──► 派生并登记关系 ──► 评估需求 ──► 仅 SUFFICIENT 才 RESOLVED
    ```

    先解释再派生，保证关系只引用真实证据；先登记关系再评估，保证评估看到的是
    提交后的视图；评估与提交分开，保证 `PARTIAL` / `INSUFFICIENT` 不会因为“读到了
    东西”而被写成 `RESOLVED`。

    **失败与缺口**

    - 解释失败（`ObservationProcessingError`）只记录 `processing_error`，不产生证据；
    - 没有证据时关系派生返回 `NO_EVIDENCE` 缺口，不拿 `observation:<id>` 冒充来源；
    - 执行失败（超时 / 权限拒绝 / 不支持）保留取证状态，但不产生负向结论；
    - 以上情况仍会评估一次需求，但评估结果通常停在未决，需求保持开放。

    Args:
        execution: 已执行并带有观测的发现结果。
        need: 本次执行推进的需求。
        context: 提交前的 Case Context。
        network_view: 提交前的关系视图。
        ledger: 证据账本；证据按 `evidence_id` 幂等追加。
        interpreter: 观测解释器。
        inventory: 设备目录；只参与对象身份类需求的评估。

    Returns:
        增量记录、提交后的上下文与视图，以及可能的回答记录。

    Raises:
        ContractViolation: 执行没有观测、请求缺失，或 Case 身份不一致。
    """
    observation = execution.observation
    request = execution.admission.request
    if observation is None or request is None:
        raise ContractViolation(
            f"OBSERVATION_REQUIRED: {execution.need_id} has no observation to commit"
        )
    if observation.case_id != context.case_id:
        raise ContractViolation(
            f"CASE_MISMATCH: observation {observation.observation_id} belongs to "
            f"{observation.case_id}, context belongs to {context.case_id}"
        )
    if need.case_id != context.case_id:
        raise ContractViolation(
            f"CASE_MISMATCH: need {need.need_id} belongs to {need.case_id}, "
            f"context belongs to {context.case_id}"
        )

    processing_error: str | None = None
    try:
        interpretation = interpreter.interpret_result(request, observation)
    except ObservationProcessingError as exc:
        evidence_status = EvidenceReadStatus.ERROR
        processing_error = str(exc)
        records = ()
    else:
        evidence_status = interpretation.status
        if observation.raw_archive_error or observation.normalization_status == "FAILED":
            processing_error = interpretation.error_code
        records = interpretation.records
        for record in records:
            ledger.append_once(record)
    # 生命周期回溯：新证据代表同一主体/能力的**确认**版本变化时，旧证据被取代。
    # 只在配置 digest / 状态 epoch 明确变化时发 `SUPERSEDED` 事件；无共同基线或
    # 单次上下文不匹配不在这里动历史。事件只追加，历史证据永远保留（账本默认查询
    # 仍会自动跳过已失效记录）。
    invalidation_events = supersede_stale_evidence(
        ledger,
        case_id=context.case_id,
        new_records=records,
        source=f"observation:{observation.observation_id}",
        recorded_at=observation.collected_at,
        observation=observation if processing_error is None else None,
    )

    evidence_refs = tuple(record.evidence_id for record in records)
    derivation = relations_from_observation_evidence(observation, records)
    registration = register_relations(network_view, derivation.relations)
    committed_view = registration.view

    assessment = evaluate_context_need(
        need,
        network_view=committed_view,
        ledger=ledger,
        inventory=inventory,
    )
    committed_context = resolve_need_if_sufficient(context, assessment)
    resolution: DiscoveryResolution | None = None
    if committed_context is not context:
        resolved_need = committed_context.need(need.need_id)
        if resolved_need is None:  # pragma: no cover - resolve 已核对身份
            raise ContractViolation(f"UNKNOWN_CONTEXT_NEED: {need.need_id}")
        cause = (
            DiscoveryResolutionCause.OBSERVATION
            if set(assessment.supporting_refs) & set(evidence_refs)
            else DiscoveryResolutionCause.CURRENT_CONTEXT
        )
        resolution = DiscoveryResolution(
            need_id=need.need_id,
            cause=cause,
            resolution_refs=resolved_need.resolution_refs,
            observation_id=(
                observation.observation_id
                if cause is DiscoveryResolutionCause.OBSERVATION
                else None
            ),
        )

    increment = DiscoveryIncrement(
        need_id=need.need_id,
        observation_id=observation.observation_id,
        evidence_status=evidence_status,
        evidence_refs=evidence_refs,
        relation_refs=tuple(relation.relation_id for relation in derivation.relations),
        added_relation_refs=registration.added,
        derivation_gaps=derivation.gaps,
        processing_error=processing_error,
        assessment=assessment,
    )
    return DiscoveryCommit(
        increment=increment,
        context=committed_context,
        network_view=committed_view,
        resolution=resolution,
        evidence=records,
        invalidations=invalidation_events,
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
    deadline: float | None = None,
    inventory: AttestedInventory | None = None,
    query_scope: ReadScope | None = None,
    need_ids: Sequence[str] = (),
    request_id_prefix: str = "discovery",
    previous: DiscoveryPass | None = None,
    persistence: DiscoveryPersistence | None = None,
    resumed_round: int | None = None,
    recovered_attempts: Sequence[DiscoveryAttempt] = (),
) -> DiscoveryPass:
    r"""对未终态需求逐条规划、准入、执行并提交一轮受控发现。

    **规划不花额度，提交也不等于读取**

    每条需求都会先规划一次。已被现有上下文回答的需求直接提交 `RESOLVED`；需要新
    读取但 `max_reads` 已用完的需求记为 `deferred`。因此零次读取也可能产生上下文
    增量（例如设备目录已经回答了对象身份），而一次成功读取也可能什么都没回答。

    规划或准入确定没有合法路径时记录阻塞。已尝试且仍有重试或替代查询的需求保持
    `ACTIVE`。Scope 的就绪状态按整个调查的可达性独立提交。

    Args:
        case: 当前 Case；请求的 `case_id` 必须与之一致。
        scope: 当前调查范围 $\rho_t$。
        context: Case Context $N_t$；只读取未终态需求。
        network_view: 局部网络关系视图 $\widehat T_t$；用于判断需求是否已被回答。
        ledger: 证据账本 $\mathcal E_t$；证据按身份幂等追加。
        capabilities: 已注册只读能力集合。
        permissions: 只读授权策略。
        budget: 预算账本；准入预留，执行后提交。
        gateway: 只读网关。
        max_reads: 本轮最多执行几次只读；必须非负，0 表示只规划与提交已有回答。
        inventory: Host 核定的设备目录，用于解析目标设备身份。
        query_scope: 查询作用域（读模板属性）；为空时准入会给出 `MISSING_QUERY_SCOPE`。
        need_ids: 只处理这些需求；为空表示处理全部未终态需求。
        request_id_prefix: 请求身份前缀；续轮请求身份另带轮次。
        previous: 上一轮结果；使用其 scope、context、network_view 和同一账本继续时，
            可以复用它的查询进展。条件改变且需重新采集时可用新前缀启动独立尝试。
        persistence: 配置后逐次提交发现结果，再公布本地证据和预算变更。
        resumed_round: 恢复后的新轮次，来自领域数据库。
        recovered_attempts: 恢复得到的查询策略历史。

    Returns:
        本轮结果，含提交后的 Case Context 与关系视图；需求顺序与
        `CaseContext.needs` 一致。

    Raises:
        ValueError: `max_reads` 为负时。
        ContractViolation: 执行提交时发现 Case / 观测身份不一致。
    """
    if max_reads < 0:
        raise ValueError("max_reads must be non-negative")

    if not (scope.case_id == context.case_id == network_view.case_id == case.case_id):
        raise ContractViolation("CASE_MISMATCH: discovery inputs belong to different cases")
    if previous is not None and previous.case_id != case.case_id:
        raise ContractViolation("CASE_MISMATCH: previous discovery belongs to a different case")

    if resumed_round is not None and (resumed_round < 1 or previous is not None):
        raise ValueError("resumed_round requires a positive round and no previous pass")
    round_number = resumed_round or (1 if previous is None else previous.round_number + 1)
    attempts = (
        {attempt.query_key: attempt for attempt in previous.attempts}
        if previous is not None and previous.scope == scope
        else {attempt.query_key: attempt for attempt in recovered_attempts}
    )
    attempted_this_round: set[str] = set()
    evidence_delta: list[str] = []
    relation_delta: list[str] = []
    config_epoch = None if inventory is None else inventory.config_epoch
    interpreter = ObservationInterpreter(capabilities)
    wanted = set(need_ids)
    executions: list[DiscoveryExecution] = []
    increments: list[DiscoveryIncrement] = []
    skips: list[DiscoverySkip] = []
    deferred: list[str] = []
    resolutions: list[DiscoveryResolution] = []
    current_context = context
    persisted_context = context
    current_view = network_view
    candidate_operations = (
        capabilities.operations & permissions.supported_operations & case.task.allowed_operations
    ) - permissions.denied_operations - case.task.denied_operations
    resolve_only = not any(capabilities.get(op).discovery_intents for op in candidate_operations)

    for need in context.open_needs:
        if wanted and need.need_id not in wanted:
            continue

        if resolve_only:
            current_context, resolution = _resolve_from_context(
                need, current_context, current_view, ledger, inventory,
            )
            if resolution is not None:
                resolutions.append(resolution)
            continue

        plan = plan_context_discovery(
            need,
            network_view=current_view,
            ledger=ledger,
            scope=scope,
            task=case.task,
            capabilities=capabilities,
            inventory=inventory,
        )
        if plan.status is DiscoveryPlanStatus.ALREADY_ANSWERED:
            current_context, resolution = _resolve_from_context(
                need, current_context, current_view, ledger, inventory
            )
            if resolution is not None:
                resolutions.append(resolution)
            continue
        if plan.status is not DiscoveryPlanStatus.OPTIONS_AVAILABLE:
            skips.append(
                DiscoverySkip(need_id=need.need_id, plan_status=plan.status, detail=plan.detail)
            )
            if plan.status not in {
                DiscoveryPlanStatus.NO_DETERMINISTIC_NEED,
                DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY,
            }:
                current_context = block_context_need(
                    current_context,
                    need.need_id,
                    reason=plan.detail,
                    code=_PLAN_BLOCK_REASONS[plan.status],
                )
            if plan.status is DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY:
                current_context = _add_identity_need(current_context, need)
            continue

        request_id = f"{request_id_prefix}:{need.need_id}"
        if round_number > 1:
            request_id = f"{request_id_prefix}:round:{round_number}:{need.need_id}"

        options = [
            (
                candidate,
                None
                if query_scope is None
                else query_key(
                    build_discovery_request(
                        candidate,
                        case_id=case.case_id,
                        request_id=request_id,
                        query_scope=query_scope,
                    ),
                    capabilities.get(candidate.operation),
                    config_epoch,
                    case.task.revision,
                ),
            )
            for candidate in plan.actionable
        ]
        # Fresh alternatives take precedence over retries of the same strategy.
        options.sort(key=lambda option: option[1] in attempts)
        refused: list[DiscoveryAdmission] = []
        refused_keys: set[str | None] = set()
        stopped: list[DiscoveryAttempt] = []
        shared_attempt = False
        decision = None
        key = None
        working_budget = budget if persistence is None else replace(budget)
        for candidate, candidate_key in options:
            history = None if candidate_key is None else attempts.get(candidate_key)
            if history is not None and history.stop_reason is not None:
                stopped.append(history)
                continue
            if candidate_key in attempted_this_round:
                shared_attempt = True
                continue
            if len(executions) >= max_reads or (
                deadline is not None and monotonic() >= deadline
            ):
                deferred.append(need.need_id)
                break
            admission = admit_discovery(
                plan.model_copy(update={"candidates": (candidate,)}),
                scope=scope,
                task=case.task,
                capabilities=capabilities,
                permissions=permissions,
                budget=working_budget,
                request_id=request_id,
                query_scope=query_scope,
            )
            if admission.admitted:
                decision, key = admission, candidate_key
                break
            refused.append(admission)
            refused_keys.add(candidate_key)
        if need.need_id in deferred:
            continue
        if decision is None or key is None:
            skip, code = _unavailable_need(need, refused, stopped, shared_attempt)
            skips.append(skip)
            if code is not None and code is not ContextBlockReason.NO_SUPPORTED_CAPABILITY:
                current_context = block_context_need(
                    current_context,
                    need.need_id,
                    reason=skip.detail,
                    code=code,
                )
            continue

        before_evidence = ledger.active_for_case(case.case_id)
        attempted_this_round.add(key)
        if persistence is not None:
            committed = await persistence.prepare_attempt(
                decision,
                query_key=key,
                round_number=round_number,
                evidence_before=before_evidence,
                budget_before=budget,
            )
            if committed is not None:
                # This caller has a stale round snapshot. Recover the authoritative Case.
                raise ContractViolation(f"DISCOVERY_ALREADY_COMMITTED: {committed.observation_ref}")
        execution = await execute_discovery(
            decision, gateway=gateway, budget=working_budget,
            timeout_seconds=None if deadline is None else max(0, deadline - monotonic()),
        )
        working_ledger = ledger if persistence is None else ledger.fork()
        commit = commit_discovery(
            execution,
            need=need,
            context=current_context,
            network_view=current_view,
            ledger=working_ledger,
            interpreter=interpreter,
            inventory=inventory,
        )
        fresh_evidence = new_evidence_refs(
            before_evidence, working_ledger.active_for_case(case.case_id)
        )
        fresh_relations = new_relation_refs(current_view, commit.network_view)
        current_context = commit.context
        current_view = commit.network_view
        observation = execution.observation
        if observation is None:  # An admitted execution always records an observation.
            raise ContractViolation(f"OBSERVATION_REQUIRED: {need.need_id}")
        attempt = record_attempt(
            key,
            observation,
            evidence_status=commit.increment.evidence_status,
            previous=attempts.get(key),
            gained_context=bool(fresh_evidence or fresh_relations or commit.resolution),
        )
        attempts[key] = attempt
        if commit.resolution is not None:
            resolutions.append(commit.resolution)
        elif attempt.stop_reason not in (None, ContextBlockReason.NO_SUPPORTED_CAPABILITY) and all(
            option_key == key
            or option_key in refused_keys
            or (option_key in attempts and attempts[option_key].stop_reason is not None)
            for _, option_key in options
        ):
            current_context = block_context_need(
                current_context,
                need.need_id,
                reason=attempt.detail,
                code=attempt.stop_reason,
            )
        else:
            current_context = activate_context_need(current_context, need.need_id)

        if persistence is not None:
            reservation = decision.reservation_key
            if reservation is None:
                raise ContractViolation(f"RESERVATION_REQUIRED: {need.need_id}")
            await persistence.commit_attempt(
                execution,
                replace(commit, context=current_context),
                round_number=round_number,
                attempt=attempt,
                progress=_discovery_progress(
                    persisted_context,
                    current_context,
                    evidence_refs=fresh_evidence,
                    relation_refs=fresh_relations,
                ),
                evidence_before=before_evidence,
                budget_before=budget,
            )
            for record in commit.evidence:
                ledger.append_once(record)
            budget.reserve(reservation, dict(decision.reserved))
            budget.commit(reservation, dict(execution.committed))
            persisted_context = current_context

        executions.append(execution)
        increments.append(commit.increment)
        evidence_delta.extend(fresh_evidence)
        relation_delta.extend(fresh_relations)
        if observation.raw_archive_status == "FAILED":
            break

    if evidence_delta or relation_delta:
        answered: set[str] = set()
        for need in current_context.open_needs:
            if wanted and need.need_id not in wanted:
                continue
            current_context, resolution = _resolve_from_context(
                need, current_context, current_view, ledger, inventory
            )
            if resolution is not None:
                resolutions.append(resolution)
                answered.add(need.need_id)
        skips = [skip for skip in skips if skip.need_id not in answered]
        deferred = [need_id for need_id in deferred if need_id not in answered]

    open_needs = current_context.open_needs
    current_scope = scope
    if (
        not wanted
        and open_needs
        and all(
            need.status is ContextNeedStatus.BLOCKED
            and need.block_code is not ContextBlockReason.OUT_OF_SCOPE_TARGET
            for need in open_needs
        )
        and not any(need.status is ContextNeedStatus.RESOLVED for need in current_context.needs)
        and not any(case.task.can_read(device) for device in scope.frontier_targets)
        and not current_view.relations
        and not ledger.active_for_case(case.case_id)
    ):
        current_scope = block_discovery_scope(
            scope, detail="no usable evidence, authorized frontier target, or actionable discovery"
        )

    result = DiscoveryPass(
        case_id=case.case_id,
        round_number=round_number,
        scope=current_scope,
        attempts=tuple(attempts.values()),
        progress=_discovery_progress(
            context,
            current_context,
            evidence_refs=tuple(evidence_delta),
            relation_refs=tuple(relation_delta),
            scope_changed=current_scope is not scope,
        ),
        reads=len(executions),
        executions=tuple(executions),
        increments=tuple(increments),
        skips=tuple(skips),
        deferred=tuple(deferred),
        resolutions=tuple(resolutions),
        context=current_context,
        network_view=current_view,
    )
    if persistence is not None and (not resolve_only or resolutions or result.progress.scope_changed):
        await persistence.finish_round(result, active_evidence=ledger.active_for_case(case.case_id))
    return result


def _discovery_progress(
    before: CaseContext,
    after: CaseContext,
    *,
    evidence_refs: tuple[str, ...],
    relation_refs: tuple[str, ...],
    scope_changed: bool = False,
) -> DiscoveryProgress:
    previous_needs = {need.need_id: need for need in before.needs}
    return DiscoveryProgress(
        new_evidence_refs=evidence_refs,
        new_relation_refs=relation_refs,
        changed_need_ids=tuple(
            need.need_id for need in after.needs if need != previous_needs.get(need.need_id)
        ),
        scope_changed=scope_changed,
        remaining_need_ids=tuple(need.need_id for need in after.open_needs),
    )


_PLAN_BLOCK_REASONS = {
    DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY: ContextBlockReason.MISSING_OBJECT_IDENTITY,
    DiscoveryPlanStatus.MISSING_PARAMETERS: ContextBlockReason.MISSING_PARAMETERS,
    DiscoveryPlanStatus.OUT_OF_SCOPE_TARGET: ContextBlockReason.OUT_OF_SCOPE_TARGET,
    DiscoveryPlanStatus.UNAUTHORIZED_TARGET: ContextBlockReason.UNAUTHORIZED_TARGET,
}

_ADMISSION_BLOCK_REASONS = {
    DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE: ContextBlockReason.NO_ACTIONABLE_DISCOVERY,
    DiscoveryAdmissionStatus.INCOMPLETE_CANDIDATE: ContextBlockReason.MISSING_PARAMETERS,
    DiscoveryAdmissionStatus.UNSUPPORTED_OPERATION: ContextBlockReason.NO_SUPPORTED_CAPABILITY,
    DiscoveryAdmissionStatus.MISSING_QUERY_SCOPE: ContextBlockReason.MISSING_PARAMETERS,
    DiscoveryAdmissionStatus.OUT_OF_SCOPE_TARGET: ContextBlockReason.OUT_OF_SCOPE_TARGET,
    DiscoveryAdmissionStatus.UNAUTHORIZED_TARGET: ContextBlockReason.UNAUTHORIZED_TARGET,
    DiscoveryAdmissionStatus.INVALID_REQUEST: ContextBlockReason.UNSUPPORTED_SEMANTICS,
    DiscoveryAdmissionStatus.BUDGET_EXHAUSTED: ContextBlockReason.BUDGET_EXHAUSTED,
}


def _unavailable_need(
    need: ContextNeed,
    refused: Sequence[DiscoveryAdmission],
    stopped: Sequence[DiscoveryAttempt],
    shared_attempt: bool,
) -> tuple[DiscoverySkip, ContextBlockReason | None]:
    plan_status = DiscoveryPlanStatus.OPTIONS_AVAILABLE
    if shared_attempt:
        return DiscoverySkip(
            need_id=need.need_id,
            plan_status=plan_status,
            detail="equivalent query already attempted this round",
        ), None
    if refused:
        priority = {
            DiscoveryAdmissionStatus.ALREADY_REQUESTED: 0,
            DiscoveryAdmissionStatus.BUDGET_EXHAUSTED: 1,
        }
        admission = min(refused, key=lambda item: priority.get(item.status, 2))
        return DiscoverySkip(
            need_id=need.need_id,
            plan_status=plan_status,
            admission_status=admission.status,
            detail=admission.detail,
        ), _ADMISSION_BLOCK_REASONS.get(admission.status)
    if stopped:
        return DiscoverySkip(
            need_id=need.need_id,
            plan_status=plan_status,
            detail=stopped[0].detail,
        ), stopped[0].stop_reason
    raise ContractViolation(f"no candidate outcome for discovery need {need.need_id}")


def _resolve_from_context(
    need: ContextNeed,
    context: CaseContext,
    view: NetworkContextView,
    ledger: InMemoryEvidenceLedger,
    inventory: AttestedInventory | None,
) -> tuple[CaseContext, DiscoveryResolution | None]:
    assessment = evaluate_context_need(need, network_view=view, ledger=ledger, inventory=inventory)
    resolved = resolve_need_if_sufficient(context, assessment)
    if resolved is context:
        return context, None
    return resolved, DiscoveryResolution(
        need_id=need.need_id,
        cause=DiscoveryResolutionCause.CURRENT_CONTEXT,
        resolution_refs=assessment.supporting_refs,
    )


def _add_identity_need(context: CaseContext, parent: ContextNeed) -> CaseContext:
    if parent.kind is ContextNeedKind.OBJECT_IDENTITY or not parent.related_symptom_indices:
        return context
    hints = ", ".join(parent.related_object_hints)
    question = (
        f"Which readable device do the object hints ({hints}) refer to?"
        if hints
        else f"Which readable device is relevant to this question: {parent.question}"
    )
    return add_context_needs(
        context,
        (
            ContextNeedProposal(
                kind=ContextNeedKind.OBJECT_IDENTITY,
                question=question,
                purpose=f"identify the device needed to investigate {parent.question}",
                related_object_hints=parent.related_object_hints,
                related_symptom_indices=parent.related_symptom_indices,
            ),
        ),
        origin=ContextNeedOrigin.DISCOVERY,
        source_refs=(parent.need_id,),
    ).context


__all__ = [
    "DiscoveryCommit",
    "DiscoveryExecution",
    "DiscoveryIncrement",
    "DiscoveryPass",
    "DiscoveryResolution",
    "DiscoveryResolutionCause",
    "DiscoverySkip",
    "commit_discovery",
    "execute_discovery",
    "run_context_discovery",
]
