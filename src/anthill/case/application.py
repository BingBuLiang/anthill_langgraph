r"""Case Application：把一次 `StartDiagnosisCommand` 变成一次受约束的诊断启动。

**初始化顺序（本模块最重要的部分）**

```text
StartDiagnosisCommand (question + 操作者请求)
  -> DraftInterpretation   u -> (ĝ?, π̂_u, ω̂, η̂)          # 确定性规则，允许无症状
  -> 连接已部署实验（Containerlab，只读）                  # 可信节点清单
  -> ResolvePolicy         π = f(π_host, π̂_u, C_t)       # 核定真实授权
  -> [有解释缺口] propose_task_interpretation -> ResolvePolicy
  -> TaskContract          K_core = (g, π, ω, η)          # 冻结核心契约
  -> InitializeScope       ρ_0 = f(g, η, π, T_known)      # 症状驱动，不看 Claim Plan
  -> CaseRecord            权威外壳
  -> NetworkContext        T̂_0 = f(η)                   # 只有明确的连接陈述才成边
  -> [模型诊断] Scoping 调查并交接 -> Supervisor -> Verification Agent
  -> [无模型且无显式计划] 返回 CREATED
  -> [开发入口] 预置 Claim Plan -> Verification Agent
```

**为什么解释分成两步**

自然语言 Question 不可能只靠确定性规则解释完。本模块先用
`draft_interpretation()` 拿到规则能确定的部分，再用 `detect_gaps()` 判断还有哪些
没处理（症状、对象绑定、输出格式或用户限制）。有解释缺口时可调用 解释 helper，
再按合并后的用户约束核定策略。未解释的限制需要澄清。协议未知可以在 Scoping 调查处理。

Agent 的输出永远只是候选：`TaskInterpretationProposal` 里没有授权字段，合并规则对
禁止项取并集、对“只查”取交集，因此它既不能扩大权限，也不能撤销用户的排除。

**边界**

- 入口（``anthill.entrypoints``）不判断任何 RCA 语义，只调用 `start()`；
- 解释、授权、Scope、预算与委派签发都在这里完成，不交给 Agent 或 CLI 参数；
- 初始范围非就绪（`DISCOVERY_REQUIRED` / `BLOCKED`）时，显式验证计划不得直接执行；
- 初始化时只从 $\eta$ 的连接陈述派生局部网络关系，派生不出的陈述记为缺口。
- 不部署、不重建、不销毁拓扑，只连接已经运行的实验；
- 不伪造 L5 结论：没有 `DiagnosisDecisionProposal`，所以即使 Goal 已回答，
  Case 状态也按 `ABSTAINED` 记录（保留最具体可信的部分成果）；
- 没有配置诊断 Agent 或 Claim Plan 时完成初始化，结果记为 `CREATED`。
"""

from __future__ import annotations

from asyncio import timeout, to_thread
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.assembly import Assembly
from anthill.case.budget import BudgetLedger, protected_resources, set_protected_resources
from anthill.case.context_pack import build_context_pack
from anthill.case.diagnosis_trace import (
    DiagnosisTrace,
    recover_diagnosis_trace,
    runtime_source_identity,
)
from anthill.case.epistemic_recovery import recover_epistemic_projection
from anthill.case.evidence_access import ACCESS_LIMITS, ACCESS_RESOURCES, VERIFICATION_RAW_PROTECTION
from anthill.case.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    UserTaskConstraints,
    draft_interpretation,
    extract_seeds,
)
from anthill.case.inventory import attested_inventory
from anthill.case.orchestration.diagnosis import run_diagnosis
from anthill.case.orchestration.dynamic_scoping import (
    DELEGATED_SCOPING_LIMITS, INITIAL_SCOPING_LIMITS, RESEARCH_SCOPING_LIMITS, ScopingLimits,
)
from anthill.case.orchestration.verification_admission import (
    issue_verification_assignment,
)
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.policies.resolution import (
    EffectivePolicy,
    HostPolicy,
    default_lab_host_policy,
    resolve_policy,
)
from anthill.case.presentation import render_task_initialization
from anthill.case.scoping import grant_exact_targets, initialize_scope
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.contracts.case import CaseRecord, TaskContract
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import BudgetExceeded, ContractViolation
from anthill.contracts.goals import (
    VerificationRequestPayload,
)
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import (
    CASE_MODEL_CALL_LIMIT,
    CASE_MODEL_SECONDS,
    MeteredStructuredModel,
    StructuredModel,
)
from anthill.diagnosis.scoping.gaps import InterpretationGap, detect_gaps
from anthill.diagnosis.scoping.merge import merge_interpretation, propose_task_interpretation
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import (
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.network.containerlab import LabSnapshot
from anthill.network.context import (
    TopologyPool,
)
from anthill.network.environment import ContainerlabSession
from anthill.network.derivation import (
    DerivationGap,
    RelationDerivation,
    relations_from_reported_context,
)
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    PARSER_VERSION,
    READ_DEVICE_CONFIG,
    VRRP_PARSER_VERSION,
)
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.raw_outputs import RawOutputStore

