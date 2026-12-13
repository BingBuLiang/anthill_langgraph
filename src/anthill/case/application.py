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
  -> [模型诊断] Host 运行注册角色，Case 汇总正式结果或停止快照
  -> [无模型] 返回 CREATED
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
- 入口核对用户输入，Host 核定授权、预算和委派；Case 负责装配与生命周期；
- Topology 从报告的连接陈述建立初始关系，未能推导的线索保留为缺口；
- 不部署、不重建、不销毁拓扑，只连接已经运行的实验；
- 没有配置诊断模型时只初始化，不能把执行失败当成 Agent 给出的结论。
"""

from __future__ import annotations

from asyncio import timeout, to_thread
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from pydantic import JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.lifecycle import run_diagnosis
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope
from anthill.entrypoints.input import freeze_task
from anthill.entrypoints.interpretation import (
    draft_interpretation,
)
from anthill.entrypoints.presentation import render_task_initialization
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.host import budget as resources
from anthill.host import task_admission
from anthill.host.budget import BudgetLedger
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.policy import (
    HostPolicy,
)
from anthill.host.scope import initialize_scope
from anthill.host.scoping_budget import (
    DELEGATED_SCOPING_LIMITS,
    INITIAL_SCOPING_LIMITS,
    RESEARCH_SCOPING_LIMITS,
    ScopingLimits,
)
from anthill.host.structured import (
    CASE_MODEL_CALL_LIMIT,
    CASE_MODEL_SECONDS,
    MeteredStructuredModel,
    StructuredModel,
)
from anthill.host.verification_host import open_verification
from anthill.infrastructure.diagnosis_trace import (
    DiagnosisTrace,
    recover_diagnosis_trace,
    runtime_source_identity,
)
from anthill.infrastructure.storage.diagnosis import persist_initial
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.capabilities import (
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.network.derivation import (
    DerivationGap,
)
from anthill.network.environment import ConnectedNetwork, DiagnosisEnvironment
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    PARSER_VERSION,
    VRRP_PARSER_VERSION,
)
from anthill.network.inventory import attested_inventory
from anthill.network.raw_outputs import RawOutputStore
from anthill.reasoning.epistemic_recovery import recover_epistemic_projection
from anthill.topology.ingestion import initial_topology
from anthill.topology.pool import (
    TopologyPool,
)
from anthill.workbench.cognition import cognition_view
from anthill.workbench.context_pack import build_context_pack, initial_context


class VerificationCaseApplication:
    r"""装配初始化、模型驱动的诊断和结果恢复。

    Attributes:
        environment: 已部署实验的接入配置（从 ``.env`` 读出）。
        host_policy: 可信 Host 授权基线；默认使用个人实验环境的显式假设
            （已部署节点全部只读）。
        quotas: 单个委派的局部预算配额。
        wall_time_seconds: 单个委派的墙钟时限。
        max_rounds: Verifier 的最大规划轮数。
        domain_store: SQLite 仓储。提供时保存初始化、调查和验证的领域状态。
        scoping_only: 仅执行初始范围调查，不继续启动一般诊断。
    """

    def __init__(
        self,
        *,
        environment: DiagnosisEnvironment,
        host_policy: HostPolicy | None = None,
        quotas: Mapping[BudgetResource, int | None] = resources.DEFAULT_QUOTAS,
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
            resources.DEFAULT_VERIFICATION_PROTECTION if verification_protection is None else verification_protection
        )
        self._settlement_protection = dict(
            resources.DEFAULT_SETTLEMENT_PROTECTION if settlement_protection is None else settlement_protection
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
        r"""装配一次诊断，或仅创建已核定范围的 Case。

        Args:
            command: 操作者请求；其中的设备只是“希望读取”，不是授权。

        Returns:
            未配置模型时为 CREATED；否则返回本次诊断的正式结果或停止快照。

        Raises:
            TaskInterpretationError: 确定性解释与 Scoping Agent 都没有给出症状。
            LabConfigurationError: ``.env`` 缺项、Engine 不可达或实验未部署。
            PermissionDenied: 请求的设备不在运行时节点清单中，或策略核定后无可用授权。
            ContractViolation: 不能安全核定用户给出的限制。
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
            case_budget = resources.diagnosis_budget(
                self._quotas, model_calls=CASE_MODEL_CALL_LIMIT, persistent=self._domain_store is not None,
                scoping_research=self._scoping_research,
            )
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
        policy, interpretation, notes, seed_hints = await task_admission.interpret_request(
            command, draft=draft, session=session, capabilities=capabilities,
            model=model, trace=trace, host_policy=self._host_policy,
        )

        # 6. 直接构建扩展后的 TaskContract：g/π/ω/η 一次写全。
        task = freeze_task(
            command=command, interpretation=interpretation, policy=policy, seed_hints=seed_hints,
        )

        # 7. 初始范围来自 TaskContract，不依赖任何预设 Claim Plan。
        scope = initialize_scope(
            task=task, case_id=command.case_id, known_topology=session.topology.devices,
            protocol_domains=command.protocol_domains,
        )
        case = CaseRecord(case_id=command.case_id, task=task)
        network_context, network_gaps = initial_topology(case, known_devices=session.topology.devices)
        snapshot = session.snapshot
        epochs = ContextEpochs(
            config_epoch=snapshot.config_epoch, state_epoch=snapshot.state_epoch,
        ) if snapshot is not None else ContextEpochs()

        # 8. 交付初始 Case，配置模型时启动诊断。
        return await self._initial_result(
            case=case,
            scope=scope,
            network_context=network_context,
            session=session,
            capabilities=capabilities,
            notes=notes,
            epochs=epochs,
            network_gaps=network_gaps,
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
                render_graph=cognition_view,
                allow_raw=self._allow_model_raw_output,
                capabilities=self._capabilities,
                parser_versions=frozenset({PARSER_VERSION, CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION}),
            )

        return await to_thread(recover_diagnosis_trace, store, case_id, project=project)

    async def _initial_result(
        self,
        *,
        case: CaseRecord,
        scope: InvestigationScope,
        network_context: TopologyPool,
        session: ConnectedNetwork,
        capabilities: CapabilityRegistry,
        notes: Sequence[str],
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
        protection = None
        if model is not None and not self._scoping_only:
            protection = resources.protect_collaboration(
                budget, verification=self._verification_protection, settlement=self._settlement_protection,
            )
        inventory = attested_inventory(
            lab_name=session.topology.lab_name,
            devices=session.topology.devices,
            source_ref=session.inventory_source_ref,
            config_epoch=epochs.config_epoch,
            device_capabilities=session.topology.device_capabilities,
        )
        if self._domain_store is not None:
            await to_thread(
                persist_initial,
                self._domain_store,
                case,
                scope,
                network_context,
                budget,
                "VERIFICATION" if model is not None else "INITIALIZATION",
            )
        if model is not None:
            if protection is not None:
                trace.append("collaboration_budget", protection)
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
                issue_verification=partial(
                    open_verification, authorization_ref=f"lab:{session.topology.lab_name}",
                    capabilities=capabilities, quotas=self._quotas,
                    research=self._verification_research, wall_time_seconds=self._wall_time_seconds,
                ),
                validate_conclusion=self._validate_conclusion,
            )
        return CaseRunResult(
            case_id=case.case_id,
            status=CaseStatus.CREATED,
            diagnosis_ref=None,
            rendered_answer=render_task_initialization(
                task=case.task,
                scope=scope,
                context=initial_context(lab=session.topology.lab_name, task=case.task, epochs=epochs),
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
