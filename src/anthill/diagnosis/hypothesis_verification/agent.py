"""Bounded Goal execution using Host authority and deterministic verification."""

from asyncio import timeout
from collections.abc import Awaitable, Callable
from json import dumps
from re import fullmatch
from time import perf_counter

from pydantic import JsonValue

from anthill.case.orchestration.assessment_stop import finish_assessment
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
    AssessmentStop,
    DiscoverBindingAction,
    EvaluateAction,
    GoalAnalysis,
    GoalAssessment,
    GoalResolutionStatus,
    InspectEvidenceAction,
    LoadSkillAction,
    ObligationStatus,
    ReadCliAction,
    ReadNetworkAction,
    ReportVerification,
    RequestDiscoveryAction,
    RequestVerificationRead,
    RetryObligationAction,
    StopAction,
    SubmitVerificationUpdate,
    VerificationAssignment,
    VerificationObligation,
    VerificationReferenceIssue,
    VerificationReport,
    VerificationTurnProposal,
)
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.network import ReadRequest
from anthill.contracts.scoping import ScopingResult
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.hypothesis_verification.investigation import InvestigationProgressTracker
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
        inspect_evidence: Callable[[EvidenceAction], bool | str] | None = None,
        confirmed_material_deliveries: Callable[[], int] = lambda: 0,
        investigate: (
            Callable[
                [ReadNetworkAction | ReadCliAction | LoadSkillAction], Awaitable[ReadFeedback | str]
            ]
            | None
        ) = None,
        publish_observation: Callable[[], None] | None = None,
        formal_requested: bool = True,
        no_progress_limit: int = 3,
        investigation_chain_limit: int = 8,
        material_identity: Callable[[str, str], str] = lambda ref, origin: origin,
        commit_verification_progress: Callable[[], None] = lambda: None,
        submit_update: Callable[[SubmitVerificationUpdate], tuple[bool, dict[str, str]]] | None = None,
        submit_claims: Callable[[SubmitClaims], tuple[bool, dict[str, str]]] | None = None,
        request_read: Callable[[RequestVerificationRead], tuple[bool, str]] | None = None,
        record_action: Callable[[str, dict[str, JsonValue]], None] | None = None,
        check_action_context: Callable[[], None] = lambda: None,
        close_evidence: Callable[[], None] = lambda: None,
        request_discovery: Callable[[RequestDiscoveryAction], Awaitable[ScopingResult]] | None = None,
        started: Callable[[], None] = lambda: None,
    ) -> None:
        if max_rounds < 1:
            raise ValueError("max_rounds must be positive")
        if min(no_progress_limit, investigation_chain_limit) < 1:
            raise ValueError("investigation limits must be positive")
        self._formal_requested = formal_requested
        self._no_progress_limit = no_progress_limit
        self._chain_limit = investigation_chain_limit
        self._material_identity = material_identity
        self._commit_verification_progress = commit_verification_progress
        self._submit_update = submit_update
        self._submit_claims = submit_claims
        self._request_read = request_read
        self._record_action = record_action
        self._check_action_context = check_action_context
        self._close_evidence = close_evidence
        self._request_discovery = request_discovery
        self._started = started
        self._planner = planner
        self._host = host
        self._gateway = gateway
        self._interpreter = interpreter
        self._max_rounds = max_rounds
        self._inspect_evidence = inspect_evidence
        self._confirmed_material_deliveries = confirmed_material_deliveries
        self._investigate = investigate
        self._publish_observation = publish_observation
        self._retry_rejected_claims = retry_rejected_claims

    async def run(self, assignment: VerificationAssignment) -> VerificationReport:
        self._host.begin(assignment)
        failure: BaseException | None = None
        try:
            self._started()
            report = await self._run(assignment)
        except BaseException as exc:
            failure = exc
            raise
        finally:
            cleanup_failure: BaseException | None = None
            for close in (self._close_evidence, lambda: self._host.close(assignment)):
                try:
                    close()
                except BaseException as exc:
                    primary = failure or cleanup_failure
                    if primary is None:
                        cleanup_failure = exc
                    else:
                        primary.add_note(f"Verification cleanup failed: {type(exc).__name__}: {exc}")
            if failure is None and cleanup_failure is not None:
                raise cleanup_failure
        return self._host.receive_report(report)

    async def _investigation_action(
        self, assignment: VerificationAssignment,
        action: ReadNetworkAction | ReadCliAction | LoadSkillAction | InspectEvidenceAction,
        *, open_stopped: bool,
    ) -> tuple[ReadFeedback | str | None, str | None, bool, bool]:
        try:
            if isinstance(action, (ReadNetworkAction, ReadCliAction)):
                self._host.authorize_turn(assignment)
                if open_stopped:
                    raise ContractViolation("OPEN_ACQUISITION_STOPPED_USE_FORMAL_REQUIREMENTS")
            if isinstance(action, InspectEvidenceAction):
                if self._inspect_evidence is None:
                    raise ContractViolation("EVIDENCE_ACCESS_UNAVAILABLE")
                result = self._inspect_evidence(action.request)
                if result == "REUSED":
                    return None, None, True, False
                if isinstance(result, str):
                    resource = result.endswith("_EXHAUSTED")
                    return None, result, False, resource
                return None, None, not result, False
            if self._investigate is None:
                raise ContractViolation("INVESTIGATION_UNAVAILABLE")
            async with timeout(self._host.remaining_seconds(assignment)):
                return await self._investigate(action), None, False, False
        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
            return None, str(exc), False, isinstance(exc, BudgetExceeded)

    def _evaluation_without_read(
        self, admission: PlanAdmissionResult, action: EvaluateAction,
        reason: str | None, obligations: tuple[VerificationObligation, ...], gaps: set[str],
        rejected_batches: set[frozenset[str]], stalled_plans: set[str],
    ) -> tuple[str, bool]:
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
                        action.assessments[issue.index].model_dump(mode="json"),
                    ),
                    sort_keys=True,
                )
                for issue in admission.rejected_assessments
                if issue.index is not None
            )
            if assess_batch in rejected_batches:
                gaps.add("Planner repeated the same rejected assessments.")
                return stop, False
            rejected_batches.add(assess_batch)
            return stop, True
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
                for item in (action.claims[issue.index],)
            )
            if batch in rejected_batches:
                gaps.add("Planner repeated the same rejected claims.")
                return stop, False
            rejected_batches.add(batch)
            return stop, True
        stop = reason or "NO_ELIGIBLE_NEXT_READ"
        if self._retry_rejected_claims and obligations:
            gaps.add(stop)
            signature = dumps(
                [
                    stop,
                    action.model_dump(
                        mode="json", exclude={"claims": {"__all__": {"relevance"}}},
                    ),
                    [(item.obligation_id, item.status, item.reason_code)
                     for item in obligations],
                ],
                sort_keys=True,
            )
            if signature in stalled_plans:
                gaps.add("Planner repeated a plan with no executable next read.")
                return stop, False
            stalled_plans.add(signature)
            return stop, True
        return stop, False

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
        evaluation_rejection_gaps: set[str] = set()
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
        tracker = InvestigationProgressTracker(
            self._no_progress_limit, self._chain_limit, self._material_identity,
        )
        assessment: GoalAssessment | None = None
        assessed = False
        aggregate_seconds = 0.0
        open_stop: AssessmentStop | None = None
        formal_answered = False
        formal_stalls = 0
        formal_boundary: str | None = None
        stalled_access = 0
        rejected_evaluations = 0
        rounds = 0
        new_evidence = False
        stop = "ROUND_LIMIT"
        closing_reason: str | None = None
        interaction_error: str | None = None
        decision_impact = goal.expected_decision_impact
        report_limitations: tuple[str, ...] = ()
        report_issues: tuple[VerificationReferenceIssue, ...] = ()
        report_correction_used = False
        report_selection: tuple[str, ...] = ()
        report_summary: str | None = None
        verified_report: ReportVerification | None = None
        local_refs: dict[str, str] = {}
        take_pending = getattr(self._planner, "take_pending_action", lambda: None)
        finish_batch = getattr(self._planner, "finish_batch", lambda *_: None)

        def evaluate(
            admission: PlanAdmissionResult, *, internal: bool = False,
        ) -> None:
            nonlocal latest_reference_issues, formal_boundary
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
                            f"action.assessments[{item.index}]"
                            if item.index is not None
                            else "action.assessments"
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
                    try:
                        finding = self._host.verify(assignment, item)
                    except BudgetExceeded as exc:
                        if self._formal_requested and assessment is None and not admission.accepted_assessments:
                            raise
                        formal_boundary = f"FORMAL_{exc}_EXHAUSTED"
                        gaps.add(formal_boundary)
                        break
                    evaluations[key] = finding
                findings[finding.finding_id] = finding
                latest[finding.claim_id] = (item.proposal.claim, finding)
                self._commit_verification_progress()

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
                try:
                    updated = self._host.annotate_finding(updated)
                except ContractViolation:
                    acquisition_gaps.add("FINDING_ANNOTATION_REJECTED")
                    continue
                latest[claim_id] = (claim, updated)
                findings[updated.finding_id] = updated
                annotated_events.add(event_key)
                for key, cached in tuple(evaluations.items()):
                    if cached.claim_id == claim_id and cached.finding_id == updated.finding_id:
                        evaluations[key] = updated
                self._commit_verification_progress()

        async def acquire_formal_read(request: ReadRequest) -> tuple[bool, str | None]:
            async with timeout(self._host.remaining_seconds(assignment)):
                observation = await self._gateway.read(request)
            observations.append(observation.observation_id)
            tracker.reads += int(observation.query_dispatched is True)
            tracker.unknown_reads += int(
                observation.query_dispatched is None and observation.executor is not None
            )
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
                return False, None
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
                return False, "RAW_OUTPUT_ARCHIVE_FAILED"
            new_evidence = self._host.record_observation(observation, interpreted.records)
            if self._publish_observation is not None:
                self._publish_observation()
            if new_evidence:
                tracker.reopen_for_material()
                rejected_batches.clear()
                stalled_plans.clear()
            collected_ids.update(record.evidence_id for record in interpreted.records)

            return new_evidence, None

        def current_findings() -> tuple[VerificationFinding, ...]:
            return self._host.current_findings(assignment, tuple(latest.values()))

        def checkpoint(*, adjudicated: bool = False) -> None:
            nonlocal assessment, aggregate_seconds, open_stop, assessed
            started = perf_counter()
            assessment = self._host.assessment_projection(assignment)
            aggregate_seconds += perf_counter() - started
            if assessment is not None:
                assessed = True
                tracker.checkpoint(assessment, self._host.assessments(assignment),
                                   adjudicated=adjudicated)
            open_stop = tracker.stop

        def formal_pending() -> bool:
            if formal_stalls >= self._no_progress_limit or formal_boundary:
                return False
            obligations = self._host.obligations(assignment)
            return any(
                item.status in {
                    ObligationStatus.OPEN, ObligationStatus.RUNNING, ObligationStatus.INVALIDATED,
                } for item in obligations
            ) or (self._formal_requested and not obligations and not formal_answered)

        def termination() -> str | None:
            if not self._formal_requested:
                return open_stop.reason_code if open_stop is not None else None
            if assessment is None:
                return "GOAL_ANSWERED" if formal_answered else None
            if open_stop is None or formal_pending():
                return None
            return "GOAL_ANSWERED" if formal_answered else open_stop.reason_code

        def progress(seconds: float) -> VerificationProgress:
            current = current_findings()
            assessments = self._host.current_assessments(assignment)
            projected = assessments[-48:]
            return VerificationProgress(
                rounds,
                tuple(item.model_copy(deep=True) for item in current),
                tuple(sorted(gaps | acquisition_gaps | _finding_gaps(current))),
                tuple(statuses),
                latest_reference_issues,
                self._host.obligations(assignment),
                self._host.remaining_budget(assignment),
                self._host.planning_requirements(assignment),
                projected,
                tuple(rejected_assessment_issues[-16:]),
                len(assessments) - len(projected),
                assessment.model_copy(deep=True) if assessment else None,
                tracker.snapshot(assessment, {}, seconds=aggregate_seconds) if assessment else None,
                formal_answered,
                seconds,
                self._host.goal_analysis(assignment),
                closing_reason,
                self._host.current_cognition(assignment)[-24:],
            )

        async def investigate_turn(
            action: ReadNetworkAction | ReadCliAction | LoadSkillAction | InspectEvidenceAction,
        ) -> tuple[str, str | None, str | None, str | None]:
            nonlocal formal_stalls, stalled_access
            feedback, issue, repeated, resource = await self._investigation_action(
                assignment, action, open_stopped=self._formal_requested and open_stop is not None,
            )
            if issue:
                gaps.add(issue)
            if isinstance(feedback, ReadFeedback):
                observations.append(feedback.observation_id)
                statuses.append(feedback.evidence_status.value)
                coverages.append(feedback.coverage)
                collected_ids.update(feedback.evidence_refs)
                tracker.reads += feedback.physical_reads or 0
                tracker.unknown_reads += int(feedback.physical_reads is None)
                tracker.reuses += int(feedback.reused)
                if feedback.error_code:
                    acquisition_gaps.add(feedback.error_code)
                if feedback.status is not ObservationStatus.SUCCEEDED:
                    issue = feedback.error_code or feedback.status.value
                    resource = False
            elif isinstance(feedback, str):
                tracker.skill_loads += int(feedback == "LOADED")
                tracker.skill_reuses += int(feedback == "REUSED")
                repeated = feedback == "REUSED"
                if feedback not in {"LOADED", "REUSED", "CATALOG_SEARCHED"}:
                    issue = feedback
                    resource = feedback == "BUDGET_EXHAUSTED"
            acquisition_status = (
                feedback.status.value if isinstance(feedback, ReadFeedback) else None
            )
            outcome = (
                "REJECTED" if issue else "REUSED" if repeated or (
                    isinstance(feedback, ReadFeedback) and feedback.reused
                ) else "EXECUTED"
            )
            boundary = None
            if assessment is not None:
                key = action.kind + ":" + action.request.model_dump_json(exclude={
                    "purpose", "refresh_reason", "hypothesis_refs", "evidence_refs",
                })
                tracker.action(action, key, issue, repeated=repeated, resource=resource)
                if open_stop is not None and (repeated or issue):
                    formal_stalls += 1
                checkpoint()
            if isinstance(action, InspectEvidenceAction):
                stalled_access = stalled_access + 1 if (repeated or issue) else 0
                if issue == "EVIDENCE_ACCESS_UNAVAILABLE" or stalled_access >= 3:
                    boundary = (
                        issue if issue == "EVIDENCE_ACCESS_UNAVAILABLE"
                        else "INVESTIGATION_NO_PROGRESS"
                    )
            return outcome, acquisition_status, issue, boundary

        def action_refs() -> dict[str, set[str]]:
            return {
                "observation_refs": set(observations),
                "evidence_refs": collected_ids
                | {ref for item in findings.values() for ref in item.evidence_refs},
                "finding_refs": set(findings),
                "assessment_refs": {
                    row.assessment_id for row in self._host.assessments(assignment)
                },
                "span_refs": set(self._host.report_spans(assignment)),
            }

        def material_progress() -> tuple[frozenset[str], frozenset[tuple[str, str]], int]:
            return (
                frozenset(
                    self._material_identity(item.evidence_id, item.observation_id)
                    for item in ledger.active_for_case(goal.case_id)
                ),
                frozenset((item.claim_id, item.assertion_truth.value) for item in current_findings()),
                tracker.snapshot(assessment, {}).material_progress_cycles if assessment else 0,
            )

        try:
            checkpoint()
            while True:
                pending = take_pending()
                if pending is None and rounds >= self._max_rounds:
                    break
                seconds = self._host.remaining_seconds(assignment)
                if seconds <= 0:
                    stop = "DEADLINE_REACHED"
                    break
                calls = self._host.remaining_budget(assignment).get("LLM_CALL")
                usage_before = self._host.resource_usage(assignment)
                deliveries_before = self._confirmed_material_deliveries()
                if pending is not None:
                    proposal = pending
                    model_progress = progress(seconds)
                else:
                    local_refs = {}
                    if closing_reason == "EVALUATE_REJECTIONS_NO_PROGRESS":
                        stop = closing_reason
                        break
                    if calls == 0:
                        stop = closing_reason or "BUDGET_EXCEEDED"
                        break
                    if rejected_evaluations >= 3:
                        closing_reason = "EVALUATE_REJECTIONS_NO_PROGRESS"
                    if end := termination():
                        if end != "INVESTIGATION_NO_PROGRESS" or calls is None:
                            stop = end
                            break
                        closing_reason = closing_reason or end
                    if calls == 1 and closing_reason is None:
                        closing_reason = "BUDGET_EXCEEDED"
                    rounds += 1
                    try:
                        async with timeout(seconds):
                            model_progress = progress(seconds)
                            proposal = await self._planner.propose_next(
                                goal.model_copy(deep=True), model_progress,
                            )
                    except PlannerExhausted:
                        rounds -= 1
                        stop = "NO_PROGRESS" if statuses and not new_evidence else "PLANNER_EXHAUSTED"
                        break
                    except ModelCallFailed as exc:
                        closing_reason = getattr(self._planner, "closing_reason", None) or closing_reason
                        gaps.add(exc.code)
                        interaction_error = exc.code
                        if (
                            closing_reason is None
                            and exc.stage in {"TOOL_ARGUMENT_VALIDATION", "TOOL_PROTOCOL"}
                            and self._host.remaining_budget(assignment).get("LLM_CALL", 0) > 0
                            and rounds < self._max_rounds
                        ):
                            closing_reason = exc.code
                            continue
                        stop = (
                            closing_reason or "BUDGET_EXCEEDED"
                            if self._host.remaining_budget(assignment).get("LLM_CALL") == 0
                            else exc.code
                        )
                        break
                    except ValueError as exc:
                        gaps.add(str(exc))
                        stop = "INVALID_PLAN"
                        break

                action = proposal.action if isinstance(proposal, VerificationTurnProposal) else proposal
                if self._confirmed_material_deliveries() > deliveries_before:
                    tracker.consume_material()
                    open_stop = tracker.stop
                    stalled_access = 0
                closing_reason = getattr(self._planner, "closing_reason", None) or closing_reason
                invocation = getattr(self._planner, "last_invocation", None)
                outcome = "INTERRUPTED"
                acquisition_status = None
                discovery_report = None
                failure_stage = None
                result_payload: dict[str, JsonValue] = {}
                action_codes: set[str] = set()
                material_before = material_progress()
                rejects_before = rejected_evaluations + stalled_access
                admission = PlanAdmissionResult(goal_id=goal.goal_id)
                analysis_before = self._host.goal_analysis(assignment)
                analysis_outcome = None
                analysis_error = None
                prior_gaps = set(gaps)
                prior_refs = action_refs() if self._record_action is not None else {}
                prior_obligations = (
                    {item.obligation_id: item for item in model_progress.obligations}
                    if self._record_action is not None else {}
                )
                try:
                    self._host.authorize_turn(assignment)
                    self._check_action_context()
                    goal_analysis = (
                        proposal.goal_analysis if isinstance(proposal, VerificationTurnProposal)
                        else None
                    )
                    if goal_analysis is not None:
                        try:
                            self._host.admit_goal_analysis(
                                assignment, GoalAnalysis.model_validate(
                                    goal_analysis.model_dump(exclude={"kind"}),
                                ),
                            )
                        except ContractViolation as exc:
                            analysis_outcome = "REJECTED"
                            analysis_error = str(exc)
                            gaps.add(analysis_error)
                            action_codes.add(analysis_error)
                            if self._formal_requested and not isinstance(action, EvaluateAction):
                                outcome = "REJECTED"
                                continue
                        else:
                            analysis_outcome = (
                                "REPLAY" if analysis_before == self._host.goal_analysis(assignment)
                                else "ADMITTED"
                            )
                            self._commit_verification_progress()
                            checkpoint()
                    if isinstance(action, (SubmitVerificationUpdate, SubmitClaims)):
                        try:
                            if isinstance(action, SubmitClaims):
                                if self._submit_claims is None:
                                    raise ContractViolation("VERIFICATION_UPDATE_UNAVAILABLE")
                                changed, local_refs = self._submit_claims(action)
                            else:
                                if self._submit_update is None:
                                    raise ContractViolation("VERIFICATION_UPDATE_UNAVAILABLE")
                                changed, local_refs = self._submit_update(action)
                        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                            code, _, detail = str(exc).partition(":")
                            outcome = "REJECTED"
                            action_codes.add(code)
                            result_payload["detail"] = str(exc)
                            field, _, guidance = detail.strip().partition(": ")
                            if hasattr(exc, "field"):
                                result_payload["field_path"] = exc.field
                            elif field:
                                result_payload["field_path"] = field
                            issue = VerificationReferenceIssue(
                                field=str(result_payload.get("field_path") or "verification_update"),
                                code=code,
                                invalid_refs=(exc.ref,) if hasattr(exc, "ref") else (),
                                reference_source=getattr(exc, "guidance", guidance or str(exc)),
                            )
                            reference_issues.append(issue)
                            rejected_assessment_issues.append(issue)
                            latest_reference_issues = (issue,)
                            rejected_evaluations += 1
                        except RuntimeError as exc:
                            if str(exc) != "VERIFICATION_PERSISTENCE_ERROR":
                                raise
                            outcome = "REJECTED"
                            action_codes.add(str(exc))
                        else:
                            rejected_evaluations = 0
                            latest_reference_issues = ()
                            if not changed:
                                tracker.action(action, action.kind, repeated=True)
                            result_payload.update(committed=changed, refs=local_refs)
                            outcome = "COMMITTED" if changed else "NO_CHANGE"
                            checkpoint(adjudicated=changed)
                        continue

                    if isinstance(action, RequestVerificationRead):
                        try:
                            if self._request_read is None:
                                raise PermissionDenied("VERIFICATION_READ_REQUEST_UNAVAILABLE")
                            changed, command = self._request_read(action)
                        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                            outcome = "REJECTED"
                            action_codes.add(str(exc))
                        else:
                            outcome = "GRANTED" if changed else "ALREADY_AUTHORIZED"
                            result_payload["authorized_command"] = command
                        continue

                    if isinstance(action, ReportVerification):
                        current = self._host.assessment_projection(assignment)
                        applicable = set(current.applicable_assessment_refs) if current else set()
                        selected = tuple(local_refs.get(ref, ref) for ref in action.assessment_refs)
                        if (current and "assessment_refs" not in action.model_fields_set
                                and len(applicable) == 1):
                            selected = current.basis_assessment_refs
                        if len(set(selected)) != len(selected) or not set(selected) <= applicable:
                            outcome = "REJECTED"
                            interaction_error = "REPORT_ASSESSMENT_NOT_CURRENT"
                            action_codes.add(interaction_error)
                            result_payload["field_path"] = "assessment_refs"
                            report_issues = (VerificationReferenceIssue(
                                field="assessment_refs", code=interaction_error,
                                invalid_refs=tuple(ref for ref in selected if ref not in applicable),
                                reference_source="Use distinct current assessments from this assignment.",
                            ),)
                            continue
                        cognition = self._host.current_cognition(assignment)
                        if action.stop_intent == "GOAL_PREMISE_INVALID" and not any(
                            row.goal_critique == "GOAL_PREMISE_INVALID"
                            and set(row.basis_refs) <= set(selected)
                            for row in cognition
                        ):
                            outcome = "REJECTED"
                            action_codes.add("REPORT_GOAL_CRITIQUE_NOT_GROUNDED")
                            continue
                        outcome = "STOPPED"
                        interaction_error = None
                        verified_report = action
                        report_selection = selected
                        report_summary = action.summary
                        stop = (
                            "GOAL_PREMISE_INVALID" if action.stop_intent == "GOAL_PREMISE_INVALID"
                            else "GOAL_ANSWERED" if formal_answered
                            else closing_reason or "AGENT_STOPPED"
                        )
                        if action.summary:
                            decision_impact = action.summary
                        break

                    if isinstance(action, (
                        ReadNetworkAction, ReadCliAction, LoadSkillAction, InspectEvidenceAction,
                    )):
                        outcome, acquisition_status, issue, boundary = await investigate_turn(
                            action,
                        )
                        if issue:
                            action_codes.add(issue)
                            failure_stage = (
                                "TOOL_EXECUTION" if acquisition_status else
                                "RESOURCE_EXHAUSTION" if issue.endswith("_EXHAUSTED") else
                                "HOST_ADMISSION"
                            )
                        if boundary:
                            if closing_reason or calls is None:
                                stop = issue or boundary
                                break
                            closing_reason = boundary
                        continue

                    if isinstance(action, RequestDiscoveryAction):
                        try:
                            if self._request_discovery is None:
                                raise PermissionDenied("DISCOVER_UNAVAILABLE")
                            report = await self._request_discovery(action)
                        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
                            action_codes.add(str(exc))
                            failure_stage = (
                                "RESOURCE_EXHAUSTION" if isinstance(exc, BudgetExceeded)
                                else "DELEGATION_ADMISSION"
                            )
                            outcome = "REJECTED"
                        else:
                            outcome = "EXECUTED"
                            discovery_report = {
                                "primitive": "REPORT", "task_type": "DISCOVER",
                                "delegation_id": report.delegation_id,
                                "outcome": report.outcome, "stop_reason": report.stop_reason,
                                "summary": report.summary, "unresolved": report.unresolved,
                                "limitations": report.limitations,
                                "topology_refs": report.topology_refs,
                                "unresolved_need_refs": report.unresolved_need_refs,
                                "observation_refs": report.observation_refs,
                            }
                        continue

                    if isinstance(action, DiscoverBindingAction):
                        resource = False
                        try:
                            request, reason = self._host.discover_binding(assignment, action)
                        except BudgetExceeded as exc:
                            if assessment is None:
                                raise
                            resource = True
                            request, reason = None, f"FORMAL_{exc}_EXHAUSTED"
                        if request is None:
                            if reason:
                                gaps.add(reason)
                                action_codes.add(reason)
                            outcome = "REJECTED"
                            if assessment is not None:
                                tracker.action(
                                    action, action.kind, reason, repeated=True, resource=resource,
                                )
                                checkpoint()
                            elif not self._host.obligations(assignment):
                                stop = reason or "DISCOVERY_UNAVAILABLE"
                                break
                            continue
                        new_evidence, error = await acquire_formal_read(request)
                        acquisition_status = statuses[-1]
                        outcome = "EXECUTED" if error is None else "FAILED"
                        if error:
                            action_codes.add(error)
                            stop = error
                            break
                        if assessment is not None:
                            tracker.action(action, action.kind)
                        checkpoint()
                        continue

                    if isinstance(action, StopAction):
                        report_error = None
                        if action.assessments:
                            admission = self._host.admit(assignment, EvaluateAction(
                                kind="EVALUATE", assessments=action.assessments,
                            ))
                            self._commit_verification_progress()
                            evaluate(admission)
                            if admission.plan_error:
                                action_codes.add(admission.plan_error.code)
                                gaps.add(admission.plan_error.reason)
                            action_codes.update(item.code for item in admission.rejected_assessments)
                            if admission.plan_error or admission.rejected_assessments:
                                report_error = "REPORT_ASSESSMENT_REJECTED"
                            checkpoint(adjudicated=bool(admission.accepted_assessments))
                        if action.report_issues:
                            report_issues += action.report_issues
                            latest_reference_issues += action.report_issues
                            report_error = report_error or (
                                "REPORT_ASSESSMENT_REJECTED" if any(
                                    issue.field == "action.assessments" for issue in action.report_issues
                                ) else "REPORT_SUMMARY_REJECTED"
                            )
                        report_limitations = tuple(dict.fromkeys((*report_limitations, *action.limitations)))
                        gaps.update(action.unresolved_conditions)
                        if action.reason:
                            gaps.add(action.reason)
                        if action.decision_impact is not None:
                            decision_impact = action.decision_impact
                        outcome = "STOPPED"
                        stop = ("GOAL_ANSWERED" if self._formal_requested and formal_answered
                                else closing_reason or "AGENT_STOPPED")
                        if report_error:
                            interaction_error = report_error
                            action_codes.add(report_error)
                            if (
                                not report_correction_used
                                and rounds < self._max_rounds
                                and self._host.remaining_seconds(assignment) > 0
                                and (self._host.remaining_budget(assignment).get("LLM_CALL") or 0) > 0
                            ):
                                report_correction_used = True
                                closing_reason = closing_reason or stop
                                outcome = "PARTIALLY_ADMITTED" if admission.accepted_assessments else "REJECTED"
                                continue
                        break

                    retry_refs = None
                    adjudicated = False
                    if isinstance(action, EvaluateAction):
                        admission = self._host.admit(assignment, action)
                        self._commit_verification_progress()
                        if admission.plan_error is not None:
                            action_codes.add(admission.plan_error.code)
                            outcome = "REJECTED"
                            gaps.add(admission.plan_error.reason)
                            if self._formal_requested:
                                stop = admission.plan_error.code
                                break
                            continue
                        gaps.clear()
                        if analysis_error:
                            gaps.add(analysis_error)
                        if admission.accepted:
                            formal_boundary = None
                        elif admission.blocked and not self._host.obligations(assignment):
                            formal_boundary = admission.blocked[0].code
                        issues = (
                            admission.rejected + admission.blocked + admission.rejected_assessments
                        )
                        action_codes.update(item.code for item in issues)
                        accepted = bool(admission.accepted or admission.accepted_assessments)
                        had_rejection = bool(issues or analysis_error)
                        outcome = "PARTIALLY_ADMITTED" if accepted and had_rejection else (
                            "ADMITTED" if accepted else "REJECTED"
                        )
                        evaluate(admission)
                        formal_answered = self._host.goal_answered(assignment, current_findings())
                        adjudicated = bool(admission.accepted_assessments)
                        checkpoint(adjudicated=adjudicated)
                        if not self._formal_requested:
                            continue
                        if end := termination():
                            stop = end
                            break
                    elif isinstance(action, RetryObligationAction):
                        retry_refs, rejected = self._host.request_retries(assignment, action)
                        gaps.update(f"{item.code}: {item.reason}" for item in rejected)
                        action_codes.update(item.code for item in rejected)
                        outcome = "PARTIALLY_ADMITTED" if retry_refs and rejected else (
                            "ADMITTED" if retry_refs else "REJECTED"
                        )
                        if not retry_refs:
                            if assessment is not None:
                                tracker.action(
                                    action, action.kind, "RETRY_NOT_ELIGIBLE", repeated=True,
                                )
                                checkpoint()
                            continue
                        if not self._formal_requested:
                            continue

                    ready = admission.accepted
                    # The planner may omit previously admitted responsibilities from a revision.
                    # Recompute their executable plans through the same authority boundary.
                    if self._host.obligations(assignment):
                        refreshed = self._host.refresh(assignment, obligation_refs=retry_refs)
                        if refreshed.plan_error is not None:
                            stop = refreshed.plan_error.code
                            gaps.add(refreshed.plan_error.reason)
                            break
                        evaluate(refreshed, internal=True)
                        ready = refreshed.accepted or ready
                        formal_answered = self._host.goal_answered(assignment, current_findings())
                        checkpoint()
                        if end := termination():
                            stop = end
                            break

                    try:
                        request, reason = self._host.next_authorized_read(
                            assignment, ready, retry_refs=retry_refs,
                        )
                    except BudgetExceeded as exc:
                        if assessment is None:
                            raise
                        formal_boundary = f"FORMAL_{exc}_EXHAUSTED"
                        request, reason = None, formal_boundary
                    if request is None:
                        if reason:
                            action_codes.add(reason)
                        if isinstance(action, RetryObligationAction):
                            outcome = "REJECTED"
                        if assessment is not None:
                            if outcome != "REJECTED" or not isinstance(action, EvaluateAction):
                                if not adjudicated and not formal_answered:
                                    tracker.action(action, action.kind, reason, repeated=True)
                                elif not adjudicated and not open_stop:
                                    tracker.action(action, action.kind, repeated=True)
                            if open_stop is not None or tracker.stop is not None:
                                formal_stalls += 1
                            checkpoint()
                            if end := termination():
                                stop = end
                                break
                            if reason and not formal_answered and (
                                retry_refs or isinstance(action, EvaluateAction) and action.claims
                            ):
                                gaps.add(reason)
                            continue
                        if isinstance(action, EvaluateAction):
                            stop, retry = self._evaluation_without_read(
                                admission, action, reason, self._host.obligations(assignment),
                                gaps, rejected_batches, stalled_plans,
                            )
                            if retry:
                                continue
                            break
                        if reason:
                            gaps.add(reason)
                        continue

                    new_evidence, error = await acquire_formal_read(request)
                    formal_stalls = 0
                    acquisition_status = statuses[-1]
                    if error:
                        action_codes.add(error)
                        stop = error
                        break
                    checkpoint()
                    if new_evidence and ready:
                        # Readmission refreshes authority and requirements against the new evidence.
                        refreshed = self._host.refresh(assignment, obligation_refs=retry_refs)
                        if refreshed.plan_error is not None:
                            gaps.add(refreshed.plan_error.reason)
                            stop = refreshed.plan_error.code
                            break
                        evaluate(refreshed, internal=True)
                        formal_answered = self._host.goal_answered(assignment, current_findings())
                        checkpoint()
                        if end := termination():
                            stop = end
                            break
                except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
                    outcome = "REJECTED"
                    action_codes.add(str(exc))
                    raise
                except TimeoutError:
                    action_codes.add("DEADLINE_REACHED")
                    raise
                finally:
                    material_after = material_progress()
                    advanced = bool(
                        material_after[0] - material_before[0]
                        or material_after[1] - material_before[1]
                        or material_after[2] > material_before[2]
                    )
                    if advanced:
                        rejected_evaluations = 0
                    if isinstance(action, EvaluateAction) and outcome in {
                        "REJECTED", "PARTIALLY_ADMITTED",
                    }:
                        if not advanced:
                            rejected_evaluations += 1
                        evaluation_rejection_gaps.update(gaps - prior_gaps)
                        evaluation_rejection_gaps.update(action_codes)
                    if note_result := getattr(self._planner, "note_action_result", None):
                        note_result({
                            "status": outcome,
                            "acquisition_status": acquisition_status,
                            "committed": bool(admission.accepted or admission.accepted_assessments),
                            **({"reference_issues": [
                                item.model_dump(mode="json") for item in latest_reference_issues
                            ]} if latest_reference_issues and (
                                admission.rejected or admission.rejected_assessments
                                or isinstance(action, StopAction) and action.report_issues
                            ) else {}),
                            **({"accepted_assessment_refs": [
                                row.assessment_id for row in admission.accepted_assessments
                            ]} if admission.accepted_assessments else {}),
                            **({"stage": failure_stage or "HOST_ADMISSION",
                                "retryable": failure_stage != "RESOURCE_EXHAUSTION"}
                               if outcome == "REJECTED" else {}),
                            **({"discovery_report": discovery_report} if discovery_report else {}),
                            **result_payload,
                            "codes": sorted({
                                code for value in action_codes
                                if fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code := value.split(":")[0])
                            }),
                        })
                    if isinstance(action, SubmitVerificationUpdate) and outcome == "REJECTED":
                        if reject_report := getattr(self._planner, "reject_dependent_report", None):
                            reject_report()
                    if self._record_action is not None:
                        codes = {
                            code for issue in action_codes
                            if fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code := issue.split(":")[0])
                        }
                        reason_codes: list[JsonValue] = [code for code in sorted(codes)[:16]]
                        obligation_refs: list[JsonValue] = [
                            item.obligation_id for item in self._host.obligations(assignment)
                            if item != prior_obligations.get(item.obligation_id)
                        ]
                        payload: dict[str, JsonValue] = {
                            "case_id": goal.case_id,
                            "goal_id": goal.goal_id,
                            "assignment_ref": assignment.assignment_ref,
                            "round": rounds,
                            "call_id": invocation,
                            "action_kind": action.kind,
                            "outcome": outcome,
                            "acquisition_status": acquisition_status,
                            "goal_analysis_outcome": analysis_outcome,
                            "goal_analysis_revision": len(
                                self._host.goal_analysis_history(assignment)
                            ),
                            "plan_revision": assessment.plan_revision if assessment else 0,
                            "aggregation_status": assessment.status if assessment else None,
                            "aggregation_gaps": list(assessment.reason_codes) if assessment else [],
                            "material_progress": advanced,
                            "rejections_before": rejects_before,
                            "rejections_after": rejected_evaluations + stalled_access,
                            "access_stalls": stalled_access,
                            "claim_admission": [
                                {"index": item.index, "code": "ADMITTED", "ref": item.claim_id}
                                for item in admission.accepted
                            ] + [
                                {"index": item.index, "code": item.code, "ref": item.claim_id}
                                for item in admission.deduplicated
                            ] + [
                                {"index": item.index, "code": item.code,
                                 "field": item.reference_issue.field if item.reference_issue else None,
                                 "reason": item.reason if item.code in {
                                     "CAPABILITY_UNAVAILABLE", "ROUTE_SELECTION_UNSUPPORTED",
                                     "CHECKER_UNAVAILABLE",
                                 } else None}
                                for item in (*admission.rejected, *admission.blocked)
                            ],
                            "assessment_admission": [
                                {"index": index, "ref": item.assessment_id,
                                 "code": "REPLAY" if item.assessment_id in prior_refs["assessment_refs"]
                                 else "ADMITTED"}
                                for index, item in zip(
                                    admission.accepted_assessment_indices,
                                    admission.accepted_assessments,
                                    strict=False,
                                )
                            ] + [
                                {"index": item.index, "code": item.code,
                                 "field": item.reference_issue.field if item.reference_issue else None,
                                 **({"reference_issue": item.reference_issue.model_dump(mode="json")}
                                    if item.reference_issue else {"reason": item.reason})}
                                for item in admission.rejected_assessments
                            ],
                            "reason_codes": reason_codes,
                            "resources": {
                                name: value - usage_before.get(name, 0)
                                for name, value in self._host.resource_usage(assignment).items()
                                if value > usage_before.get(name, 0)
                            },
                            "obligation_refs": obligation_refs[:32],
                        }
                        for field, refs in action_refs().items():
                            new_refs: list[JsonValue] = [
                                ref for ref in sorted(refs - prior_refs[field])[:32]
                            ]
                            payload[field] = new_refs
                        self._record_action("verification_action_result", payload)
        except (PermissionDenied, ContractViolation) as exc:
            stop = str(exc)
            gaps.add(stop)
        except BudgetExceeded as exc:
            gaps.add(str(exc))
            stop = "BUDGET_EXCEEDED"
        except TimeoutError:
            stop = "DEADLINE_REACHED"

        finish_batch(stop)
        checkpoint()
        current = current_findings()
        if stop != "GOAL_ANSWERED" or assessment is not None:
            self._host.stop_unfinished(assignment, formal_boundary or stop)
        # Preserve a real simultaneous budget/deadline stop and an already answered
        # formal lane. receive_report independently rechecks formal discharge.
        answered = False
        if self._formal_requested and formal_answered:
            try:
                answered = self._host.goal_answered(assignment, current)
            except PermissionDenied:
                pass
        investigation = None
        if assessed and assessment is not None:
            investigation = tracker.snapshot(
                assessment, self._host.resource_usage(assignment), seconds=aggregate_seconds,
            ).model_copy(update={
                "assessment_stop": finish_assessment(assessment, open_stop, stop),
            })
        if len(current) != len(latest):
            gaps.add("FINDING_CONTEXT_CHANGED")
        contradictions = tuple(
            item.finding_id for item in current if item.assertion_truth is TruthValue.INCONSISTENT
        )
        admitted_assessments = self._host.assessments(assignment)
        current_assessments = self._host.current_assessments(assignment)
        applicable_assessments = set(assessment.applicable_assessment_refs) if assessment else set()
        cognition = self._host.current_cognition(assignment)
        settled_subjects = {
            row.argument.subject_ref for row in current_assessments
            if row.argument and row.assessment_id in applicable_assessments
            and row.proposal.assessment in {"SUPPORTED", "REFUTED"}
        }
        if answered:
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
        relevant_direct = applicable_assessments.intersection(
            row.assessment_id for row in current_assessments if row.direct_goal_answer
        )
        if verified_report is not None:
            relevant_direct.intersection_update(report_selection)
        if verified_report and (
            stop == "GOAL_PREMISE_INVALID"
            or verified_report.stop_intent == "COMPLETE" and (relevant_direct or answered)
        ):
            execution = "COMPLETED"
        elif admitted_assessments or findings or self._host.cognition(assignment):
            execution = "PARTIAL"
        elif interaction_error:
            execution = "FAILED"
        else:
            execution = "BLOCKED"
        return VerificationReport(
            goal_id=goal.goal_id,
            case_id=goal.case_id,
            assignment_ref=assignment.assignment_ref,
            status=status,
            answer=report_summary or stop,
            agent_reported=verified_report is not None,
            execution_outcome=execution if self._submit_update is not None else "TERMINATED",
            reported_assessment_refs=report_selection,
            cognition_refs=tuple(row.ref for row in cognition),
            decision_impact=decision_impact,
            reason_codes=(stop, *sorted((admission_codes | finding_codes) - {stop})),
            stop_reason=stop,
            closing_reason=closing_reason,
            interaction_error=interaction_error,
            rounds=rounds,
            finding_refs=tuple(findings),
            current_finding_refs=tuple(item.finding_id for item in current),
            obligations=self._host.obligations(assignment),
            evidence_refs=tuple(
                sorted({ref for item in findings.values() for ref in item.evidence_refs})
            ),
            unresolved_unknown_refs=(() if answered else goal.critical_unknown_refs),
            limitations=report_limitations,
            report_issues=report_issues,
            unresolved_conditions=tuple(sorted(
                gaps | (evaluation_rejection_gaps if stop == "EVALUATE_REJECTIONS_NO_PROGRESS"
                        else set())
                | (acquisition_gaps if stop != "GOAL_ANSWERED" else set())
                | _finding_gaps(current)
                | {row.statement for row in cognition if row.kind == "condition"
                   and row.ref not in settled_subjects}
                | {
                    condition for row in current_assessments
                    if row.assessment_id in applicable_assessments
                    for condition in row.proposal.unresolved_conditions
                }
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
                row.assessment_id for row in current_assessments
            ),
            rejected_assessments=tuple({
                issue.model_dump_json(): issue for issue in rejected_assessment_issues
            }.values()),
            investigation=investigation,
            formal_stop_reason=(
                "GOAL_ANSWERED" if answered else formal_boundary
                or ("FORMAL_NO_PROGRESS" if formal_stalls >= self._no_progress_limit else None)
                or ("NO_FORMAL_OBLIGATION_PROPOSED" if assessment is not None
                    and not self._formal_requested and not self._host.obligations(assignment)
                    and not admission_codes else stop)
            ),
        )


def _finding_gaps(findings: tuple[VerificationFinding, ...]) -> set[str]:
    return {
        gap
        for item in findings
        for gap in (*item.missing_requirements, *item.missing_facts, item.unresolved_reason)
        if gap is not None
    }
