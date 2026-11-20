r"""Case Application：把一次 `StartDiagnosisCommand` 变成一次受约束的验证执行。

**本实现的定位**

当前仓库只装配了 L3/L4 的 Hypothesis Verification Subagent，没有 General
Diagnosis Agent、L5 决策层、Case 仓储与 LangGraph 工作流。因此本应用是一个
**可运行的过渡实现**，只做下列事情，且每件事都对应既有组件：

```text
StartDiagnosisCommand
  -> 连接已部署实验（Containerlab，只读）           # LabEnvironment
  -> Host 在运行时节点清单内核定 requested_read_devices
  -> 冻结 TaskContract + 建立初始 InvestigationScope
  -> 构造 Capability/Runtime/Budget/Gateway/Host     # 既有 L2/L3 组件
  -> 签发 VerificationAssignment
  -> 跑 HypothesisVerificationAgent（单个 Goal）
  -> 用 Presenter 渲染 CaseRunResult
```

**边界**

- 入口（``anthill.entrypoints``）不判断任何 RCA 语义，只调用 `start()`；
- 授权、Scope、预算与委派签发都在这里完成，不交给 Agent 或 CLI 参数；
- 不部署、不重建、不销毁拓扑，只连接已经运行的实验；
- 不伪造 L5 结论：没有 `DiagnosisDecisionProposal`，所以即使 Goal 已回答，
  Case 状态也按 `ABSTAINED` 记录（保留最具体可信的部分成果）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    _investigation_target,
    issue_verification_assignment,
)
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.presentation import render_verification_report
from anthill.contracts.case import CaseRecord, TaskContract
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus, NegativeProofStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoal,
    VerificationPlanProposal,
    VerificationPurpose,
)
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.verification_agent import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import BgpRouteCapability, CapabilityRegistry
from anthill.network.environment import ContainerlabSession, LabEnvironment
from anthill.network.frr import PARSER_VERSION, SEMANTIC_MODEL_VERSION
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver

DEFAULT_QUOTAS: Mapping[BudgetResource, int] = {
    BudgetResource.VERIFY_STEP: 4,
    BudgetResource.NETWORK_READ: 4,
}

_TargetKey = tuple[str, str | None, str | None, str | None, str | None]


@dataclass(frozen=True, slots=True)
class _Assembly:
    r"""一次委派所需的已装配依赖（只在 `start()` 内使用）。"""

    goal: VerificationGoal
    assignment: VerificationAssignment
    host: VerificationHost
    gateway: GatekeepingReadGateway
    capabilities: CapabilityRegistry
    findings: MemoryFindingStore


class VerificationCaseApplication:
    r"""只装配 Hypothesis Verification Subagent 的 Case Application。

    Attributes:
        environment: 已部署实验的接入配置（从 ``.env`` 读出）。
        plans: 待执行的验证提案序列；由外部（当前是 CLI 的 ``--plan`` 文件，
            将来是 General Diagnosis 产出的计划）提供，本类不做 RCA 推理。
        quotas: 单个委派的局部预算配额。
        wall_time_seconds: 单个委派的墙钟时限。
        max_rounds: Agent 的最大规划轮数。
    """

    def __init__(
        self,
        *,
        environment: LabEnvironment,
        plans: Sequence[VerificationPlanProposal],
        quotas: Mapping[BudgetResource, int] = DEFAULT_QUOTAS,
        wall_time_seconds: int = 120,
        max_rounds: int = 4,
    ) -> None:
        if not plans:
            raise ContractViolation("at least one verification plan is required")
        if wall_time_seconds <= 0:
            raise ContractViolation("wall_time_seconds must be positive")
        self._environment = environment
        self._plans = [plan.model_copy(deep=True) for plan in plans]
        self._quotas = dict(quotas)
        self._wall_time_seconds = wall_time_seconds
        self._max_rounds = max_rounds

    async def start(self, command: StartDiagnosisCommand) -> CaseRunResult:
        r"""核定授权、建立 Case 与 Scope，然后委派一次 Goal 验证。

        Args:
            command: 操作者请求；其中的设备只是“希望读取”，不是授权。

        Returns:
            已完成的运行结果；`status` 为 `ABSTAINED`（未提交 L5 结论），
            具体答案与缺口在 `rendered_answer` 中。

        Raises:
            LabConfigurationError: ``.env`` 缺项、Engine 不可达或实验未部署。
            PermissionDenied: 请求的设备不在运行时节点清单中。
            ContractViolation: 提案无法映射为已授权范围内的调查目标。
        """
        session = await self._environment.connect()
        authorized = self._authorize(command, session.topology.devices)
        case = CaseRecord(
            case_id=command.case_id,
            task=TaskContract(
                question=command.question,
                scope_seeds=list(command.scope_seeds),
                readable_devices=authorized,
                excluded_fault_targets=set(command.excluded_fault_targets),
            ),
        )
        scope = self._initial_scope(case, authorized)
        assembly = self._assemble(case=case, scope=scope, session=session)
        agent = HypothesisVerificationAgent(
            planner=FakeVerificationPlanner(
                plan.model_copy(update={"goal_id": assembly.goal.goal_id}) for plan in self._plans
            ),
            host=assembly.host,
            gateway=assembly.gateway,
            interpreter=ObservationInterpreter(assembly.capabilities),
            max_rounds=self._max_rounds,
        )

        report = await assembly.host.delegate(assembly.assignment.assignment_ref, agent)
        committed: dict[str, VerificationFinding] = {}
        for ref in report.finding_refs:
            finding = assembly.findings.get(ref)
            if finding is not None:
                committed[ref] = finding

        return CaseRunResult(
            case_id=case.case_id,
            status=CaseStatus.ABSTAINED,
            diagnosis_ref=f"verification-report:{report.assignment_ref}",
            rendered_answer=render_verification_report(
                report,
                findings=committed,
                context=self._context(session, sorted(authorized)),
            ),
        )

    # ------------------------------------------------------------------ steps

    @staticmethod
    def _authorize(command: StartDiagnosisCommand, discovered: frozenset[str]) -> set[str]:
        r"""在可信清单（运行时发现的节点）内核定可读设备集合。

        入口传来的设备名不是授权凭证；只有既是请求项、又真实存在于已部署实验
        中的节点才会进入 `TaskContract.readable_devices`。

        Raises:
            PermissionDenied: 存在不在已部署实验中的请求设备。
        """
        requested = {device.upper() for device in command.requested_read_devices}
        outside = requested - discovered
        if outside:
            raise PermissionDenied(
                "requested devices are not deployed in this lab: " + ", ".join(sorted(outside))
            )
        return requested

    def _initial_scope(self, case: CaseRecord, authorized: set[str]) -> InvestigationScope:
        r"""建立初始调查范围。

        Scoping 尚未实现，这里把范围限定为“提案中真实出现、且已授权”的具体目标；
        若提案没有可映射的目标，则退化为种子/授权设备的设备级目标。无论哪条路径，
        范围都不会超出 `TaskContract.readable_devices`。
        """
        targets: dict[_TargetKey, None] = {}
        for plan in self._plans:
            for item in plan.claims:
                target = _investigation_target(item.claim)
                if target is not None and target.device.upper() in authorized:
                    targets[
                        (
                            target.device.upper(),
                            target.vrf,
                            target.afi_safi,
                            target.table,
                            target.prefix,
                        )
                    ] = None
        if not targets:
            seeds = [seed.upper() for seed in case.task.scope_seeds] or sorted(authorized)
            for device in seeds:
                if device in authorized:
                    targets[(device, None, None, None, None)] = None
        if not targets:
            raise PermissionDenied("no investigation target inside the authorized devices")

        return InvestigationScope(
            scope_id=f"scope:{case.case_id}:0",
            case_id=case.case_id,
            revision=0,
            targets=tuple(
                InvestigationTarget(
                    device=device,
                    vrf=vrf,
                    afi_safi=afi_safi,
                    table=table,
                    prefix=prefix,
                )
                for device, vrf, afi_safi, table, prefix in targets
            ),
        )

    def _assemble(
        self, *, case: CaseRecord, scope: InvestigationScope, session: ContainerlabSession
    ) -> _Assembly:
        r"""装配能力、运行时、预算、网关与 Host，并签发一次委派。"""
        now = datetime.now(UTC)
        capability = BgpRouteCapability(
            parser_version=PARSER_VERSION,
            semantic_model_version=SEMANTIC_MODEL_VERSION,
            # 空结果能否解释为“不存在”由该闭域声明与实际覆盖共同决定，
            # 运行时仍由 `can_prove_absence` 逐次复核。
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        )
        capabilities = CapabilityRegistry([capability])
        permissions = ReadPermissionPolicy(set(capabilities.operations))
        ledger = InMemoryEvidenceLedger()
        findings = MemoryFindingStore()
        resolver = EvidenceRequirementResolver(capabilities)
        runtime = VerificationRuntime(
            resolver=resolver,
            ledger=ledger,
            store=findings,
            parser_versions=frozenset({PARSER_VERSION}),
        )
        snapshot = session.snapshot
        evaluation = EvaluationContext(
            config_epoch=snapshot.config_epoch if snapshot is not None else None,
            state_epoch=snapshot.state_epoch if snapshot is not None else None,
            checker_model_version=SEMANTIC_MODEL_VERSION,
        )
        budget = BudgetLedger(dict(self._quotas))
        goal = VerificationGoal(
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
        assignment = issue_verification_assignment(
            goal=goal,
            case=case,
            requested_scope=scope,
            active_scope=scope,
            granted_scope=scope,
            requested_operations=capabilities.operations,
            host_authorized_operations=capabilities.operations,
            installed_operations=capabilities.operations,
            case_budget=budget,
            quotas=self._quotas,
            assignment_ref=f"assignment:{case.case_id}",
            authorization_ref=f"lab:{session.topology.lab_name}",
            budget_lease_ref=f"lease:{uuid4()}",
            now=now,
            deadline=now + timedelta(seconds=self._wall_time_seconds),
            wall_time_seconds=self._wall_time_seconds,
        )
        host = VerificationHost(
            case=case,
            active_scope=scope,
            diagnosis_revision=0,
            assignments={assignment.assignment_ref: assignment},
            budget=budget,
            permissions=permissions,
            runtime=runtime,
            evaluation_for=lambda _claim: evaluation,
            # v1 只装配一个 Goal、一个委派：任一 Claim 得到 TRUE/FALSE 即认为 Goal
            # 已可回答。多 Claim Goal 的判据属于 General Diagnosis 的后续内容。
            goal_criterion=lambda _goal, items: bool(items),
            parser_version=PARSER_VERSION,
            now=lambda: now,
        )
        gateway = session.gateway(
            case=case,
            capabilities=capabilities,
            observations=InMemoryObservationStore(),
            permissions=permissions,
        )
        return _Assembly(
            goal=goal,
            assignment=assignment,
            host=host,
            gateway=gateway,
            capabilities=capabilities,
            findings=findings,
        )

    @staticmethod
    def _context(session: ContainerlabSession, devices: list[str]) -> dict[str, str]:
        r"""收集只用于展示的接入上下文（不参与判定）。"""
        context = {
            "lab": session.topology.lab_name,
            "devices": ",".join(devices),
        }
        if session.snapshot is not None:
            context["config_epoch"] = session.snapshot.config_epoch
            context["state_epoch"] = session.snapshot.state_epoch
        return context
