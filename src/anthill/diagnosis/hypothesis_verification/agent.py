"""Bounded Goal execution using Host authority and deterministic verification."""

from asyncio import timeout
from collections.abc import Awaitable, Callable
from json import dumps

from anthill.case.orchestration.verification_admission import PlanAdmissionResult
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import ReadFeedback
from anthill.contracts.enums import ObservationStatus, TruthValue
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    ObservationProcessingError,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    GoalResolutionStatus,
    VerificationAssignment,
    VerificationPlanProposal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.hypothesis_verification.planner import (
    PlannerExhausted,
    VerificationPlanner,
    VerificationProgress,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.network.gateway import ReadGateway


class HypothesisVerificationAgent:
    def __init__(
        self,
        *,
        planner: VerificationPlanner,
        host: VerificationHost,
        gateway: ReadGateway,
        interpreter: ObservationInterpreter,
        max_rounds: int = 24,
        retry_rejected_claims: bool = False,
        inspect_evidence: Callable[[EvidenceAction], bool] | None = None,
        investigate: (
            Callable[[VerificationPlanProposal], Awaitable[ReadFeedback | None]] | None
        ) = None,
        publish_observation: Callable[[], None] | None = None,
    ) -> None:
        if max_rounds < 1:
            raise ValueError("max_rounds must be positive")
        self._planner = planner
        self._host = host
        self._gateway = gateway
        self._interpreter = interpreter
        self._max_rounds = max_rounds
        self._inspect_evidence = inspect_evidence
        self._investigate = investigate
        self._publish_observation = publish_observation
        self._retry_rejected_claims = retry_rejected_claims

    async def run(self, assignment: VerificationAssignment) -> VerificationReport:
        self._host.begin(assignment)
        try:
            report = await self._run(assignment)
        finally:
            self._host.close(assignment)
        return self._host.receive_report(report)

    async def _run(self, assignment: VerificationAssignment) -> VerificationReport:
        goal = assignment.goal
        ledger = self._host.runtime.ledger
        findings: dict[str, VerificationFinding] = {}
        latest: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
        evaluations: dict[tuple[str, EvaluationContext, tuple[str, ...]], VerificationFinding] = {}
        observations: list[str] = []
        statuses: list[str] = []
        coverages: list[Coverage | None] = []
        collected_ids: set[str] = set()
        gaps: set[str] = set()
        admission_codes: set[str] = set()
        acquisition_gaps: set[str] = set()
        # P2-3+ 失败事件幂等键：(finding_id, status, error_code)。
        # 同一失效事件对同一条 Finding 只注解一次（幂等重放），但**不同**的失败事件
        # （如先 TIMEOUT 再 PERMISSION_DENIED）会各自落一条，不会因“该 Claim 已注解过”
        # 而被整段丢弃（Phase 3 §6.3）。
        annotated_events: set[tuple[str, str, str]] = set()
        reference_issues: list[VerificationReferenceIssue] = []
        latest_reference_issues: tuple[VerificationReferenceIssue, ...] = ()
        rejected_assessment_issues: list[VerificationReferenceIssue] = []
        rejected_batches: set[frozenset[str]] = set()
        stalled_plans: set[str] = set()
        seen_assessment_ids: set[str] = set()
        rounds = 0
        new_evidence = False
        stop = "ROUND_LIMIT"

        def evaluate(admission: PlanAdmissionResult, *, internal: bool = False) -> None:
            nonlocal latest_reference_issues
            if not internal:
                claim_issues = tuple(
                    item.reference_issue
                    for item in admission.rejected
                    if item.reference_issue is not None
                )
                assess_issues = tuple(
                    item.reference_issue
                    if item.reference_issue is not None
                    else VerificationReferenceIssue(
                        field=(
                            f"assessments[{item.index}]"
                            if item.index is not None
                            else "assessments"
                        ),
                        code=item.code,
                        invalid_refs=(),
                        reference_source=item.reason,
                    )
                    for item in admission.rejected_assessments
                )
                latest_reference_issues = claim_issues + assess_issues
                reference_issues.extend(latest_reference_issues)
                rejected_assessment_issues.extend(assess_issues)
            admission_codes.update(item.code for item in admission.blocked)
            gaps.update(
                f"{item.code}: {item.reason}"
                for item in admission.rejected + admission.blocked + admission.rejected_assessments
            )
            version = tuple(
                sorted(item.evidence_id for item in ledger.active_for_case(goal.case_id))
            )
            for item in admission.accepted:
                if not self._host.ready_to_verify(assignment, item):
                    continue
                key = (item.claim_id, item.evaluation, version)
                finding = evaluations.get(key)
                if finding is None or not self._host.current_findings(
                    assignment, ((item.proposal.claim, finding),)
                ):
                    finding = self._host.verify(assignment, item)
                    evaluations[key] = finding
                findings[finding.finding_id] = finding
                latest[finding.claim_id] = (item.proposal.claim, finding)

        def annotate_acquisition_failure(
            status: ObservationStatus | None,
            error_code: str,
            claim_ids: frozenset[str],
        ) -> None:
            r"""P2-3/Phase 3：把取证失败的结构化原因追加进**真正依赖这条查询**的 UNKNOWN Finding。

            当一条被准入的只读查询**没有拿到证据**（超时、被拒、解析失败等），
            相关 Claim 的 Finding 仍会以 `UNKNOWN` 出现，但其 `unresolved_reason`
            只来自需求层（“缺乏覆盖该命题的证据”），诊断侧看不到**为什么**没拿到。
            这里把来源观测的 `error_code` 与执行状态追加进去，格式为
            ``ACQUISITION_FAILED[<status>]: <error_code>``。

            安全边界（Phase 3 §6.2 / §6.3 / §6.6）：

            - **精确归属**：只注解 `claim_ids`（本次失败的查询所服务的被准入 Claim，
              由 Host 在请求获准时记录）。同一
              轮里依赖**其它查询**的 UNKNOWN Claim 不会被串上无关失败原因；Discovery
              读取（不服务任何 Claim 义务）传空集，不注解任何 Claim。
            - 只接受**被准入**的 Claim，且只在 `UNKNOWN` Finding 上追加，
              **绝不把 UNKNOWN 改写成 FALSE**（无证据 ≠ 命题为假）；
            - 只追加原因文本，不伪造任何负向证据、不碰 `evidence_refs`；
            - **按失败事件幂等**（`(finding_id, tag, error_code)`）：同一失效事件对
              同一条 Finding 只注解一次（重放不重复）；**不同**失败事件（先 TIMEOUT
              后 PERMISSION_DENIED）各自落条，不因“该 Claim 已注解过”被整段丢弃。
              后续成功取证会替换出新的确定性 Finding，历史注解随旧 Finding 保留。
            """
            tag = status.value if status is not None else "ERROR"
            reason = f"ACQUISITION_FAILED[{tag}]: {error_code}"
            for claim_id, (claim, finding) in tuple(latest.items()):
                if claim_id not in claim_ids:
                    continue
                if finding.assertion_truth is not TruthValue.UNKNOWN:
                    continue
                event_key = (finding.finding_id, tag, error_code)
                if event_key in annotated_events:
                    continue
                base = finding.unresolved_reason
                updated = finding.model_copy(
                    update={
                        "unresolved_reason": f"{base}; {reason}" if base else reason
                    }
                )
                # 同步三处，保证注解在报告、缓存与持久化三个消费面都可被看到：
                # 1. `latest` —— current_findings()/report 的对象级 Finding；
                # 2. `findings` —— 去重表；
                # 3. `evaluations` —— 后续同 Claim 复用缓存时不会退回未注解版本；
                # 4. store —— 下游 ContextPack/L4 从 store 读取时也能看到原因。
                latest[claim_id] = (claim, updated)
                findings[updated.finding_id] = updated
                annotated_events.add(event_key)
                for key, cached in tuple(evaluations.items()):
                    if cached.claim_id == claim_id and cached.finding_id == updated.finding_id:
                        evaluations[key] = updated
                try:
                    self._host.annotate_finding(updated)
                except ContractViolation:
                    # 注解归口只允许更新已提交的 Finding；若被并发/重试移除（不应发生），
                    # 保持内存态一致即可，不让取证原因注解放大为一次失败。
                    pass

        def current_findings() -> tuple[VerificationFinding, ...]:
            return self._host.current_findings(assignment, tuple(latest.values()))

        def progress() -> VerificationProgress:
            current = current_findings()
            assessments = self._host.current_assessments(assignment)
            projected = assessments[-48:]
            return VerificationProgress(
                rounds,
                tuple(item.model_copy(deep=True) for item in current),
                tuple(sorted(gaps | acquisition_gaps | _finding_gaps(current))),
                tuple(
                    record
                    for record in ledger.active_for_case(goal.case_id)
                    if record.evidence_id in collected_ids
                ),
                tuple(statuses),
                latest_reference_issues,
                self._host.obligations(assignment),
                self._host.remaining_budget(assignment),
                self._host.planning_requirements(assignment),
                projected,
                tuple(rejected_assessment_issues[-16:]),
                self._host.conflicting_premises(assignment),
                len(assessments) - len(projected),
                self._host.aggregate(assignment),
            )

        stalled_access = 0
        try:
            for rounds in range(1, self._max_rounds + 1):
                try:
                    async with timeout(self._host.remaining_seconds(assignment)):
                        proposal = await self._planner.propose_next(
                            goal.model_copy(deep=True), progress()
                        )
                except PlannerExhausted:
                    rounds -= 1
                    stop = "NO_PROGRESS" if statuses and not new_evidence else "PLANNER_EXHAUSTED"
                    break
                except ModelCallFailed as exc:
                    # 结构化输出失败已在 `ModelVerificationPlanner.propose_next` 内做过
                    # **有界纠正重试**（默认首次 + 2 次纠正，可配置；不重置预算、不扩权、
                    # 去重）。走到这里意味着纠正次数用尽或失败不可纠正：如实记入 gaps
                    # 并以 PLANNER_MODEL_FAILED 停止，不再把单次瞬态失败当作整轮终止。
                    gaps.add(str(exc))
                    stop = "PLANNER_MODEL_FAILED"
                    break
                except ValueError as exc:
                    gaps.add(str(exc))
                    stop = "INVALID_PLAN"
                    break

                if any(action is not None for action in (
                    proposal.read_network, proposal.read_cli, proposal.load_skill,
                )):
                    try:
                        self._host.admit_investigation(assignment, proposal)
                        if self._investigate is None:
                            raise ContractViolation("INVESTIGATION_UNAVAILABLE")
                        feedback = await self._investigate(proposal)
                    except (
                        BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability,
                    ) as exc:
                        gaps.add(str(exc))
                        continue
                    if feedback is not None:
                        observations.append(feedback.observation_id)
                        statuses.append(feedback.evidence_status.value)
                        coverages.append(feedback.coverage)
                        collected_ids.update(feedback.evidence_refs)
                        if feedback.error_code:
                            acquisition_gaps.add(feedback.error_code)
                    continue

                if proposal.inspect_evidence is not None:
                    self._host.admit_investigation(assignment, proposal)
                    if proposal.goal_id != goal.goal_id or self._inspect_evidence is None:
                        stop = "EVIDENCE_ACCESS_UNAVAILABLE"
                        break
                    new_material = self._inspect_evidence(proposal.inspect_evidence)
                    stalled_access = 0 if new_material else stalled_access + 1
                    if stalled_access >= 3:
                        stop = "EVIDENCE_ACCESS_NO_PROGRESS"
                        break
                    continue

                admission = self._host.admit(assignment, proposal)
                if admission.plan_error is not None:
                    gaps.add(admission.plan_error.reason)
                    stop = admission.plan_error.code
                    break
                gaps.clear()
                evaluate(admission)
                if self._host.goal_answered(assignment, current_findings()):
                    stop = "GOAL_ANSWERED"
                    break
                if admission.stopping_rationale is not None:
                    gaps.add(admission.stopping_rationale)
                    stop = "PLANNER_STOP_SUGGESTED"
                    break

                # The planner may omit previously admitted responsibilities from a revision.
                # Recompute their executable plans through the same authority boundary.
                discovery_intent = admission.discovery_intent
                if self._host.obligations(assignment):
                    refreshed = self._host.refresh(assignment)
                    if refreshed.plan_error is not None:
                        stop = refreshed.plan_error.code
                        gaps.add(refreshed.plan_error.reason)
                        break
                    evaluate(refreshed, internal=True)
                    admission = refreshed if refreshed.accepted else admission
                    if self._host.goal_answered(assignment, current_findings()):
                        stop = "GOAL_ANSWERED"
                        break

                request, reason = self._host.next_authorized_read(
                    assignment, admission.accepted, discovery_intent
                )
                if request is None:
                    new_assessments = {
                        rec.assessment_id for rec in admission.accepted_assessments
                    } - seen_assessment_ids
                    seen_assessment_ids.update(new_assessments)
                    if (
                        new_assessments
                        and not admission.rejected
                        and not admission.rejected_assessments
                    ):
                        stalled_plans.clear()
                        rejected_batches.clear()
                        continue
                    if (
                        admission.accepted_assessments
                        and not admission.accepted
                        and not admission.rejected
                        and not admission.rejected_assessments
                        and not self._host.obligations(assignment)
                    ):
                        stop = "ASSESSMENTS_RECORDED"
                        break
                    if (
                        self._retry_rejected_claims
                        and admission.rejected_assessments
                        and not admission.accepted
                        and not admission.accepted_assessments
                        and not admission.rejected
                    ):
                        stop = "ASSESSMENTS_REJECTED"
                        assess_batch = frozenset(
                            dumps(
                                (
                                    issue.code,
                                    issue.reason,
                                    proposal.assessments[issue.index].model_dump(mode="json"),
                                ),
                                sort_keys=True,
                            )
                            for issue in admission.rejected_assessments
                            if issue.index is not None
                        )
                        if assess_batch in rejected_batches:
                            gaps.add("Planner repeated the same rejected assessments.")
                            break
                        rejected_batches.add(assess_batch)
                        continue
                    if (
                        self._retry_rejected_claims
                        and admission.rejected
                        and not admission.accepted
                    ):
                        stop = "CLAIMS_REJECTED"
                        # Rewording relevance does not change the claim or its dependencies.
                        batch = frozenset(
                            dumps(
                                (
                                    issue.code,
                                    issue.reason,
                                    item.claim.model_dump(mode="json"),
                                    sorted(item.addresses_refs),
                                    sorted(item.requires_true),
                                ),
                                sort_keys=True,
                            )
                            for issue in admission.rejected
                            if issue.index is not None
                            for item in (proposal.claims[issue.index],)
                        )
                        if batch in rejected_batches:
                            gaps.add("Planner repeated the same rejected claims.")
                            break
                        rejected_batches.add(batch)
                        continue
                    stop = reason or "NO_ELIGIBLE_NEXT_READ"
                    obligations = self._host.obligations(assignment)
                    if self._retry_rejected_claims and obligations:
                        gaps.add(stop)
                        signature = dumps(
                            [
                                stop,
                                proposal.model_dump(
                                    mode="json", exclude={"claims": {"__all__": {"relevance"}}},
                                ),
                                [(item.obligation_id, item.status, item.reason_code)
                                 for item in obligations],
                            ],
                            sort_keys=True,
                        )
                        if signature in stalled_plans:
                            gaps.add("Planner repeated a plan with no executable next read.")
                            break
                        stalled_plans.add(signature)
                        continue
                    if admission.discovery_intent is not None:
                        gaps.add(stop)
                    break

                async with timeout(self._host.remaining_seconds(assignment)):
                    observation = await self._gateway.read(request)
                observations.append(observation.observation_id)
                served = self._host.read_claims(assignment, request)
                try:
                    interpreted = self._interpreter.interpret_result(request, observation)
                except ObservationProcessingError as exc:
                    acquisition_gaps.add(str(exc))
                    self._host.finish_read(
                        assignment, request, observation, interpretation_failed=True,
                    )
                    annotate_acquisition_failure(
                        None,
                        f"INTERPRETATION_ERROR: {exc}",
                        served,
                    )
                    statuses.append("ERROR")
                    coverages.append(None)
                    new_evidence = False
                    continue
                self._host.finish_read(assignment, request, observation)
                if issue := observation.raw_archive_error or observation.normalization_error:
                    acquisition_gaps.add(issue)
                    annotate_acquisition_failure(None, issue, served)
                elif (observation.status is not ObservationStatus.SUCCEEDED
                      and not observation.has_partial_normalization):
                    failure = observation.error_code or observation.status.value
                    acquisition_gaps.add(f"READ_FAILED: {failure}")
                    annotate_acquisition_failure(observation.status, failure, served)
                statuses.append(interpreted.status.value)
                coverages.append(interpreted.coverage)
                if observation.raw_archive_status == "FAILED":
                    stop = "RAW_OUTPUT_ARCHIVE_FAILED"
                    break
                new_evidence = self._host.record_observation(observation, interpreted.records)
                if self._publish_observation is not None:
                    self._publish_observation()
                if new_evidence:
                    rejected_batches.clear()
                    stalled_plans.clear()
                collected_ids.update(record.evidence_id for record in interpreted.records)

                if new_evidence and admission.accepted:
                    # Readmission refreshes authority and requirements against the new evidence.
                    refreshed = self._host.refresh(assignment)
                    if refreshed.plan_error is not None:
                        gaps.add(refreshed.plan_error.reason)
                        stop = refreshed.plan_error.code
                        break
                    evaluate(refreshed, internal=True)
                    if self._host.goal_answered(assignment, current_findings()):
                        stop = "GOAL_ANSWERED"
                        break
        except PermissionDenied as exc:
            stop = str(exc)
            gaps.add(stop)
        except BudgetExceeded as exc:
            gaps.add(str(exc))
            stop = "BUDGET_EXCEEDED"
        except TimeoutError:
            stop = "DEADLINE_REACHED"

        if stop != "GOAL_ANSWERED":
            self._host.stop_unfinished(assignment, stop)
        current = current_findings()
        if len(current) != len(latest):
            gaps.add("FINDING_CONTEXT_CHANGED")
        contradictions = tuple(
            item.finding_id for item in current if item.assertion_truth is TruthValue.INCONSISTENT
        )
        admitted_assessments = self._host.assessments(assignment)
        open_assessment_status = (
            "ADMITTED"
            if admitted_assessments
            else "REJECTED"
            if rejected_assessment_issues
            else "NONE"
        )
        if stop == "GOAL_ANSWERED":
            status = GoalResolutionStatus.ANSWERED
        elif contradictions:
            status = GoalResolutionStatus.CONTRADICTORY
        elif any(item.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE} for item in current):
            status = GoalResolutionStatus.PARTIALLY_ANSWERED
        elif gaps and not findings and not admitted_assessments:
            status = GoalResolutionStatus.BLOCKED
        else:
            status = GoalResolutionStatus.UNRESOLVED
        finding_codes = {item.reason_code for item in current if item.reason_code is not None}
        return VerificationReport(
            goal_id=goal.goal_id,
            case_id=goal.case_id,
            assignment_ref=assignment.assignment_ref,
            status=status,
            answer=stop,
            decision_impact=goal.expected_decision_impact,
            reason_codes=(stop, *sorted((admission_codes | finding_codes) - {stop})),
            stop_reason=stop,
            rounds=rounds,
            finding_refs=tuple(findings),
            current_finding_refs=tuple(item.finding_id for item in current),
            obligations=self._host.obligations(assignment),
            evidence_refs=tuple(
                sorted({ref for item in findings.values() for ref in item.evidence_refs})
            ),
            unresolved_unknown_refs=(() if stop == "GOAL_ANSWERED" else goal.critical_unknown_refs),
            unresolved_conditions=tuple(sorted(
                gaps | (acquisition_gaps if stop != "GOAL_ANSWERED" else set())
                | _finding_gaps(current)
            )),
            contradiction_refs=contradictions,
            observation_refs=tuple(dict.fromkeys(observations)),
            span_refs=self._host.report_spans(assignment),
            read_statuses=tuple(statuses),
            read_coverages=tuple(coverages),
            reference_issues=tuple(reference_issues),
            evidence_reason_codes=tuple(sorted({
                code for item in current for code in item.evidence_reasons.values()
            })),
            accepted_assessments=admitted_assessments,
            current_assessment_refs=tuple(
                row.assessment_id for row in self._host.current_assessments(assignment)
            ),
            conflicting_premise_refs=self._host.conflicting_premises(assignment),
            rejected_assessments=tuple(rejected_assessment_issues),
            open_assessment_status=open_assessment_status,
        )


def _finding_gaps(findings: tuple[VerificationFinding, ...]) -> set[str]:
    return {
        gap
        for item in findings
        for gap in (*item.missing_requirements, *item.missing_facts, item.unresolved_reason)
        if gap is not None
    }
