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
   `BLOCKED`，也不因为关系或需求变化而修改 `InvestigationScope.revision`。

**一轮发现为什么有上限**

`max_reads` 是 Host 对本轮只读的硬上限。规划本身不花额度，因此每一条需求都会先规划：
已被现有上下文回答的需求直接提交回答；需要新读取但额度已用完的需求记为 `deferred`。
`deferred` 既不占额度，也不判 `BLOCKED`——预算耗尽不是“无路可走”，那是 P3-D 的判定。

**为什么需求状态不参与过滤**

`BLOCKED` 不是终态（授权、能力或实验环境恢复后可以回到 `ACTIVE`）。本层对每条未终态
需求都重新规划一次；规划是只读的，真正花额度的是执行。是否需要“不再重试”的判定，
由 P3-D 依据进度与预算决定，而不是在这里用一次硬编码过滤代替。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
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
from anthill.case.need_evaluation import (
    ContextNeedAssessment,
    evaluate_context_need,
    resolve_need_if_sufficient,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedStatus
from anthill.contracts.discovery import DiscoveryPlanStatus
from anthill.contracts.enums import (
    BudgetResource,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation, ObservationProcessingError
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import NetworkContextView, register_relations
from anthill.network.derivation import DerivationGap, relations_from_observation_evidence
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
    """

    increment: DiscoveryIncrement
    context: CaseContext
    network_view: NetworkContextView
    resolution: DiscoveryResolution | None = None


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
        records = interpretation.records
        for record in records:
            ledger.append_once(record)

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
    r"""对未终态需求逐条规划、准入、执行并提交一轮受控发现。

    **规划不花额度，提交也不等于读取**

    每条需求都会先规划一次。已被现有上下文回答的需求直接提交 `RESOLVED`；需要新
    读取但 `max_reads` 已用完的需求记为 `deferred`。因此零次读取也可能产生上下文
    增量（例如设备目录已经回答了对象身份），而一次成功读取也可能什么都没回答。

    **不做的事**：不判 `BLOCKED`、不改 `InvestigationScope.revision`、不把
    `PARTIAL` 评估升级成回答。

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
        request_id_prefix: 请求身份前缀；`{前缀}:{need_id}` 作为本轮请求身份。

    Returns:
        本轮结果，含提交后的 Case Context 与关系视图；需求顺序与
        `CaseContext.needs` 一致。

    Raises:
        ValueError: `max_reads` 为负时。
        ContractViolation: 执行提交时发现 Case / 观测身份不一致。
    """
    if max_reads < 0:
        raise ValueError("max_reads must be non-negative")

    interpreter = ObservationInterpreter(capabilities)
    wanted = set(need_ids)
    executions: list[DiscoveryExecution] = []
    increments: list[DiscoveryIncrement] = []
    skips: list[DiscoverySkip] = []
    deferred: list[str] = []
    resolutions: list[DiscoveryResolution] = []
    current_context = context
    current_view = network_view

    for need in context.open_needs:
        if wanted and need.need_id not in wanted:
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
            assessment = evaluate_context_need(
                need,
                network_view=current_view,
                ledger=ledger,
                inventory=inventory,
            )
            resolved_context = resolve_need_if_sufficient(current_context, assessment)
            if resolved_context is current_context:
                # 规划与评估共用同一份材料，正常不会走到这里；如果材料在两步之间
                # 发生变化，宁可如实记为未提交，也不把“规划说已回答”当成回答。
                skips.append(
                    DiscoverySkip(
                        need_id=need.need_id,
                        plan_status=plan.status,
                        detail="planning saw an answer but evaluation was not sufficient",
                    )
                )
                continue
            resolved_need = resolved_context.need(need.need_id)
            if resolved_need is None:  # pragma: no cover - resolve 已核对身份
                raise ContractViolation(f"UNKNOWN_CONTEXT_NEED: {need.need_id}")
            resolutions.append(
                DiscoveryResolution(
                    need_id=need.need_id,
                    cause=DiscoveryResolutionCause.CURRENT_CONTEXT,
                    resolution_refs=resolved_need.resolution_refs,
                )
            )
            current_context = resolved_context
            continue
        if plan.status is not DiscoveryPlanStatus.OPTIONS_AVAILABLE:
            skips.append(
                DiscoverySkip(
                    need_id=need.need_id, plan_status=plan.status, detail=plan.detail
                )
            )
            continue
        if len(executions) >= max_reads:
            deferred.append(need.need_id)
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

        execution = await execute_discovery(decision, gateway=gateway, budget=budget)
        executions.append(execution)
        commit = commit_discovery(
            execution,
            need=need,
            context=current_context,
            network_view=current_view,
            ledger=ledger,
            interpreter=interpreter,
            inventory=inventory,
        )
        increments.append(commit.increment)
        current_context = commit.context
        current_view = commit.network_view
        if commit.resolution is not None:
            resolutions.append(commit.resolution)

    return DiscoveryPass(
        case_id=case.case_id,
        reads=len(executions),
        executions=tuple(executions),
        increments=tuple(increments),
        skips=tuple(skips),
        deferred=tuple(deferred),
        resolutions=tuple(resolutions),
        context=current_context,
        network_view=current_view,
    )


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
