r"""Case Application：把一次 `StartDiagnosisCommand` 变成一次受约束的诊断启动。

**初始化顺序（本模块最重要的部分）**

```text
StartDiagnosisCommand (question + 操作者请求)
  -> DraftInterpretation   u -> (ĝ?, π̂_u, ω̂, η̂)          # 确定性规则，允许无症状
  -> 连接已部署实验（Containerlab，只读）                  # 可信节点清单
  -> ResolvePolicy         π = f(π_host, π̂_u, C_t)       # 核定真实授权
  -> [可选] ScopingAgent.interpret                        # 提议后重新核定授权
  -> TaskContract          K_core = (g, π, ω, η)          # 冻结核心契约
  -> InitializeScope       ρ_0 = f(g, η, π, T_known)      # 症状驱动，不看 Claim Plan
  -> CaseRecord            权威外壳
  -> CaseContext           N_0 提议 -> 带身份的 PENDING 需求
  -> NetworkContext        T̂_0 = f(η)                   # 只有明确的连接陈述才成边
  -> [可选] 一轮受控发现    规划 -> 准入 -> 至多 N 次只读 -> 证据 -> 关系 -> 需求评估
  -> [可选] Supervisor -> verify_hypothesis 工具 -> Verification Agent
  -> [开发入口] 预置 Claim Plan -> Verification Agent
```

**为什么解释分成两步**

自然语言 Question 不可能只靠确定性规则解释完。本模块先用
`draft_interpretation()` 拿到规则能确定的部分，再用 `detect_gaps()` 判断还有哪些
没处理（缺症状、对象绑定不上、格式缺字段、限制缺对象、没有协议域）。
有缺口时调用注入的 `ScopingAgent` 补齐，然后**重新核定策略**：Agent 可能补充了
用户限制，`π` 必须在新限制上重算。没有注入 Agent 时，只有“缺症状”是阻塞的，
其余缺口写入 notes 后继续。

Agent 的输出永远只是候选：`ScopingAgentProposal` 里没有授权字段，合并规则对
禁止项取并集、对“只查”取交集，因此它既不能扩大权限，也不能撤销用户的排除。

**与旧实现的关键差别**

旧实现在 `_initial_scope()` 里读取预设 Claim Plan 的 `target` 反推调查范围：
先知道“要验证什么”，再决定“应该调查哪里”。这只有在操作者已经写好验证计划时
才能工作，而且会让系统逐渐偏离 Symptom-Driven RCA。现在初始范围只由
$g,\eta,\pi$ 决定；Claim Plan 退化为 L3 的开发测试入口，用于单独测试
Verifier / Registry / Checker，并且只在签发委派时用于收窄精确目标。

**边界**

- 入口（``anthill.entrypoints``）不判断任何 RCA 语义，只调用 `start()`；
- 解释、授权、Scope、预算与委派签发都在这里完成，不交给 Agent 或 CLI 参数；
- 初始范围非就绪（`DISCOVERY_REQUIRED` / `BLOCKED`）时只提交 `CREATED` 并说明缺什么；
  这种 Case 不能直接进入设备级验证，也不会退化成“全部可读设备”；
- 局部网络关系只从 $\eta$ 的连接陈述派生：节点清单一律不变成边，派生不出的陈述
  记为缺口而不是猜一条边；本次不接 LLDP / VLAN / VRRP 读取；
- 初始化阶段的发现只做**至多 `discovery_reads` 次合法只读**：没有未决需求时完全不
  发生设备读取；每次观测按「证据 → 关系 → 需求评估」逐层提交，只有评估为
  `SUFFICIENT` 的需求才变成 `RESOLVED`，读取失败只留缺口、不把“读不到”当成
  “不存在”；
- 不部署、不重建、不销毁拓扑，只连接已经运行的实验；
- 不伪造 L5 结论：没有 `DiagnosisDecisionProposal`，所以即使 Goal 已回答，
  Case 状态也按 `ABSTAINED` 记录（保留最具体可信的部分成果）；
- 没有配置诊断 Agent 或 Claim Plan 时完成初始化，结果记为 `CREATED`。
"""

from __future__ import annotations

