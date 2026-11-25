"""In-process Host orchestration for a single Case's verification assignments."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import uuid4

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    AdmittedClaim,
    PlanAdmissionResult,
    _authorized_option,
    _check_assignment,
    _investigation_target,
    _option_target,
    admit_verification_plan,
    read_option_key,
    stable_claim_id,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import BudgetResource, TruthValue
from anthill.contracts.errors import BudgetExceeded, PermissionDenied
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationPlanProposal,
    VerificationReport,
)
from anthill.contracts.network import ReadRequest
from anthill.contracts.relations import NetworkRelation
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.ledger import supersede_stale_evidence
from anthill.evidence.observations import ObservationRecord
from anthill.network.derivation import relations_from_observation_evidence
from anthill.verification.checkers.runtime import VerificationRuntime, resolve_policy_profile
from anthill.verification.objects import RoutingPolicyIdentity
from anthill.verification.requirements import EvidenceQueryOption
from anthill.verification.truth import assertion_truth


class _VerificationRunner(Protocol):
    async def run(self, assignment: VerificationAssignment) -> VerificationReport: ...


def goal_is_answered(
    required_claim_ids: Collection[str], findings: Iterable[VerificationFinding]
) -> bool:
    r"""判定 $\mathrm{Answered}(\gamma)$：**每一个**必需 Claim 都已有终局裁决。

    这是纯判定函数：只读 `claim_id` 与 `assertion_truth`，不依赖 Host 状态，
    因此可以被逐条用例直接钉住。

    \[
    \mathrm{Answered}(\gamma)=
    \bigwedge_{c\in \mathrm{Required}(\gamma)}
    \mathrm{Final}(f_c)
    \]

    $\mathrm{Final}$ 只接受 `TRUE` / `FALSE`：

    - `UNKNOWN`（证据不足、Checker 缺注入、白名单拒收）**不算**回答；
    - `INCONSISTENT` **不算**回答：正反依据冲突是“有明确检查结果但结论有冲突”，
      由报告状态 `CONTRADICTORY` 表达，不能被当成决定性回答；
    - 缺失 Finding 的 Claim 视为未回答。

    `Required` 为空时返回 `False`：没有决定性命题就谈不上“问题已被回答”。
    这与“停止”是两件事——预算耗尽、无合法下一步会让 Agent 停下来并报
    `UNRESOLVED` / `BLOCKED`，不能伪造成 `ANSWERED`。

    Args:
        required_claim_ids: 本 Goal 的必需 Claim 身份集合（被标为 `DECISIVE` 的那些）。
        findings: 当前仍然有效的 Finding（口径由调用方过滤：目标、EvaluationContext
            与证据活性都要已核对）。

    Returns:
        全部必需 Claim 都已终局裁决时为 `True`。
    """
    required = frozenset(required_claim_ids)
    if not required:
        return False
    by_claim: dict[str, set[TruthValue]] = {}
    for item in findings:
        by_claim.setdefault(item.claim_id, set()).add(item.assertion_truth)
    return all(by_claim.get(claim_id) in ({TruthValue.TRUE}, {TruthValue.FALSE})
               for claim_id in required)


class VerificationHost:
    def __init__(
        self,
        *,
        case: CaseRecord,
        active_scope: InvestigationScope,
        diagnosis_revision: int,
        assignments: Mapping[str, VerificationAssignment],
        budget: BudgetLedger,
        permissions: ReadPermissionPolicy,
        runtime: VerificationRuntime,
        evaluation_for: Callable[[AtomicClaim], EvaluationContext],
        discovery_reads: Mapping[str, EvidenceQueryOption] | None = None,
        parser_version: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.case = case
        self.active_scope = active_scope
        self.diagnosis_revision = diagnosis_revision
        self._assignments = {key: item.model_copy(deep=True) for key, item in assignments.items()}
        self.revoked: set[str] = set()
        self.budget = budget
        self.permissions = permissions
        self.runtime = runtime
        self.evaluation_for = evaluation_for
        # Goal 完成判据由 Host 自己维护（见 goal_answered / _record_required_claims），
        # 不再接受外部注入的“任意 Finding 即视为已回答”式回调。
        self._required_claims: dict[str, set[str]] = {}
        self._discovery_reads = {
            key: option.model_copy(deep=True) for key, option in (discovery_reads or {}).items()
        }
        if parser_version is not None and parser_version not in runtime.parser_versions:
            raise ValueError("Host parser version must be approved by the runtime")
        self.parser_version = parser_version
        self.now = now
        self._usage: dict[str, dict[BudgetResource, int]] = {}
        self.reports: dict[str, VerificationReport] = {}
        self._finding_claims: dict[str, AtomicClaim] = {}
        self._relations: dict[str, NetworkRelation] = {}

    async def delegate(self, assignment_ref: str, agent: _VerificationRunner) -> VerificationReport:
        assignment = self._assignments.get(assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        self._check(assignment)
        return await agent.run(assignment.model_copy(deep=True))

    def _check(self, assignment: VerificationAssignment) -> None:
        authoritative = self._assignments.get(assignment.assignment_ref)
        issue = _check_assignment(
            assignment.assignment_ref,
            authoritative,
            self.revoked,
            self.case,
            self.active_scope,
            assignment.goal.goal_id,
            self.diagnosis_revision,
            self.now(),
        )
        if issue is not None:
            raise PermissionDenied(issue.code)
        if authoritative != assignment:
            raise PermissionDenied("ASSIGNMENT_MISMATCH")

    def begin(self, assignment: VerificationAssignment) -> None:
        self._check(assignment)
        lease = assignment.budget.lease_ref
        if lease in self._usage or lease not in self.budget.reservations:
            raise PermissionDenied("ASSIGNMENT_LEASE_UNAVAILABLE")
        self._usage[lease] = {}

    def close(self, assignment: VerificationAssignment) -> None:
        lease = assignment.budget.lease_ref
        usage = self._usage[lease]
        self.budget.commit(lease, usage)
        del self._usage[lease]

    def remaining_seconds(self, assignment: VerificationAssignment) -> float:
        self._check(assignment)
        deadline = min(
            assignment.expires_at,
            assignment.budget.deadline_at,
            assignment.issued_at + timedelta(seconds=assignment.budget.wall_time_seconds),
        )
        return max(0.0, (deadline - self.now()).total_seconds())

    def admit(
        self, assignment: VerificationAssignment, proposal: VerificationPlanProposal
    ) -> PlanAdmissionResult:
        self._check(assignment)
        result = admit_verification_plan(
            proposal,
            assignment_ref=assignment.assignment_ref,
            assignments=self._assignments,
            revoked_assignment_refs=self.revoked,
            case=self.case,
            diagnosis_revision=self.diagnosis_revision,
            active_scope=self.active_scope,
            now=self.now(),
            case_budget=self.budget,
            permissions=self.permissions,
            checker_ids=self.runtime.checker_ids,
            resolver=self.runtime.resolver,
            evaluation_for=self.evaluation_for,
            parser_version=self.parser_version,
            profiles=self.runtime.profiles,
            approved_parsers=self.runtime.parser_versions,
            evidence_for=lambda subject, args, evaluation: (
                record for record in self.runtime.prepare_evidence(
                    subject, args, evaluation, case_id=self.case.case_id,
                )[0] if record.parser_version in self.runtime.parser_versions
            ),
            lease_usage=self._usage[assignment.budget.lease_ref],
        )
        self._record_required_claims(assignment, result)
        return result

    def _record_required_claims(
        self, assignment: VerificationAssignment, result: PlanAdmissionResult
    ) -> None:
        r"""登记本 Goal 的**必需 Claim**：被方案标为 `DECISIVE` 的那些。

        Goal 本身不携带 Claim 列表（Claim 由 Agent 每轮提出），所以“这个 Goal 需要
        回答哪些命题”只能在 Admission 接受方案时累积下来。只把 `DECISIVE` 计入必需：
        `DEPENDENCY` / `AUXILIARY` 是支撑材料，它们出结果不等于问题被回答。

        这是**只增不减**的集合：后续轮次提出新的决定性 Claim 时，Goal 的完成条件随之
        变严，而不是被新方案“重置”成一条件就够。
        """
        required = self._required_claims.setdefault(assignment.goal.goal_id, set())
        for item in result.accepted:
            if item.proposal.role == "DECISIVE":
                required.add(item.claim_id)


    def _remaining(self, assignment: VerificationAssignment, resource: BudgetResource) -> int:
        lease = assignment.budget.lease_ref
        reserved = self.budget.reservations.get(lease, {}).get(resource, 0)
        quota = next((q.limit for q in assignment.budget.quotas if q.resource == resource), 0)
        return min(reserved, quota) - self._usage[lease].get(resource, 0)

    def _charge(self, assignment: VerificationAssignment, resource: BudgetResource) -> None:
        self._check(assignment)
        if self._remaining(assignment, resource) <= 0:
            raise BudgetExceeded(resource.value)
        usage = self._usage[assignment.budget.lease_ref]
        usage[resource] = usage.get(resource, 0) + 1

    def verify(
        self, assignment: VerificationAssignment, admitted: AdmittedClaim
    ) -> VerificationFinding:
        claim = admitted.proposal.claim
        target = _investigation_target(claim)
        if not self._target_allowed(assignment, target):
            raise PermissionDenied("OUT_OF_GRANTED_SCOPE")
        self._charge(assignment, BudgetResource.VERIFY_STEP)
        finding = self.runtime.verify(
            claim,
            admitted.evaluation,
            case_id=self.case.case_id,
            claim_id=admitted.claim_id,
            requirements=admitted.evidence_plan,
            parser_version=self.parser_version,
        )
        self._finding_claims[finding.finding_id] = claim.model_copy(deep=True)
        return finding

    def record_observation(
        self, observation: ObservationRecord, records: Sequence[EvidenceRecord]
    ) -> bool:
        ledger = self.runtime.ledger
        new_records = [record for record in records if ledger.get(record.evidence_id) is None]
        for record in records:
            ledger.append_once(record)
        invalidations = supersede_stale_evidence(
            ledger, case_id=self.case.case_id, new_records=new_records,
            source=f"observation:{observation.observation_id}",
            recorded_at=observation.collected_at,
            observation=observation,
        )
        derivation = relations_from_observation_evidence(observation, records)
        self._relations.update(
            (relation.relation_id, relation) for relation in derivation.relations
        )
        return bool(new_records or invalidations)

    @property
    def relations(self) -> tuple[NetworkRelation, ...]:
        """Relation records staged for the Case's normal NetworkContext commit."""
        return tuple(self._relations.values())

    def claim_for_finding(self, finding_id: str) -> AtomicClaim | None:
        """读取已完成验证对应的规范化命题，供上下文投影使用。"""
        claim = self._finding_claims.get(finding_id)
        return None if claim is None else claim.model_copy(deep=True)

    def annotate_finding(self, finding: VerificationFinding) -> VerificationFinding:
        r"""P2-3：把取证失败的结构化原因持久化进已提交的 UNKNOWN Finding。

        `Finding` 一旦入库便是不可变、内容寻址的身份；本方法是对已验证真值结果的
        一个**诊断注解**通道：保持 `finding_id` 不变、真值仍为 `UNKNOWN`，
        只在 `unresolved_reason` 上追加 ``ACQUISITION_FAILED[<status>]: <error_code>``。
        归口的动机是让下游（诊断上下文投影 → L4）通过 store 读取时也能看到
        “为什么没拿到证据”，而不是把“无证据”误当成“命题为假”。

        安全边界由调用方（验证智能体）保证：只对被准入 Claim 的 UNKNOWN Finding
        注解、每条 Claim 只注解一次；本方法自身不新建、不删除任何 Finding。
        """
        return self.runtime.annotate_finding(finding)

    def _target_allowed(
        self, assignment: VerificationAssignment, target: InvestigationTarget | None
    ) -> bool:
        return (
            target is not None
            and assignment.granted_scope.contains_exact_target(target)
            and self.active_scope.admits(target)
            and target.device in self.case.task.readable_devices
            and target.device not in self.case.task.denied_read_devices
        )

    def next_authorized_read(
        self,
        assignment: VerificationAssignment,
        admitted: tuple[AdmittedClaim, ...],
        discovery_intent: str | None,
        attempted: set[str],
    ) -> tuple[ReadRequest | None, str | None]:
        self._check(assignment)
        active = {
            record.evidence_id for record in self.runtime.ledger.active_for_case(self.case.case_id)
            if record.parser_version in self.runtime.parser_versions
        }
        options = [
            (option, _investigation_target(item.proposal.claim), True)
            for item in admitted
            for option in item.evidence_plan.ready_for_acquisition(active).query_options
        ]
        discovery = self._discovery_reads.get(discovery_intent) if discovery_intent else None
        if discovery is not None:
            options.append((discovery, _option_target(discovery), False))

        repeated = False
        needs_verification_budget = False
        for option, target, requires_verification in options:
            if target is None or not self._target_allowed(assignment, target):
                continue
            if not _authorized_option(
                option, target, self.case, assignment, self.permissions, self.runtime.resolver
            ):
                continue
            capability = self.runtime.resolver.capabilities.get(option.operation)
            if (
                requires_verification
                and capability.parser_version not in self.runtime.parser_versions
            ):
                continue
            key = read_option_key(option)
            if key in attempted:
                repeated = True
                continue
            if (
                requires_verification
                and self._remaining(assignment, BudgetResource.VERIFY_STEP) <= 0
            ):
                needs_verification_budget = True
                continue
            request = ReadRequest(
                request_id=f"{assignment.assignment_ref}:{uuid4()}",
                case_id=self.case.case_id,
                device=option.device,
                operation=option.operation,
                scope=option.scope,
                args=option.args,
                # P4 任务维度：授权的只读请求一律标注它服务的验证任务（assignment_ref /
                # Goal 身份），网关以此为结构性溯源元数据转发进观测记录。
                task_ref=assignment.goal.goal_id,
            )
            self._charge(assignment, BudgetResource.NETWORK_READ)
            attempted.add(key)
            return request, None
        if needs_verification_budget:
            raise BudgetExceeded(BudgetResource.VERIFY_STEP.value)
        if repeated:
            return None, "REPEATED_READ"
        return None, "DISCOVERY_UNAVAILABLE" if discovery_intent else "NO_ELIGIBLE_NEXT_READ"

    def required_claim_ids(self, assignment: VerificationAssignment) -> frozenset[str]:
        r"""本 Goal 目前已知的必需 Claim 身份集合（`DECISIVE` 的那些）。"""
        return frozenset(self._required_claims.get(assignment.goal.goal_id, ()))

    def goal_answered(
        self, assignment: VerificationAssignment, findings: tuple[VerificationFinding, ...]
    ) -> bool:
        r"""Goal 是否已回答：判据见 `goal_is_answered()`。

        旧实现是 `bool(items)`：只要有任何一条 Finding 取得 TRUE/FALSE 就宣布 Goal
        已回答。多 Claim Goal 因此会在第一条命题出结果时提前结束，剩下的关键命题
        再也不会被检查——报告看起来是 `ANSWERED`，实际只回答了一部分。
        """
        self._check(assignment)
        candidates = tuple(
            (claim, finding) for finding in findings
            if (claim := self._finding_claims.get(finding.finding_id)) is not None
        )
        return goal_is_answered(
            self.required_claim_ids(assignment), self.current_findings(assignment, candidates),
        )

    def current_findings(
        self,
        assignment: VerificationAssignment,
        candidates: tuple[tuple[AtomicClaim, VerificationFinding], ...],
    ) -> tuple[VerificationFinding, ...]:
        """Exclude superseded evidence, scope and evaluation context from goal decisions."""
        return tuple(
            finding for claim, finding in candidates
            if self._target_allowed(assignment, _investigation_target(claim))
            and self._is_current_evaluation(claim, finding)
        )

    def _is_current_evaluation(self, claim: AtomicClaim, finding: VerificationFinding) -> bool:
        evaluation = finding.evaluation
        subject, spec, args = self.runtime.resolver.validate_claim(claim)
        if (
            not self.runtime.is_committed(finding)
            or stable_claim_id(self.case.case_id, claim) != finding.claim_id
            or finding.checker_id != spec.checker_id
            or finding.checker_implementation_version != spec.checker_version
            or spec.checker_id not in self.runtime.checker_ids
            or assertion_truth(finding.predicate_truth, claim.polarity)
            is not finding.assertion_truth
        ):
            return False
        records, invalid = self.runtime.prepare_evidence(
            subject, args, evaluation, case_id=self.case.case_id,
        )
        eligible = {record.evidence_id for record in records}
        if not set(finding.evidence_refs) <= eligible:
            return False
        if finding.assertion_truth is not TruthValue.UNKNOWN and (
            eligible | invalid.keys() != set(finding.evidence_refs + finding.excluded_evidence_refs)
            or invalid != {
                ref: code for ref, code in finding.evidence_reasons.items()
                if code.startswith("LEDGER.")
            }
        ):
            return False
        base = self.evaluation_for(claim)
        if spec.semantic_model is None:
            return evaluation == base
        if not isinstance(subject, RoutingPolicyIdentity):
            return False
        if base != evaluation.model_copy(update={
            "semantics_profile_id": None, "semantics_profile_digest": None
        }):
            return False
        if evaluation.semantics_profile_id is None or evaluation.semantics_profile_digest is None:
            return finding.assertion_truth is TruthValue.UNKNOWN and evaluation == base
        resolution = resolve_policy_profile(
            self.runtime.profiles, spec, subject, evaluation,
            records,
            case_id=self.case.case_id,
            parsers=self.runtime.parser_versions if self.parser_version is None
            else self.runtime.parser_versions & {self.parser_version},
        )
        return resolution.profile is not None or (
            finding.assertion_truth is TruthValue.UNKNOWN
            and finding.reason_code == resolution.reason_code
        )

    def receive_report(self, report: VerificationReport) -> None:
        self.reports[report.assignment_ref] = report.model_copy(deep=True)