DEFAULT_QUOTAS: Mapping[BudgetResource, int | None] = {
    BudgetResource.NETWORK_READ: None,
}

class DiagnosisTopology(Protocol):
    @property
    def lab_name(self) -> str: ...

    @property
    def devices(self) -> frozenset[str]: ...

    @property
    def device_capabilities(self) -> Mapping[str, Mapping[str, str]]: ...


class DiagnosisAdapter(Protocol):
    @property
    def device_platforms(self) -> Mapping[str, str]: ...


class DiagnosisSession(Protocol):
    @property
    def topology(self) -> DiagnosisTopology: ...

    @property
    def snapshot(self) -> LabSnapshot | None: ...

    @property
    def inventory_source_ref(self) -> str | None: ...

    def adapter(self) -> DiagnosisAdapter: ...

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> DiagnosisSession: ...

    def gateway(
        self, *, case: CaseRecord, capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore, permissions: ReadPermissionPolicy,
        initiator: str | None = "host",
    ) -> GatekeepingReadGateway: ...


class DiagnosisEnvironment(Protocol):
    async def connect(self) -> DiagnosisSession: ...


class VerificationCaseApplication:
    r"""装配初始化、模型驱动诊断或开发用预置计划验证。

    Attributes:
        environment: 已部署实验的接入配置（从 ``.env`` 读出）。
        plans: 开发用验证提案序列，可空。模型诊断由 General Diagnosis 产出 Goal。
        host_policy: 可信 Host 授权基线；默认使用个人实验环境的显式假设
            （已部署节点全部只读）。
        quotas: 单个委派的局部预算配额。
        wall_time_seconds: 单个委派的墙钟时限。
        max_rounds: Verifier 的最大规划轮数。
        domain_store: SQLite 仓储。提供时保存初始化、调查和验证的领域状态。
        initial_scoping: 模型诊断前的自主调查上限。None 表示跳过该轮调查。
    """

    def __init__(
        self,
        *,
        environment: DiagnosisEnvironment,
        host_policy: HostPolicy | None = None,
        quotas: Mapping[BudgetResource, int | None] = DEFAULT_QUOTAS,
        wall_time_seconds: int = 600,
        case_deadline_enabled: bool = True,
        case_timeout_seconds: int | None = None,
        max_rounds: int | None = 20,
        verification_research: bool | None = None,
        capabilities: CapabilityRegistry | None = None,
        domain_store: SQLiteDomainStore | None = None,
        allow_model_raw_output: bool = False,
        model_factory: Callable[[DiagnosisTrace, AgentRoleRegistry], StructuredModel] | None = None,
        roles: AgentRoleRegistry | None = None,
        scoping_only: bool = False,
        scoping_research: bool = False,
        scoping_limits: ScopingLimits = INITIAL_SCOPING_LIMITS,
        delegated_scoping_limits: ScopingLimits = DELEGATED_SCOPING_LIMITS,
        trace_action_tags: bool = False,
        first_action_batch: bool = True,
        verification_protection: Mapping[BudgetResource, int] | None = None,
        settlement_protection: Mapping[BudgetResource, int] | None = None,
        validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
    ) -> None:
        if wall_time_seconds <= 0:
            raise ContractViolation("wall_time_seconds must be positive")
        self._environment = environment
        self._capabilities = containerlab_capabilities() if capabilities is None else capabilities
        self._host_policy = host_policy
        self._quotas = dict(quotas)
        self._wall_time_seconds = wall_time_seconds
        if case_timeout_seconds is None:
            case_timeout_seconds = min(wall_time_seconds, CASE_MODEL_SECONDS)
        if type(case_timeout_seconds) is not int or case_timeout_seconds <= 0:
            raise ContractViolation("case_timeout_seconds must be a positive integer")
        self._case_timeout_seconds = case_timeout_seconds if case_deadline_enabled else None
        # No standalone HVA ceiling by default in end-to-end diagnosis.
        verification_research = not scoping_only if verification_research is None else verification_research
        self._max_rounds = None if verification_research else max_rounds
        self._verification_research = verification_research
        if verification_research and scoping_only:
            raise ContractViolation("Verification research requires the diagnostic pipeline")
        if scoping_only and (model_factory is None or domain_store is None):
            raise ContractViolation("Scoping-only requires a model and a SQLite store")
        self._domain_store = domain_store
        self._model_factory = model_factory
        if model_factory is not None and roles is None:
            roles = AgentRoleRegistry.from_package()
        self._roles = roles
        self._allow_model_raw_output = allow_model_raw_output
        if scoping_research and not scoping_only:
            raise ContractViolation('Uncapped research is Initial Scoping-only')
        self._scoping_research = scoping_research
        self._scoping_only = scoping_only
        self._scoping_limits = RESEARCH_SCOPING_LIMITS if scoping_research else scoping_limits
        self._delegated_scoping_limits = delegated_scoping_limits
        self._trace_action_tags = trace_action_tags
        self._first_action_batch = first_action_batch
        self._verification_protection = dict(
            {
                BudgetResource.LLM_CALL: 2,
                BudgetResource.MODEL_RAW_BYTES: VERIFICATION_RAW_PROTECTION,
            } if verification_protection is None else verification_protection
        )
        self._settlement_protection = dict(
            {BudgetResource.LLM_CALL: 1} if settlement_protection is None else settlement_protection
        )
        self._validate_conclusion = validate_conclusion

    async def start(self, command: StartDiagnosisCommand) -> CaseRunResult:
        if self._domain_store is not None:
            return await self._start(command, self._domain_store.raw_outputs(command.case_id))
        with TemporaryDirectory(prefix="anthill-raw-") as directory:
            return await self._start(
                command, RawOutputStore(Path(directory) / "raw_outputs", command.case_id,
                                        persistent=False),
            )

    async def _start(
        self, command: StartDiagnosisCommand, raw_outputs: RawOutputStore,
    ) -> CaseRunResult:
        r"""解释任务、核定授权、建立范围，再（可选）委派一次 Goal 验证。

        Args:
            command: 操作者请求；其中的设备只是“希望读取”，不是授权。

        Returns:
            已完成的结果。没有验证计划时 `status` 为 `CREATED`（只完成初始化）；
            有验证计划但没有 L5 结论时 `status` 为 `ABSTAINED`。

        Raises:
            TaskInterpretationError: 确定性解释与 Scoping Agent 都没有给出症状。
            LabConfigurationError: ``.env`` 缺项、Engine 不可达或实验未部署。
            PermissionDenied: 请求的设备不在运行时节点清单中，或策略核定后无可用授权。
            ContractViolation: 计划无法映射为已授权范围内的调查目标。
        """
        # 1. 确定性解释先跑：它是纯函数，不依赖实验连接，也允许症状为空。
        draft = draft_interpretation(command.question)
        started = monotonic()
        case_budget = None
        case_seconds = self._case_timeout_seconds
        deadline = started + case_seconds if case_seconds is not None else None

        # 2-3. 能力集合是本地注册表；连接已部署实验，取得可信节点清单。
        capabilities = self._capabilities
        connect_seconds = (
            self._wall_time_seconds if deadline is None else max(0, deadline - monotonic())
        )
        async with timeout(connect_seconds):
            session = (await self._environment.connect()).with_raw_outputs(raw_outputs)

        trace = DiagnosisTrace(
            command.case_id, self._domain_store, trace_action_tags=self._trace_action_tags,
        )
        model = None
        if self._model_factory is not None:
            assert self._roles is not None
            model = self._model_factory(trace, self._roles)
        if model is not None:
            case_budget = BudgetLedger({
                **(ACCESS_LIMITS if self._domain_store is not None else {}),
                BudgetResource.LLM_CALL: CASE_MODEL_CALL_LIMIT,
                **self._quotas,
                BudgetResource.SCOPE_PIVOT: 2,
                **({resource: None for resource in (
                    BudgetResource.LLM_CALL, BudgetResource.NETWORK_READ,
                    BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES,
                    BudgetResource.MODEL_RAW_BYTES,
                )} if self._scoping_research else {}),
            })
            model = MeteredStructuredModel(
                model, case_budget, deadline,
                session.topology.lab_name, trace=trace,
            )
            trace.append("diagnosis_started", {
                "case_id": command.case_id,
                "scenario_id": command.scenario_id,
                "runtime": runtime_source_identity(),
                "llm_call_limit": case_budget.limits[BudgetResource.LLM_CALL],
                "case_wall_time_limit_seconds": case_seconds if deadline is not None else None,
                "first_action_batch": self._first_action_batch,
            })

        # 4-5. 核定用户约束，只有解释缺口需要模型参与。
        policy, interpretation, notes, seed_hints = await self._interpret(
            command, draft=draft, session=session, capabilities=capabilities,
            model=model, trace=trace
        )

        # 6. 直接构建扩展后的 TaskContract：g/π/ω/η 一次写全。
        task = self._contract(
            command=command, interpretation=interpretation, policy=policy, seed_hints=seed_hints,
        )

        # 7. 初始范围来自 TaskContract，不依赖任何预设 Claim Plan。
        scope, case = self._initialize_scope(
            task=task, command=command, session=session
        )
        network_context, relation_derivation = self._initial_topology(
            case=case, task=task, session=session
        )
        context = self._context(session, sorted(policy.readable_devices))
        epochs = ContextEpochs(
            config_epoch=context.get("config_epoch"), state_epoch=context.get("state_epoch")
        )

        # 8. 交付初始 Case，配置模型时启动诊断。
        return await self._initial_result(
            case=case,
            scope=scope,
            network_context=network_context,
            session=session,
            capabilities=capabilities,
            task=task,
            notes=notes,
            context=context,
            epochs=epochs,
            network_gaps=relation_derivation.gaps,
            model=model,
            trace=trace,
            case_budget=case_budget,
            deadline=deadline,
        )

    async def recover_diagnosis(
        self, case_id: str, *, current_epochs: ContextEpochs | None = None,
    ) -> dict[str, JsonValue]:
        """Open the Case locally. Epochs come from the calling Host's current snapshot."""
        store = self._domain_store
        if store is None:
            raise ContractViolation("diagnosis recovery requires a SQLite domain store")

        def project(
            tx: DomainTransaction, case: CaseRecord, events: tuple[dict[str, JsonValue], ...],
        ) -> dict[str, JsonValue]:
            return recover_epistemic_projection(
                tx, store, case, events, epochs=current_epochs, host_policy=self._host_policy,
                allow_raw=self._allow_model_raw_output,
                capabilities=self._capabilities,
                parser_versions=frozenset({PARSER_VERSION, CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION}),
            )

        return await to_thread(recover_diagnosis_trace, store, case_id, project=project)

    # ------------------------------------------------------------------ steps

    # ---- start() 的分步实现
    #
    # start() 只保留顺序、分支与状态移交，每一步的细节在这些方法里。提取的目的是
    # 让“初始化顺序”一眼可读，而不是引入新的协作对象：它们仍是同一个类的方法，
    # 共享同一份实例配置，不新增装配层，也不改变任何持久化时机。

    async def _interpret(
        self,
        command: StartDiagnosisCommand,
        draft: TaskInterpretationDraft,
        *,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        model: StructuredModel | None = None,
        trace: DiagnosisTrace | None = None,
    ) -> tuple[EffectivePolicy, TaskInterpretation, list[str], tuple[str, ...]]:
        r"""在确定性 draft 之上核定授权，必要时用 Scoping Agent 补齐调查线索。

        `draft` 由调用方先算好传入：它是纯函数，必须在连接实验之前完成，
        这样“问题本身无法解释”的失败不会以“先连了一次设备”为前提。

        **为什么先核定再问 Agent**

        Agent 需要知道“现在能读哪些设备”才能给出有意义的候选。
        访问策略以确定性解析的用户约束和 Host 策略为准。

        **未解析的用户限制必须澄清**

        检测到未解析的限制时，候选和原文引用不足以证明每条限制均已正确处理，
        因此必须阻断并要求澄清。其他非阻塞缺口可写入 notes 后继续。

        """
        # 先按确定性解释核定一次策略：Agent 需要知道当前能读哪些设备。
        policy = self._resolve_policy(
            session=session,
            capabilities=capabilities,
            constraints=draft.constraints_with_exclusions(command.excluded_fault_targets),
            command=command,
        )
        gaps = detect_gaps(
            draft,
            known_devices=session.topology.devices,
            readable_devices=policy.readable_devices,
        )

        interpretation: TaskInterpretation | None = None
        seed_hints: tuple[str, ...] = ()
        notes = list(draft.notes)
        # An unknown protocol is a question for investigation, not incomplete user intent.
        gaps = tuple(gap for gap in gaps if gap is not InterpretationGap.NO_PROTOCOL_DOMAIN)
        proposal = None
        if model is not None and gaps:
            try:
                proposal = await propose_task_interpretation(
                    model, draft, gaps, policy.readable_devices,
                )
            except (ModelCallFailed, BudgetExceeded) as exc:
                notes.append(f"task interpretation model unavailable: {exc}")
            if proposal is not None and trace is not None:
                trace.record("scoping_proposal", proposal)

        if (
            proposal is not None and proposal.requested_constraints is not None
            and command.requested_read_devices
            and proposal.requested_constraints.requested_devices == command.requested_read_devices
        ):
            # The operator input already supplies this exact allow-list. A model echo
            # does not establish a second constraint or need a quote from the question.
            proposal = proposal.model_copy(update={
                "requested_constraints": proposal.requested_constraints.model_copy(
                    update={"requested_devices": frozenset()},
                ),
            })
        has_constraint_candidate = (
            proposal is not None
            and proposal.requested_constraints is not None
            and any(proposal.requested_constraints.model_dump().values())
        )
        # 原文引用只证明片段存在，不能证明候选覆盖了每条未解析的限制。
        unresolved_quotes = proposal.unresolved_constraint_quotes if proposal is not None else ()
        if any(not quote.strip() or quote not in command.question for quote in unresolved_quotes):
            raise ContractViolation(
                "CONSTRAINT_SOURCE_UNVERIFIED: clarify the user restriction before proceeding"
            )
        if (
            InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in gaps or unresolved_quotes
            or (InterpretationGap.AMBIGUOUS_CONSTRAINT in gaps and not has_constraint_candidate)
        ):
            raise ContractViolation(
                "CONSTRAINT_UNRESOLVED: clarify the user restriction before proceeding"
            )

        if proposal is not None:
            if has_constraint_candidate:
                quotes = proposal.constraint_source_quotes
                if not quotes or any(not q.strip() or q not in command.question for q in quotes):
                    raise ContractViolation(
                        "CONSTRAINT_SOURCE_UNVERIFIED: clarify the user restriction "
                        "before proceeding"
                    )
            interpretation = merge_interpretation(draft, proposal, gaps=gaps)
            policy = self._resolve_policy(
                session=session, capabilities=capabilities,
                constraints=interpretation.constraints_with_exclusions(command.excluded_fault_targets),
                command=command,
            )
            seed_hints = tuple(dict.fromkeys(
                hint.strip().upper() for hint in proposal.seed_hints
                if hint.strip().upper() in policy.readable_devices
            ))
            notes = list(interpretation.notes)
            if has_constraint_candidate:
                notes.append(
                    "Scoping constraint candidate source: "
                    + " | ".join(proposal.constraint_source_quotes)
                )
        elif gaps:
            for gap in gaps:
                if gap.blocking:
                    draft.require_goal(gaps=gaps)
                explanation = (
                    "no interpretation model configured" if model is None
                    else "no usable task interpretation proposal"
                )
                notes.append(
                    f"gap: {gap.value} (deterministic interpreter could not resolve it; "
                    f"{explanation})"
                )

        if interpretation is None:
            interpretation = draft.require_goal(gaps=gaps)
        return policy, interpretation, notes, seed_hints

    def _contract(
        self,
        *,
        command: StartDiagnosisCommand,
        interpretation: TaskInterpretation,
        policy: EffectivePolicy,
        seed_hints: tuple[str, ...],
    ) -> TaskContract:
        r"""把解释结果与核定后的策略冻结成 `TaskContract`（$g,\pi,\omega,\eta$ 一次写全）。

        `scope_seeds` 在这里从 Goal 与已报告上下文中抽取，作为建范围的唯一输入；
        它不读取任何预设 Claim Plan，否则初始范围会被“要验证什么”反向决定。
        """
        return TaskContract(
            question=command.question,
            goal=interpretation.goal,
            readable_devices=policy.readable_devices,
            denied_read_devices=policy.denied_read_devices,
            excluded_fault_targets=policy.excluded_fault_targets,
            allowed_operations=policy.allowed_operations,
            denied_operations=policy.denied_operations,
            allowed_config_sections=policy.allowed_config_sections,
            output_spec=command.output_spec or interpretation.output_spec,
            reported_context=interpretation.reported_context,
            scope_seeds=tuple(dict.fromkeys((
                *extract_seeds(goal=interpretation.goal, reported_context=interpretation.reported_context),
                *seed_hints,
            ))),
        )

    def _initialize_scope(
        self,
        *,
        task: TaskContract,
        command: StartDiagnosisCommand,
        session: DiagnosisSession,
    ) -> tuple[InvestigationScope, CaseRecord]:
        r"""由 $g,\eta,\pi$ 建立初始范围，并生成 Case 外壳。

        范围只由症状、已报告上下文、授权与已部署节点清单决定；就绪与否在这里定下，
        调用方不得在非就绪时补一个“全部可读设备”的退化范围。
        """
        scope = initialize_scope(
            task=task,
            case_id=command.case_id,
            known_topology=session.topology.devices,
            protocol_domains=command.protocol_domains,
        )
        return scope, CaseRecord(case_id=command.case_id, task=task)

    def _initial_topology(
        self,
        *,
        case: CaseRecord,
        task: TaskContract,
        session: DiagnosisSession,
    ) -> tuple[TopologyPool, RelationDerivation]:
        """Build topology from reported connections with their original provenance."""
        relation_derivation = relations_from_reported_context(
            case_id=case.case_id,
            reported_context=task.reported_context,
            known_devices=session.topology.devices,
        )
        network_context = TopologyPool(case_id=case.case_id).ingest(relation_derivation.relations)
        return network_context, relation_derivation

    async def _initial_result(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        network_context: TopologyPool,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        task: TaskContract,
        notes: Sequence[str],
        context: Mapping[str, str],
        epochs: ContextEpochs,
        network_gaps: Sequence[DerivationGap],
        model: StructuredModel | None,
        trace: DiagnosisTrace,
        case_budget: BudgetLedger | None,
        deadline: float | None,
    ) -> CaseRunResult:
        """Persist the initialized Case and pass its state to model-backed diagnosis."""
        ledger = InMemoryEvidenceLedger()
        budget = (
            case_budget if case_budget is not None
            else BudgetLedger({BudgetResource.NETWORK_READ: 0})
        )
        protects_resources = None
        if model is not None and not self._scoping_only:
            verification, settlement = self._verification_protection, self._settlement_protection
            protects_resources = all(
                resource not in budget.limits
                or verification.get(resource, 0) + settlement.get(resource, 0)
                + int(resource == BudgetResource.LLM_CALL) <= budget.available(resource)
                for resource in verification.keys() | settlement.keys()
            )
            if protects_resources:
                set_protected_resources(budget, "verification", {
                    resource: amount for resource, amount in verification.items()
                    if resource in budget.limits and amount
                })
                set_protected_resources(budget, "settlement", {
                    resource: amount for resource, amount in settlement.items()
                    if resource in budget.limits and amount
                })
        inventory = attested_inventory(
            lab_name=session.topology.lab_name,
            devices=session.topology.devices,
            source_ref=session.inventory_source_ref,
            config_epoch=epochs.config_epoch,
            device_capabilities=session.topology.device_capabilities,
        )
        if self._domain_store is not None:
            await to_thread(
                self._persist_initial,
                self._domain_store,
                case,
                scope,
                network_context,
                budget,
                "VERIFICATION" if model is not None else "INITIALIZATION",
            )
        if model is not None:
            if protects_resources is not None:
                trace.append("collaboration_budget", {
                    "status": "PROTECTED" if protects_resources else "LIMITED",
                    "verification": {key.value: amount for key, amount in self._verification_protection.items()},
                    "settlement": {key.value: amount for key, amount in self._settlement_protection.items()},
                })
            trace.record("scoping_approved", scope)
            assert self._roles is not None
            return await run_diagnosis(
                case=case, scope=scope, roles=self._roles,
                network_context=network_context, capabilities=capabilities,
                epochs=epochs, ledger=ledger, model=model, trace=trace,
                budget=budget, read_deadline=deadline,
                read_wall_time_seconds=self._wall_time_seconds, max_rounds=self._max_rounds,
                inventory=inventory,
                scoping_only=self._scoping_only,
                scoping_limits=self._scoping_limits,
                delegated_scoping_limits=self._delegated_scoping_limits,
                first_action_batch=self._first_action_batch,
                allow_model_raw_output=self._allow_model_raw_output,
                read_gateway=lambda active_case, observations, initiator: session.gateway(
                    case=active_case, capabilities=capabilities, observations=observations,
                    permissions=ReadPermissionPolicy.for_task(active_case.task),
                    initiator=initiator,
                ),
                assemble=lambda active, goal, targets, budget: self._assemble(
                    case=case, scope=active, session=session, capabilities=capabilities,
                    goal=goal, targets=targets, budget=budget,
                ),
                persist_material=self._persist_material,
                validate_conclusion=self._validate_conclusion,
            )
        return CaseRunResult(
            case_id=case.case_id,
            status=CaseStatus.CREATED,
            diagnosis_ref=None,
            rendered_answer=render_task_initialization(
                task=task,
                scope=scope,
                context=context,
                notes=notes,
                network_context=network_context,
                network_gaps=network_gaps,
                capabilities=capabilities,
            ),
            context_pack=build_context_pack(
                case=case,
                scope=scope,
                network_view=network_context,
                ledger=ledger,
                capabilities=capabilities,
                budget=budget,
                budget_stage="INITIALIZATION",
                epochs=epochs,
            ),
        )


    @staticmethod
    def _persist_initial(
        store: SQLiteDomainStore,
        case: CaseRecord,
        scope: InvestigationScope,
        view: TopologyPool,
        budget: BudgetLedger,
        stage: str,
    ) -> None:
        with store.transaction() as tx:
            tx.create(case)
            tx.create_scope(scope)
            tx.replace_topology(TopologyPool(case_id=case.case_id), view)
            tx.create_budget(case.case_id, stage, budget)


    @staticmethod
    def _persist_material(
        tx: DomainTransaction,
        case_id: str,
        observations: InMemoryObservationStore,
        ledger: InMemoryEvidenceLedger,
    ) -> None:
        for observation in observations.all_for_case(case_id):
            tx.append_observation(observation)
        for evidence in ledger.all_for_case(case_id):
            tx.append_evidence(evidence)
            for event in ledger.invalidations(evidence.evidence_id):
                tx.append_invalidation(case_id, event)

    def _policy_for(self, session: DiagnosisSession, capabilities: CapabilityRegistry) -> HostPolicy:
        # The owner-operated FRR lab authorizes a daemon slice, never the full configuration.
        return self._host_policy or default_lab_host_policy(
            deployed_devices=session.topology.devices,
            registered_operations=capabilities.operations,
            config_sections=(
                frozenset({"bgp"}) if isinstance(session, ContainerlabSession)
                and READ_DEVICE_CONFIG in capabilities.operations else frozenset()
            ),
        )

    def _resolve_policy(
        self,
        *,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        constraints: UserTaskConstraints,
        command: StartDiagnosisCommand,
    ) -> EffectivePolicy:
        r"""在可信清单上按 Host 策略与显式用户限制核定 $\pi$。"""
        return resolve_policy(
            deployed_devices=session.topology.devices,
            host_policy=self._policy_for(session, capabilities),
            user_constraints=constraints,
            cli_requested_devices=command.requested_read_devices,
            registered_operations=capabilities.operations,
        )


    def _assemble(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        goal: VerificationRequestPayload,
        targets: Sequence[InvestigationTarget],
        budget: BudgetLedger,
    ) -> Assembly[VerificationHost]:
        r"""装配运行时、网关与 Host，并签发一次委派。"""
        now = datetime.now(UTC)
        assignment_ref = f"assignment:{uuid4()}"
        granted_scope = grant_exact_targets(
            scope,
            targets,
            scope_id=f"{assignment_ref}:grant",
            rationale="exact verification selectors reviewed against the active scope",
        )
        permissions = ReadPermissionPolicy.for_task(case.task)
        protected = protected_resources(budget, "verification")
        settlement = protected_resources(budget, "settlement")
        resources = (set(self._quotas) | set(ACCESS_RESOURCES) | {BudgetResource.LLM_CALL}) & budget.limits.keys()
        resources.discard(BudgetResource.SCOPE_PIVOT)  # Case/GDA only; no HVA lease.
        remaining = {resource: budget.remaining(resource) for resource in sorted(resources)}
        local_quotas = {
            resource: None if amount is None else amount + protected.get(resource, 0)
            for resource, amount in remaining.items()
        }
        calls = local_quotas.get(BudgetResource.LLM_CALL, 0)
        if calls is None and not self._verification_research:
            raise BudgetExceeded("VERIFICATION_REQUIRES_FINITE_CASE_MODEL_BUDGET")
        combined_calls = None if calls is None else calls + settlement.get(BudgetResource.LLM_CALL, 0)
        if combined_calls is not None and (not calls or combined_calls < 2):
            raise BudgetExceeded("VERIFICATION_REQUIRES_REPORT_AND_PARENT_FOLLOW_UP")
        if (
            BudgetResource.MODEL_RAW_BYTES in budget.limits
            and local_quotas.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
        ):
            raise BudgetExceeded("MODEL_RAW_BYTES")
        # Two calls can fund a report using existing material and a parent decision.
        # A third call adds one investigation or independent evaluation opportunity.
        if self._verification_research:
            # A finite Case keeps the GDA decision reserve. An open Case
            # grants an uncapped, metered lease; time and authority still apply.
            if BudgetResource.LLM_CALL not in budget.limits:
                raise BudgetExceeded("VERIFICATION_REQUIRES_FINITE_CASE_MODEL_BUDGET")
            if calls is not None and combined_calls is not None:
                local_quotas[BudgetResource.LLM_CALL] = min(calls, combined_calls - 1)
        else:
            assert calls is not None and combined_calls is not None
            parent_calls = 2 if combined_calls >= 4 else 1
            local_quotas[BudgetResource.LLM_CALL] = min(
                calls, combined_calls - parent_calls, 2 * combined_calls // 3,
            )
        source = {resource: min(amount, local_quotas.get(resource, 0) if remaining.get(resource, 0) is not None else amount)
                  for resource, amount in protected.items()}
        set_protected_resources(budget, "verification", {
            resource: amount - source[resource] for resource, amount in protected.items()
            if amount > source[resource]
        })
        if not local_quotas:
            raise BudgetExceeded("VERIFICATION_BUDGET_EXHAUSTED")
        try:
            assignment = issue_verification_assignment(
                goal=goal,
                case=case,
                requested_scope=scope,
                active_scope=scope,
                granted_scope=granted_scope,
                host_authorized_operations=case.task.allowed_operations,
                installed_operations=capabilities.operations | {READ_CLI},
                observation_operations=capabilities.operations | {READ_CLI},
                allow_normalized_config=True,
                case_budget=budget,
                quotas=local_quotas,
                assignment_ref=assignment_ref,
                authorization_ref=f"lab:{session.topology.lab_name}",
                budget_lease_ref=f"lease:{uuid4()}",
                now=now,
                deadline=now + timedelta(seconds=self._wall_time_seconds),
                wall_time_seconds=self._wall_time_seconds,
            )
        except BaseException:
            set_protected_resources(budget, "verification", protected)
            raise
        host = VerificationHost(
            request=goal,
            case=case,
            active_scope=scope,
            diagnosis_revision=goal.diagnosis_revision,
            assignments={assignment.assignment_ref: assignment},
            budget=budget,
            permissions=permissions,
            capabilities=capabilities,
            now=lambda: datetime.now(UTC),
            protected_lease={resource: amount for resource, amount in source.items() if amount},
        )
        return Assembly(assignment=assignment, host=host)

    @staticmethod
    def _context(session: DiagnosisSession, devices: list[str]) -> dict[str, str]:
        r"""收集只用于展示的接入上下文（不参与判定）。"""
        context = {
            "lab": session.topology.lab_name,
            "devices": ",".join(devices),
        }
        if session.snapshot is not None:
            context["config_epoch"] = session.snapshot.config_epoch
            context["state_epoch"] = session.snapshot.state_epoch
        return context