from asyncio import timeout, to_thread
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.context import initial_case_context
from anthill.case.context_pack import build_context_pack
from anthill.case.diagnosis_trace import (
    DiagnosisTrace,
    recover_diagnosis_trace,
    runtime_source_identity,
)
from anthill.case.discovery import DiscoveryPass, run_context_discovery
from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.discovery_progress import DiscoveryAttempt
from anthill.case.discovery_recovery import DiscoveryRecovery, recover_discovery
from anthill.case.discovery_state import DiscoveryBinding
from anthill.case.epistemic_history import EpistemicCommit
from anthill.case.epistemic_recovery import recover_epistemic_projection
from anthill.case.evidence_access import ACCESS_LIMITS
from anthill.case.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    UserTaskConstraints,
    draft_interpretation,
    extract_seeds,
)
from anthill.case.inventory import attested_inventory
from anthill.case.orchestration.assessment_projection import AssessmentContext
from anthill.case.orchestration.diagnosis import VERIFICATION_OPERATIONS, run_diagnosis
from anthill.case.orchestration.dynamic_scoping import SCOPING_SECONDS, InitialScopingLimits
from anthill.case.orchestration.verification_admission import (
    _investigation_target,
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
from anthill.case.presentation import render_task_initialization, render_verification_report
from anthill.case.scoping import grant_exact_targets, initialize_scope
from anthill.case.scoping_seed import combine_scope_priors, operator_scope_prior
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import BudgetExceeded, ContractViolation
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    CliCaptureAccess,
    EvaluateAction,
    VerificationAssignment,
    VerificationGoal,
    VerificationPurpose,
    VerificationReport,
    VerificationTurnProposal,
)
from anthill.contracts.network import READ_CLI, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopePrior
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import (
    CASE_MODEL_CALL_LIMIT,
    CASE_MODEL_SECONDS,
    MeteredStructuredModel,
    StructuredModel,
)
from anthill.diagnosis.hypothesis_verification import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.diagnosis.scoping import (
    InterpretationGap,
    ScopingAgent,
    ScopingAgentRequest,
    detect_gaps,
    merge_interpretation,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import (
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.network.containerlab import LabSnapshot
from anthill.network.context import (
    NetworkContextView,
    initial_network_context,
    register_relations,
)
from anthill.network.derivation import (
    DerivationGap,
    RelationDerivation,
    relations_from_reported_context,
)
from anthill.network.environment import ContainerlabSession
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    PARSER_VERSION,
    READ_BGP_PEER_STATUS,
    SEMANTIC_MODEL_VERSION,
    VRRP_PARSER_VERSION,
)
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.raw_outputs import RawOutputStore
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.predicates import PredicateRegistry, build_first_registry
from anthill.verification.requirements import EvidenceRequirementResolver
from anthill.verification.semantics import SemanticsProfileRegistry

DEFAULT_QUOTAS: Mapping[BudgetResource, int] = {
    BudgetResource.VERIFY_STEP: 32,
    BudgetResource.NETWORK_READ: 24,
}

LAB_QUERY_SCOPE = ReadScope(vrf="default", afi_safi="ipv4")
r"""本实验环境默认的发现查询作用域（Containerlab FRR，default VRF / IPv4 unicast）。

它是**部署策略**：实验只用 default VRF / IPv4，因此发现期间的默认查询作用域选中它，
并有明确的来源（`DiscoveryPass` 的 `query_scope` 绑定与恢复校验都以此为准）。
它**不是**适配器的系统级硬限制：`frr.compile_read` 现在接受任意合法 VRF 与
`ipv4` / `ipv6`，默认作用域只是被选中的值，换成支持多 VRF 的实验时由调用方换一个
作用域即可，不需要改 frr 模板。
"""

_TargetKey = InvestigationTarget
"""计划内精确目标的去重键。

用目标自身做键，而不是手写字段元组：目标一加维度（`interface` / `vrid` /
`sequence` / `peer` …），手写元组就会把不同目标折叠成同一个键，
后出现的目标被静默丢弃，最终表现为“计划只验证了其中一台/一个实例”。
"""

def _evaluation_for(
    base: EvaluationContext, predicates: PredicateRegistry,
) -> Callable[[AtomicClaim], EvaluationContext]:
    """Select models by the registered predicate and object pair."""

    def build(claim: AtomicClaim) -> EvaluationContext:
        spec = predicates.require(claim.predicate, claim.subject.object_type)
        evidence_model = spec.evidence_model_version
        version = (
            spec.semantic_model.model_version if spec.semantic_model is not None
            else spec.checker_model_version or evidence_model
        )
        if version is None or evidence_model is None:
            raise ContractViolation(f"No verification model registered for {spec.key}")
        return base.model_copy(update={
            "checker_model_version": version, "semantic_model_version": evidence_model,
        })

    return build


@dataclass(frozen=True, slots=True)
class _Assembly:
    r"""一次委派所需的已装配依赖（只在 `start()` 内使用）。"""

    goal: VerificationGoal
    assignment: VerificationAssignment
    host: VerificationHost
    gateway: GatekeepingReadGateway
    capabilities: CapabilityRegistry
    findings: MemoryFindingStore
    observations: InMemoryObservationStore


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
    def capability_probe_issues(self) -> Mapping[str, str]: ...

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
        plans: 开发用验证提案序列；可空。为空时只完成 L1 初始化，
            不连接验证 Agent。正式链路应由 General Diagnosis 产出 Goal，
            而不是由操作者提供 Claim Plan。
        host_policy: 可信 Host 授权基线；默认使用个人实验环境的显式假设
            （已部署节点全部只读）。
        scoping_agent: 自然语言兜底端口；为空时确定性解释处理不了的部分只能
            记录缺口（缺症状则拒绝任务），不会伪造结论。
        quotas: 单个委派的局部预算配额。
        wall_time_seconds: 单个委派的墙钟时限。
        max_rounds: Verifier 的最大规划轮数。
        discovery_reads: 初始化阶段一轮受控发现允许的只读次数；0 表示只规划不执行。
        discovery_scope: 发现读取使用的查询作用域；默认取当前实验模板的作用域，
            为空时准入会给出 `MISSING_QUERY_SCOPE`，不会去猜设备默认值。
        domain_store: SQLite 仓储。提供时保存初始化与每次发现执行的领域状态。
        initial_scoping: 模型诊断前的自主调查上限。None 表示跳过该轮调查。
    """

    def __init__(
        self,
        *,
        environment: DiagnosisEnvironment,
        plans: Sequence[VerificationTurnProposal] = (),
        host_policy: HostPolicy | None = None,
        scoping_agent: ScopingAgent | None = None,
        quotas: Mapping[BudgetResource, int] = DEFAULT_QUOTAS,
        wall_time_seconds: int = 600,
        max_rounds: int = 20,
        capabilities: CapabilityRegistry | None = None,
        discovery_reads: int = 2,
        discovery_scope: ReadScope | None = LAB_QUERY_SCOPE,
        domain_store: SQLiteDomainStore | None = None,
        allow_model_raw_output: bool = False,
        model_factory: Callable[[DiagnosisTrace], StructuredModel] | None = None,
        semantics_directory: Path | None = None,
        probe_capabilities: bool = False,
        initial_scoping: InitialScopingLimits | None = None,
        delegated_scoping_seconds: float = SCOPING_SECONDS,
        gate_gda_reads_until_first_handoff: bool = True,
        trace_action_tags: bool = False,
        first_action_batch: bool = True,
        validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
    ) -> None:
        if wall_time_seconds <= 0:
            raise ContractViolation("wall_time_seconds must be positive")
        if discovery_reads < 0:
            raise ContractViolation("discovery_reads must be non-negative")
        self._environment = environment
        self._capabilities = containerlab_capabilities() if capabilities is None else capabilities
        self._plans = [plan.model_copy(deep=True) for plan in plans]
        self._host_policy = host_policy
        self._scoping_agent = scoping_agent
        self._quotas = dict(quotas)
        self._wall_time_seconds = wall_time_seconds
        self._max_rounds = max_rounds
        self._discovery_reads = discovery_reads
        self._discovery_scope = discovery_scope
        if model_factory is not None and (plans or scoping_agent is not None):
            raise ContractViolation("live diagnosis and development agent overrides are exclusive")
        self._domain_store = domain_store
        self._model_factory = model_factory
        self._allow_model_raw_output = allow_model_raw_output
        self._probe_capabilities = probe_capabilities
        self._initial_scoping = initial_scoping
        self._delegated_scoping_seconds = delegated_scoping_seconds
        self._gate_gda_reads_until_first_handoff = gate_gda_reads_until_first_handoff
        self._trace_action_tags = trace_action_tags
        self._first_action_batch = first_action_batch
        self._validate_conclusion = validate_conclusion
        directory = (
            semantics_directory if semantics_directory is not None
            else Path(__file__).resolve().parents[3] / "config/semantics"
        )
        try:
            self._semantics_profiles = SemanticsProfileRegistry.load_directory(directory)
        except (OSError, ValueError):
            self._semantics_profiles = SemanticsProfileRegistry()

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
        deadline = started + min(self._wall_time_seconds, CASE_MODEL_SECONDS)

        # 2-3. 能力集合是本地注册表；连接已部署实验，取得可信节点清单。
        capabilities = self._capabilities
        session = (await self._environment.connect()).with_raw_outputs(raw_outputs)

        trace = DiagnosisTrace(
            command.case_id, self._domain_store, trace_action_tags=self._trace_action_tags,
        )
        model = self._model_factory(trace) if self._model_factory is not None else None
        if model is not None:
            case_budget = BudgetLedger({
                **(ACCESS_LIMITS if self._domain_store is not None else {}),
                BudgetResource.LLM_CALL: CASE_MODEL_CALL_LIMIT,
                **self._quotas,
                BudgetResource.SCOPE_PIVOT: 2,
            })
            model = MeteredStructuredModel(
                model, case_budget, deadline,
                session.topology.lab_name
                if self._probe_capabilities or self._initial_scoping is not None else None,
            )
            trace.append("diagnosis_started", {
                "case_id": command.case_id,
                "scenario_id": command.scenario_id,
                "runtime": runtime_source_identity(),
                "llm_call_limit": case_budget.limits[BudgetResource.LLM_CALL],
                "first_action_batch": self._first_action_batch,
                "semantics_profiles": {
                    profile.profile_id: profile.digest
                    for profile in self._semantics_profiles.all_profiles()
                },
            })

        # 4-5. Host 按确定性用户约束核定授权，Scoping Agent 补齐调查线索。
        policy, interpretation, notes, scope_prior = await self._interpret(
            command, draft=draft, session=session, capabilities=capabilities,
            model=model, trace=trace
        )

        # 6. 直接构建扩展后的 TaskContract：g/π/ω/η 一次写全。
        task = self._contract(command=command, interpretation=interpretation, policy=policy)

        # 7. 初始范围来自 TaskContract，不依赖任何预设 Claim Plan。
        scope, case = self._initialize_scope(
            task=task, command=command, session=session, prior=scope_prior
        )
        # 7b/7c. 需求提议获得身份与状态；局部网络关系只从连接陈述派生，
        #        节点清单不生成任何边，派生不出的陈述留在 gaps 里随结果展示。
        case_context, network_context, relation_derivation = self._seed_domain(
            case=case, scope=scope, task=task, session=session
        )
        context = self._context(session, sorted(policy.readable_devices))
        epochs = ContextEpochs(
            config_epoch=context.get("config_epoch"), state_epoch=context.get("state_epoch")
        )

        # 8. 正常路径先执行受控发现，再按装配选择是否启动 Supervisor。
        if not self._plans:
            return await self._initial_result(
                case=case,
                scope=scope,
                case_context=case_context,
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

        # 9. 非就绪范围（DISCOVERY_REQUIRED / BLOCKED）不得执行设备级验证：没有可定位
        #    对象时，任何 Claim 都只能靠“反正都能读”去猜，而这正是退化路径要避免的事。
        if not scope.ready:
            raise ContractViolation(
                f"SCOPE_NOT_READY: {scope.readiness.value}; device-level verification "
                f"needs a resolved target ({scope.readiness_detail})"
            )

        # 10. 有开发用计划：Host 在活动范围内收窄出精确目标并签发委派。
        return await self._verification_result(
            case=case,
            scope=scope,
            case_context=case_context,
            network_context=network_context,
            session=session,
            capabilities=capabilities,
            task=task,
            context=context,
            epochs=epochs,
        )

    async def recover_diagnosis(
        self, case_id: str, *, current_epochs: ContextEpochs | None = None,
    ) -> dict[str, JsonValue]:
        """Open the Case locally. Epochs come from the calling Host's current snapshot."""
        store = self._domain_store
        if store is None:
            raise ContractViolation("diagnosis recovery requires a SQLite domain store")

        def make_host(
            tx: DomainTransaction, case: CaseRecord, ledger: InMemoryEvidenceLedger,
        ) -> VerificationHost:
            capabilities = self._capabilities
            predicates = build_first_registry()
            findings = MemoryFindingStore()
            for finding in tx.findings(case_id):
                findings.put_if_absent(finding)
            runtime = VerificationRuntime(
                resolver=EvidenceRequirementResolver(capabilities, predicates=predicates),
                ledger=ledger, store=findings, profiles=self._semantics_profiles,
                parser_versions=frozenset({
                    PARSER_VERSION, CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION,
                }),
            )
            base = EvaluationContext(
                **(current_epochs or ContextEpochs()).model_dump(),
                checker_model_version=SEMANTIC_MODEL_VERSION,
            )
            return VerificationHost(
                case=case, active_scope=tx.scope(case_id), diagnosis_revision=0,
                assignments={}, budget=BudgetLedger({}),
                permissions=ReadPermissionPolicy(
                    set(case.task.allowed_operations) & (capabilities.operations | {READ_CLI}),
                    set(case.task.denied_operations),
                ),
                runtime=runtime, evaluation_for=_evaluation_for(base, predicates),
            )

        def project(
            tx: DomainTransaction, case: CaseRecord, events: tuple[dict[str, JsonValue], ...],
        ) -> dict[str, JsonValue]:
            return recover_epistemic_projection(
                tx, store, case, events, epochs=current_epochs, host_policy=self._host_policy,
                allow_raw=self._allow_model_raw_output, freshness_seconds=self._wall_time_seconds,
                make_host=make_host,
            )

        return await to_thread(recover_diagnosis_trace, store, case_id, project=project)

    async def resume_discovery(self, case_id: str) -> DiscoveryRecovery:
        """Replan open needs after reconciling the stored discovery state."""
        store = self._domain_store
        if store is None:
            raise ContractViolation("discovery recovery requires a SQLite domain store")
        state = await to_thread(recover_discovery, store, case_id)
        if any(attempt.status.in_flight for attempt in state.attempts):
            raise ContractViolation(f"DISCOVERY_LEASE_ACTIVE: {case_id}")
        if (
            state.case.status is not CaseStatus.CREATED
            or not state.context.open_needs
            or state.budget.available(BudgetResource.NETWORK_READ) == 0
        ):
            return state
        binding = state.binding
        if binding is None or binding.config_epoch is None:
            raise ContractViolation(f"DISCOVERY_BINDING_UNAVAILABLE: {case_id}")
        if binding.query_scope != self._discovery_scope:
            raise ContractViolation(f"DISCOVERY_QUERY_SCOPE_CHANGED: {case_id}")
        session = (await self._environment.connect()).with_raw_outputs(store.raw_outputs(case_id))
        if (
            session.snapshot is None
            or binding.lab_name != session.topology.lab_name
            or binding.config_epoch != session.snapshot.config_epoch
        ):
            raise ContractViolation(f"DISCOVERY_LAB_CHANGED: {case_id}")
        capabilities = self._capabilities
        host_policy = self._host_policy or default_lab_host_policy(
            deployed_devices=session.topology.devices,
            registered_operations=capabilities.operations,
        )
        if (
            not state.case.task.readable_devices
            <= host_policy.readable_devices - host_policy.denied_read_devices
            or not state.case.task.allowed_operations
            <= host_policy.allowed_operations - host_policy.denied_operations
        ):
            raise ContractViolation(f"DISCOVERY_POLICY_CHANGED: {case_id}")
        ledger = InMemoryEvidenceLedger()
        for record in state.evidence:
            ledger.append_once(record)
        await self._discover(
            case=state.case,
            scope=state.scope,
            case_context=state.context,
            network_context=state.network_view,
            session=session,
            capabilities=capabilities,
            ledger=ledger,
            budget=state.budget,
            resumed_round=state.next_round,
            recovered_attempts=state.query_history,
        )
        return await to_thread(recover_discovery, store, case_id)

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
    ) -> tuple[EffectivePolicy, TaskInterpretation, list[str], ScopePrior | None]:
        r"""在确定性 draft 之上核定授权，必要时用 Scoping Agent 补齐调查线索。

        `draft` 由调用方先算好传入：它是纯函数，必须在连接实验之前完成，
        这样“问题本身无法解释”的失败不会以“先连了一次设备”为前提。

        **为什么先核定再问 Agent**

        Agent 需要知道“现在能读哪些设备”才能给出有意义的候选。
        访问策略以确定性解析的用户约束和 Host 策略为准。

        **未解析的用户限制必须澄清**

        检测到未解析的限制时，候选和原文引用不足以证明每条限制均已正确处理，
        因此必须阻断并要求澄清。其他非阻塞缺口可写入 notes 后继续。

        Returns:
            `(核定后的策略, 完整解释, 备注, Scope 先验)`；`ScopePrior` 在操作者
            给出协议域提示或 Agent 参与时非空，两者会先合并再一起核定。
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
        # 操作者的协议域提示也只是一条待核定的提议：它不写进 π，也不绕过范围审定。
        operator_prior = operator_scope_prior(
            command.protocol_domains,
            rationale=(
                "operator explicitly asked to look at "
                + ", ".join(sorted(command.protocol_domains))
                if command.protocol_domains
                else ""
            ),
        )
        scope_prior: ScopePrior | None = operator_prior
        notes = list(draft.notes)
        scoping_agent = ModelScopingAgent(model) if model is not None else self._scoping_agent
        proposal = None
        if scoping_agent is not None and (gaps or model is not None):
            request = ScopingAgentRequest(
                case_id=command.case_id,
                question=command.question,
                draft=draft,
                gaps=gaps,
                known_devices=tuple(sorted(session.topology.devices)),
                readable_devices=tuple(sorted(policy.readable_devices)),
                allowed_operations=tuple(sorted(policy.allowed_operations)),
                device_platforms={
                    device: platform
                    for device, platform in session.adapter().device_platforms.items()
                    if device in policy.readable_devices
                },
                device_capabilities={
                    device: {op: status for op, status in ops.items()
                             if op in policy.allowed_operations - policy.denied_operations}
                    for device, ops in session.topology.device_capabilities.items()
                    if device in policy.readable_devices
                },
                preliminary_task=(
                    self._contract(
                        command=command, interpretation=draft.require_goal(), policy=policy,
                    ) if model is not None and draft.goal is not None else None
                ),
            )
            try:
                proposal = await scoping_agent.interpret(request)
            except (ModelCallFailed, BudgetExceeded) as exc:
                notes.append(f"scoping model unavailable: {exc}")
            if proposal is not None and model is not None and trace is not None:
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
        if InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in gaps or unresolved_quotes:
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
            scope_prior = combine_scope_priors(operator_prior, proposal.scope_prior)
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
                    "no scoping agent configured" if scoping_agent is None
                    else "no usable Scoping Agent proposal"
                )
                notes.append(
                    f"gap: {gap.value} (deterministic interpreter could not resolve it; "
                    f"{explanation})"
                )

        if interpretation is None:
            interpretation = draft.require_goal(gaps=gaps)
        return policy, interpretation, notes, scope_prior

    def _contract(
        self,
        *,
        command: StartDiagnosisCommand,
        interpretation: TaskInterpretation,
        policy: EffectivePolicy,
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
            output_spec=interpretation.output_spec,
            reported_context=interpretation.reported_context,
            scope_seeds=extract_seeds(
                goal=interpretation.goal,
                reported_context=interpretation.reported_context,
            ),
        )

    def _initialize_scope(
        self,
        *,
        task: TaskContract,
        command: StartDiagnosisCommand,
        session: DiagnosisSession,
        prior: ScopePrior | None,
    ) -> tuple[InvestigationScope, CaseRecord]:
        r"""由 $g,\eta,\pi$ 建立初始范围，并生成 Case 外壳。

        范围只由症状、已报告上下文、授权与已部署节点清单决定；就绪与否在这里定下，
        调用方不得在非就绪时补一个“全部可读设备”的退化范围。
        """
        scope = initialize_scope(
            task=task,
            case_id=command.case_id,
            known_topology=session.topology.devices,
            prior=prior,
        )
        return scope, CaseRecord(case_id=command.case_id, task=task)

    def _seed_domain(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        task: TaskContract,
        session: DiagnosisSession,
    ) -> tuple[CaseContext, NetworkContextView, RelationDerivation]:
        r"""播种 Case Context 与局部网络关系视图。

        **需求在这里获得身份与状态**：范围只保留不可变快照，回答一条需求不会产生
        新的范围版本（`revision(N)` 与 `revision(ρ)` 相互独立）。

        **只有明确的连接陈述才成边**：节点清单不生成任何关系，派生不出的陈述留在
        gaps 里随结果一起展示，不猜、不补接口。
        """
        case_context = initial_case_context(case_id=case.case_id, scope=scope)
        relation_derivation = relations_from_reported_context(
            case_id=case.case_id,
            reported_context=task.reported_context,
            known_devices=session.topology.devices,
        )
        network_context = register_relations(
            initial_network_context(case.case_id), relation_derivation.relations
        ).view
        return case_context, network_context, relation_derivation

    async def _initial_result(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        case_context: CaseContext,
        network_context: NetworkContextView,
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
        deadline: float,
    ) -> CaseRunResult:
        r"""正式入口先提交初始化和发现结果，再按装配选择是否运行 Supervisor。

        确定性发现保留本地读取上限。模型路径将前置采集和后续调查计入同一个 Case 预算。

        状态固定为 `CREATED`：没有 `DiagnosisDecisionProposal`，就不伪造 L5 结论。
        """
        ledger = InMemoryEvidenceLedger()
        budget = (
            case_budget if case_budget is not None
            else BudgetLedger({BudgetResource.NETWORK_READ: self._discovery_reads})
        )
        if (
            model is not None and self._probe_capabilities
            and isinstance(session, ContainerlabSession)
        ):
            session = await self._probe_live_capabilities(case, session, budget, deadline, trace)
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
                case_context,
                network_context,
                budget,
                "DISCOVERY",
                binding=DiscoveryBinding(
                    lab_name=session.topology.lab_name,
                    config_epoch=epochs.config_epoch,
                    state_epoch=epochs.state_epoch,
                    query_scope=self._discovery_scope,
                ),
            )
        discovery = await self._discover(
            case=case,
            scope=scope,
            case_context=case_context,
            network_context=network_context,
            session=session,
            capabilities=capabilities,
            ledger=ledger,
            budget=budget,
            deadline=deadline if model is not None else None,
        )
        if discovery is not None:
            case_context = discovery.context
            network_context = discovery.network_view
            scope = discovery.scope or scope
        if model is not None:
            trace.record("scoping_approved", scope)
            return await run_diagnosis(
                case=case, scope=scope, case_context=case_context,
                network_context=network_context, capabilities=capabilities,
                epochs=epochs, ledger=ledger, model=model, trace=trace, discovery=discovery,
                budget=budget, read_deadline=deadline,
                read_wall_time_seconds=self._wall_time_seconds, max_rounds=self._max_rounds,
                inventory=inventory,
                capability_probe_issues=session.capability_probe_issues,
                initial_scoping=self._initial_scoping,
                delegated_scoping_seconds=self._delegated_scoping_seconds,
                gate_gda_reads_until_first_handoff=self._gate_gda_reads_until_first_handoff,
                first_action_batch=self._first_action_batch,
                allow_model_raw_output=self._allow_model_raw_output,
                read_gateway=lambda active_case, observations, initiator: session.gateway(
                    case=active_case, capabilities=capabilities, observations=observations,
                    permissions=ReadPermissionPolicy(
                        set(active_case.task.allowed_operations),
                        set(active_case.task.denied_operations),
                    ),
                    initiator=initiator,
                ),
                assemble=lambda active, goal, targets, budget, operation, cli: self._assemble(
                    case=case, scope=active, session=session, capabilities=capabilities,
                    goal=goal, targets=targets, budget=budget, ledger=ledger,
                    requested_operation=operation, cli_capture_commands=cli,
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
                case_context=case_context,
                network_context=network_context,
                network_gaps=network_gaps,
                discovery=discovery,
                capabilities=capabilities,
            ),
            context_pack=build_context_pack(
                case=case,
                scope=scope,
                context=case_context,
                network_view=network_context,
                ledger=ledger,
                capabilities=capabilities,
                budget=budget,
                budget_stage="DISCOVERY",
                epochs=epochs,
                discovery=discovery,
            ),
        )

    async def _verification_result(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        case_context: CaseContext,
        network_context: NetworkContextView,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        task: TaskContract,
        context: Mapping[str, str],
        epochs: ContextEpochs,
    ) -> CaseRunResult:
        r"""有开发用 Claim Plan 时的结果：装配一次委派，跑 Agent，再提交材料。

        持久化分两次：委派前写入初始领域状态与 `VERIFICATION` 预算，委派后写入
        观测、证据、失效事件与 Finding。这样崩溃恢复能看到“已开始但未完成”的
        真实状态，而不是要么什么都没有、要么全部齐全。

        状态固定为 `ABSTAINED`：即使 Goal 已回答，也没有 L5 决策提案。
        """
        assembly = self._assemble(
            case=case,
            scope=scope,
            session=session,
            capabilities=capabilities,
        )
        if self._domain_store is not None:
            await to_thread(
                self._persist_initial,
                self._domain_store,
                case,
                scope,
                case_context,
                network_context,
                assembly.host.budget,
                "VERIFICATION",
            )
            running = case.advance(CaseStatus.RUNNING)
            with self._domain_store.transaction() as tx:
                tx.replace(running, case.revision)
            case = running
        agent = HypothesisVerificationAgent(
            planner=FakeVerificationPlanner(self._plans),
            host=assembly.host,
            gateway=assembly.gateway,
            interpreter=ObservationInterpreter(assembly.capabilities),
            max_rounds=self._max_rounds,
        )

        report = await assembly.host.delegate(assembly.assignment.assignment_ref, agent)
        network_context = register_relations(network_context, assembly.host.relations).view
        committed: dict[str, VerificationFinding] = {}
        finding_claims: list[tuple[AtomicClaim, VerificationFinding]] = []
        for ref in report.finding_refs:
            finding = assembly.findings.get(ref)
            if finding is not None:
                committed[ref] = finding
                claim = assembly.host.claim_for_finding(ref)
                if claim is not None:
                    finding_claims.append((claim, finding))

        if self._domain_store is not None:
            await to_thread(
                self._persist_verification, self._domain_store, case, assembly, committed, report,
                epochs, self._wall_time_seconds,
            )

        return CaseRunResult(
            case_id=case.case_id,
            status=CaseStatus.ABSTAINED,
            diagnosis_ref=f"verification-report:{report.assignment_ref}",
            rendered_answer=render_verification_report(
                report,
                findings=committed,
                context=context,
                output_spec=task.output_spec,
            ),
            context_pack=build_context_pack(
                case=case,
                scope=scope,
                context=case_context,
                network_view=network_context,
                ledger=assembly.host.runtime.ledger,
                capabilities=capabilities,
                budget=assembly.host.budget,
                budget_stage="VERIFICATION",
                epochs=epochs,
                observations=assembly.observations.all_for_case(case.case_id),
                findings=finding_claims,
            ),
        )

    @staticmethod
    def _persist_initial(
        store: SQLiteDomainStore,
        case: CaseRecord,
        scope: InvestigationScope,
        context: CaseContext,
        view: NetworkContextView,
        budget: BudgetLedger,
        stage: str,
        *,
        binding: DiscoveryBinding | None = None,
    ) -> None:
        with store.transaction() as tx:
            tx.create(case)
            tx.create_scope(scope)
            tx.create_context(context)
            tx.create_network_view(case.case_id)
            tx.register_relations(case.case_id, view.relations, expected_revision=0)
            tx.create_budget(case.case_id, stage, budget)
            if binding is not None:
                tx.create_discovery_binding(case.case_id, binding)

    @staticmethod
    def _persist_verification(
        store: SQLiteDomainStore,
        case: CaseRecord,
        assembly: _Assembly,
        findings: Mapping[str, VerificationFinding],
        report: VerificationReport,
        epochs: ContextEpochs,
        freshness_seconds: int,
    ) -> None:
        with store.transaction() as tx:
            VerificationCaseApplication._persist_material(
                tx, case.case_id, assembly.observations, assembly.host.runtime.ledger
            )
            tx.replace_budget(
                case.case_id, "VERIFICATION", assembly.host.budget, expected_revision=0
            )
            tx.register_relations(
                case.case_id, assembly.host.relations,
                expected_revision=tx.network_view(case.case_id).revision,
            )
            for finding in findings.values():
                tx.append_finding(case.case_id, finding)
            now = datetime.now(UTC)
            checkpoint = EpistemicCommit(
                assignment=assembly.assignment, task=case.task, hypothesis_revisions={},
                interpretation_revisions={}, epochs=epochs, freshness_seconds=freshness_seconds,
                context=AssessmentContext(assembly.assignment.granted_scope.revision, False),
                records=report.accepted_assessments, finding_claims={
                    ref: claim for ref in findings
                    if (claim := assembly.host.claim_for_finding(ref)) is not None
                },
                available_resources={
                    key.value: assembly.host.budget.available(key)
                    for key in assembly.host.budget.limits
                },
                committed_at=now, termination="REPORTED",
            )
            checkpoint.validate_commit(tx, report)
            tx.append_diagnosis_event(case.case_id, len(tx.diagnosis_events(case.case_id)) + 1, {
                "kind": "verification_report",
                "recorded_at": now.isoformat(),
                "payload": report.model_dump(mode="json"),
                "epistemic_commit": checkpoint.model_dump(
                    mode="json", exclude={"records", "knowledge"},
                ),
            })
            tx.replace(
                case.advance(CaseStatus.ABSTAINED),
                expected_revision=case.revision,
            )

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

    async def _probe_live_capabilities(
        self, case: CaseRecord, session: ContainerlabSession, budget: BudgetLedger,
        deadline: float, trace: DiagnosisTrace,
    ) -> ContainerlabSession:
        if READ_BGP_PEER_STATUS not in case.task.allowed_operations - case.task.denied_operations:
            return session

        dispatched: list[str] = []

        def charge(device: str) -> None:
            key = f"capability-probe:{device}"
            cost = {BudgetResource.NETWORK_READ: 1}
            budget.reserve(key, cost)
            budget.commit(key, cost)
            dispatched.append(device)
            trace.append("capability_probe_dispatched", {
                "device": device, "operation": READ_BGP_PEER_STATUS, "physical_reads": 1,
            })

        eligible = sorted(
            (device for device in session.topology.devices if case.task.can_read(device)),
            key=lambda device: (device not in case.task.scope_seeds, device),
        )
        probe_deadline = min(deadline, monotonic() + 20)
        for device in eligible:
            seconds = probe_deadline - monotonic()
            if (seconds <= 0 or len(dispatched) >= 2
                or budget.available(BudgetResource.NETWORK_READ) <= 2):
                break
            try:
                async with timeout(seconds):
                    session = await session.probe_device_capabilities(
                        devices=(device,), on_dispatch=charge,
                    )
            except TimeoutError:
                session = replace(session, capability_probe_issues={
                    **session.capability_probe_issues, device: "PROBE_TIMEOUT",
                })

        trace.append("capability_probe", {
            "probed_devices": list(dispatched),
            "physical_reads": len(dispatched),
            "device_capabilities": {
                device: dict(ops) for device, ops in session.topology.device_capabilities.items()
                if case.task.can_read(device)
            },
            "issues": dict(session.capability_probe_issues),
        })
        return session

    async def _discover(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        case_context: CaseContext,
        network_context: NetworkContextView,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        ledger: InMemoryEvidenceLedger,
        budget: BudgetLedger,
        resumed_round: int | None = None,
        recovered_attempts: Sequence[DiscoveryAttempt] = (),
        deadline: float | None = None,
    ) -> DiscoveryPass | None:
        r"""有未决需求时做一轮受控发现；没有未决需求时返回 `None`。

        **为什么返回 `None` 而不是空结果**

        “本轮什么都没做”和“本轮尝试过但全部被跳过”是两种不同的状态：前者不该在
        输出里出现任何发现段落，后者必须如实列出每条需求被拦在哪一步。

        **上限为 0 仍然规划**

        `discovery_reads=0` 是“不读取设备”，不是“不处理需求”。已有上下文（目录、
        关系、证据）足以回答的需求仍会以零次读取提交为 `RESOLVED`；需要新读取的
        需求记为 `deferred`，不占额度也不判 `BLOCKED`。

        **预算与材料**

        - `discovery_reads` 限制本轮读取，模型路径同时受 Case 全局预算和时限约束；
        - 初始化提供本轮账本，观测证据按身份幂等追加；轮次结束后由结果投影
          读取相关证据的摘要；
        - 设备目录来自运行时发现的节点清单，用于把需求里的对象线索解析成设备身份，
          也可以直接回答设备级对象身份需求。
        """
        if not case_context.open_needs:
            return None
        permissions = ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations)
        )
        snapshot = session.snapshot
        inventory = attested_inventory(
            lab_name=session.topology.lab_name,
            devices=session.topology.devices,
            source_ref=session.inventory_source_ref,
            config_epoch=None if snapshot is None else snapshot.config_epoch,
            device_capabilities=session.topology.device_capabilities,
        )
        persistence = None
        if self._domain_store is not None:
            persistence = SQLiteDiscoveryPersistence(
                self._domain_store,
                scope=scope,
                context=case_context,
                network_view=network_context,
                inventory=inventory,
                epochs=ContextEpochs(
                    config_epoch=inventory.config_epoch,
                    state_epoch=None if snapshot is None else snapshot.state_epoch,
                ),
            )
        max_reads = self._discovery_reads
        if deadline is not None:
            max_reads = min(max_reads, max(0, budget.available(BudgetResource.NETWORK_READ) - 2))
        return await run_context_discovery(
            case=case,
            scope=scope,
            context=case_context,
            network_view=network_context,
            ledger=ledger,
            capabilities=capabilities,
            permissions=permissions,
            budget=budget,
            gateway=session.gateway(
                case=case,
                capabilities=capabilities,
                # The Gateway buffers the result; the Host owns the domain transaction.
                observations=InMemoryObservationStore(),
                permissions=permissions,
            ),
            max_reads=max_reads,
            deadline=deadline,
            inventory=inventory,
            query_scope=self._discovery_scope,
            request_id_prefix=f"discovery:{case.case_id}",
            persistence=persistence,
            resumed_round=resumed_round,
            recovered_attempts=recovered_attempts,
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
            host_policy=self._host_policy
            or default_lab_host_policy(
                deployed_devices=session.topology.devices,
                registered_operations=capabilities.operations,
            ),
            user_constraints=constraints,
            cli_requested_devices=command.requested_read_devices,
            registered_operations=capabilities.operations,
        )

    def _exact_targets(
        self, *, scope: InvestigationScope, task: TaskContract
    ) -> tuple[InvestigationTarget, ...]:
        r"""从开发用 Claim Plan 提取精确目标，并限制在已授权活动范围内。

        这一步不是 Scoping：它只把“要看哪里”细化成“这一次查哪些精确目标”。
        超出活动范围或不可读的候选会被丢弃；全部被丢弃则视为计划与范围不一致。

        Raises:
            ContractViolation: 计划中没有任何可映射且在范围内的目标。
        """
        targets: dict[_TargetKey, InvestigationTarget] = {}
        for plan in self._plans:
            if not isinstance(plan.action, EvaluateAction):
                continue
            for item in plan.action.claims:
                target = _investigation_target(item.claim)
                if target is None:
                    continue
                if not task.can_read(target.device) or not scope.admits(target):
                    continue
                targets[target] = target
        if not targets:
            raise ContractViolation(
                "no verification target inside the authorized scope; "
                "the development plan does not match the initialized scope"
            )
        return tuple(targets.values())

    def _assemble(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        session: DiagnosisSession,
        capabilities: CapabilityRegistry,
        goal: VerificationGoal | None = None,
        targets: Sequence[InvestigationTarget] = (),
        budget: BudgetLedger | None = None,
        ledger: InMemoryEvidenceLedger | None = None,
        requested_operation: str | None = None,
        cli_capture_commands: dict[str, dict[str, CliCaptureAccess]] | None = None,
    ) -> _Assembly:
        r"""装配运行时、网关与 Host，并签发一次委派。"""
        now = datetime.now(UTC)
        live = goal is not None
        assignment_ref = f"assignment:{uuid4()}" if live else f"assignment:{case.case_id}"
        granted_scope = grant_exact_targets(
            scope,
            targets if live else self._exact_targets(scope=scope, task=case.task),
            scope_id=f"{assignment_ref}:grant",
            rationale="exact verification selectors reviewed against the active scope",
        )
        permissions = ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations)
        )
        ledger = ledger if ledger is not None else InMemoryEvidenceLedger()
        findings = MemoryFindingStore()
        predicates = build_first_registry()
        resolver = EvidenceRequirementResolver(capabilities, predicates=predicates)
        parser_versions = frozenset({PARSER_VERSION, CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION})
        runtime = VerificationRuntime(
            resolver=resolver,
            ledger=ledger,
            store=findings,
            parser_versions=parser_versions,
            profiles=self._semantics_profiles,
        )
        snapshot = session.snapshot
        evaluation = EvaluationContext(
            config_epoch=snapshot.config_epoch if snapshot is not None else None,
            state_epoch=snapshot.state_epoch if snapshot is not None else None,
            checker_model_version=SEMANTIC_MODEL_VERSION,
        )
        budget = budget if budget is not None else BudgetLedger(dict(self._quotas))
        resources = set(self._quotas)
        if live:
            resources.update(ACCESS_LIMITS, (BudgetResource.LLM_CALL,))
        local_quotas = {
            resource: amount for resource in sorted(resources)
            if (amount := budget.available(resource)) > 0
        }
        if live:
            calls = local_quotas.get(BudgetResource.LLM_CALL, 0)
            if calls < 2:
                raise BudgetExceeded("VERIFICATION_REQUIRES_REPORT_AND_PARENT_FOLLOW_UP")
            # Two calls can fund a report using existing material and a parent decision.
            # A third call adds one investigation or independent evaluation opportunity.
            parent_calls = 2 if calls >= 4 else 1
            local_quotas[BudgetResource.LLM_CALL] = min(calls - parent_calls, 2 * calls // 3)
        if not local_quotas:
            raise BudgetExceeded("VERIFICATION_BUDGET_EXHAUSTED")
        goal = goal if goal is not None else VerificationGoal(
            goal_id=f"goal:{case.case_id}",
            case_id=case.case_id,
            diagnosis_revision=0,
            question=case.task.question,
            purpose=VerificationPurpose.RESOLVE_CAUSAL_LINK,
            requested_scope_ref=scope.scope_id,
            evaluation_context_ref=f"eval:{case.case_id}",
            expected_decision_impact=(
                "决定目标对象在观测范围内是否存在；不直接构成配置级根因结论。"
            ),
        )
        formal_operations = (
            (requested_operation,) if requested_operation is not None else
            (VERIFICATION_OPERATIONS & capabilities.operations & case.task.allowed_operations)
            - case.task.denied_operations if live else case.task.allowed_operations
        )
        assignment = issue_verification_assignment(
            goal=goal,
            case=case,
            requested_scope=scope,
            active_scope=scope,
            granted_scope=granted_scope,
            requested_operations=formal_operations,
            host_authorized_operations=case.task.allowed_operations,
            installed_operations=capabilities.operations | {READ_CLI},
            observation_operations=capabilities.operations | {READ_CLI} if live else (),
            allow_decisive_claims=not live or requested_operation is not None,
            allow_normalized_config=live,
            cli_capture_commands=cli_capture_commands,
            case_budget=budget,
            quotas=local_quotas,
            assignment_ref=assignment_ref,
            authorization_ref=f"lab:{session.topology.lab_name}",
            budget_lease_ref=f"lease:{uuid4()}",
            now=now,
            deadline=now + timedelta(seconds=self._wall_time_seconds),
            wall_time_seconds=self._wall_time_seconds,
        )
        host = VerificationHost(
            case=case,
            active_scope=scope,
            diagnosis_revision=goal.diagnosis_revision,
            assignments={assignment.assignment_ref: assignment},
            budget=budget,
            permissions=permissions,
            runtime=runtime,
            evaluation_for=_evaluation_for(evaluation, predicates),
            # Goal 完成判据由 Host 维护：所有被标为 DECISIVE 的 Claim 都有终局裁决
            # 才算回答。这里不再注入 `lambda _goal, items: bool(items)` —— 它会让
            # 多 Claim Goal 在第一条命题出结果时就结束。见 T04。
            # parser_version 保持 None：策略闭包由配置解析器（CONFIG_PARSER_VERSION）
            # 供给侧证据驱动，若收窄到 {PARSER_VERSION} 会把配置片段全部滤掉。
            parser_version=None,
            now=lambda: datetime.now(UTC),
        )
        observations = InMemoryObservationStore()
        gateway = session.gateway(
            case=case,
            capabilities=capabilities,
            observations=observations,
            permissions=permissions,
        )
        return _Assembly(
            goal=goal,
            assignment=assignment,
            host=host,
            gateway=gateway,
            capabilities=capabilities,
            findings=findings,
            observations=observations,
        )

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
