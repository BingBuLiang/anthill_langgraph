"""Bounded Goal execution using Host authority and deterministic verification."""

from asyncio import timeout
from collections.abc import Awaitable, Callable
from re import fullmatch

from pydantic import JsonValue

from anthill.case.orchestration.report_admission import report_fingerprint
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.contracts.context_pack import ReadFeedback
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.goals import (
    InspectEvidenceAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    ReportVerification,
    RequestDiscoveryAction,
    RequestVerificationScope,
    VerificationAssignment,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.scoping import ScopingResult
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.hypothesis_verification.investigation import InvestigationProgressTracker
from anthill.diagnosis.hypothesis_verification.planner import (
    PlannerExhausted,
    VerificationPlanner,
    VerificationProgress,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger


class HypothesisVerificationAgent:
    def __init__(
        self,
        *,
        planner: VerificationPlanner,
        host: VerificationHost,
        ledger: InMemoryEvidenceLedger,
        max_rounds: int = 24,
        inspect_evidence: Callable[[EvidenceAction], bool | str] | None = None,
        confirmed_material_deliveries: Callable[[], int] = lambda: 0,
        investigate: (
            Callable[
                [ReadNetworkAction | ReadCliAction | LoadSkillAction], Awaitable[ReadFeedback | str]
            ]
            | None
        ) = None,
        no_progress_limit: int = 3,
        investigation_chain_limit: int = 8,
        material_identity: Callable[[str, str], str] = lambda ref, origin: origin,
        prepare_report: Callable[[ReportVerification, int], VerificationReport] | None = None,
        submit_claims: Callable[[SubmitClaims], tuple[bool, dict[str, str]]] | None = None,
        request_scope: Callable[[RequestVerificationScope], tuple[str, ...]] | None = None,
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
        self._no_progress_limit = no_progress_limit
        self._chain_limit = investigation_chain_limit
        self._material_identity = material_identity
        self._prepare_report = prepare_report
        self._submit_claims = submit_claims
        self._request_scope = request_scope
        self._record_action = record_action
        self._check_action_context = check_action_context
        self._close_evidence = close_evidence
        self._request_discovery = request_discovery
        self._started = started
        self._planner = planner
        self._host = host
        self._ledger = ledger
        self._max_rounds = max_rounds
        self._inspect_evidence = inspect_evidence
        self._confirmed_material_deliveries = confirmed_material_deliveries
        self._investigate = investigate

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
    ) -> tuple[ReadFeedback | str | None, str | None, bool, bool]:
        try:
            if isinstance(action, (ReadNetworkAction, ReadCliAction)):
                self._host.authorize_turn(assignment)
            if isinstance(action, InspectEvidenceAction):
                if self._inspect_evidence is None:
                    raise ContractViolation("EVIDENCE_ACCESS_UNAVAILABLE")
                result = self._inspect_evidence(action.request)
                if result == "REUSED":
                    return None, None, True, False
                if result == "RESTORED_FOLDED":
                    return result, None, False, False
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


    async def _run(self, assignment: VerificationAssignment) -> VerificationReport:
        goal = assignment.goal
        ledger = self._ledger
        observations: list[str] = []
        statuses: list[str] = []
        coverages: list[Coverage | None] = []
        collected_ids: set[str] = set()
        gaps: set[str] = set()
        acquisition_gaps: set[str] = set()
        reference_issues: list[VerificationReferenceIssue] = []
        latest_reference_issues: tuple[VerificationReferenceIssue, ...] = ()
        tracker = InvestigationProgressTracker(
            self._no_progress_limit, self._chain_limit,
        )
        stalled_access = 0
        rejected_evaluations = 0
        rounds = 0
        stop = "ROUND_LIMIT"
        closing_reason: str | None = None
        interaction_error: str | None = None
        decision_impact = goal.expected_decision_impact
        committed_cognition = False
        verified_report: VerificationReport | None = None
        local_refs: dict[str, str] = {}
        take_pending = getattr(self._planner, "take_pending_action", lambda: None)
        finish_batch = getattr(self._planner, "finish_batch", lambda *_: None)

        def progress(seconds: float) -> VerificationProgress:
            resources = self._host.remaining_budget(assignment)
            return VerificationProgress(
                rounds=rounds,
                gaps=tuple(sorted(gaps | acquisition_gaps)),
                read_statuses=tuple(statuses),
                reference_issues=latest_reference_issues,
                remaining_budget=resources,
                investigation=tracker.snapshot(self._host.resource_usage(assignment)),
                remaining_seconds=seconds,
                closing_reason=closing_reason,
            )

        async def investigate_turn(
            action: ReadNetworkAction | ReadCliAction | LoadSkillAction | InspectEvidenceAction,
            result_payload: dict[str, JsonValue],
        ) -> tuple[str, str | None, str | None, str | None]:
            nonlocal stalled_access
            feedback, issue, repeated, resource = await self._investigation_action(
                assignment, action,
            )
            if feedback == "RESTORED_FOLDED":
                return "EXECUTED", None, None, None
            if issue:
                gaps.add(issue)
            if isinstance(feedback, ReadFeedback):
                result_payload.update(feedback.model_dump(mode="json", exclude={"request", "archived_stdout"}))
                result_payload["observation_status"] = result_payload.pop("status")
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
            key = action.kind + ":" + action.request.model_dump_json(exclude={
                "purpose", "refresh_reason", "hypothesis_refs", "evidence_refs",
            })
            tracker.action(action, key, issue, repeated=repeated, resource=resource)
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
                "evidence_refs": collected_ids,
                "span_refs": set(self._host.report_spans(assignment)),
            }

        def material_progress() -> tuple[frozenset[str], int]:
            return (
                frozenset(
                    self._material_identity(item.evidence_id, item.observation_id)
                    for item in ledger.active_for_case(goal.case_id)
                ),
                tracker.snapshot({}).material_progress_cycles,
            )

        try:
            while True:
                if getattr(self._planner, "interaction_archive_failed", False):
                    stop = interaction_error = "VERIFICATION_INTERACTION_ARCHIVE_FAILED"
                    gaps.add(stop)
                    break
                if closing_reason is not None:
                    # A boundary reached by one action ends its investigation batch.
                    # The next model turn can use the report-only menu.
                    finish_batch(closing_reason)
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
                    if end := tracker.stop:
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
                        stop = "PLANNER_EXHAUSTED"
                        break
                    except ModelCallFailed as exc:
                        closing_reason = getattr(self._planner, "closing_reason", None) or closing_reason
                        gaps.add(exc.code)
                        interaction_error = exc.code
                        if exc.stage == "HOST_ADMISSION":
                            reference_issues.extend(
                                VerificationReferenceIssue.model_validate({
                                    "field": issue["field_path"], "code": exc.code,
                                    "invalid_refs": issue.get("invalid_refs", ()),
                                    "reference_source": issue["message"],
                                })
                                for issue in exc.detail
                            )
                            stop = closing_reason or exc.code
                            break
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

                action = proposal
                if self._confirmed_material_deliveries() > deliveries_before:
                    tracker.consume_material()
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
                prior_refs = action_refs() if self._record_action is not None else {}
                try:
                    self._host.authorize_turn(assignment)
                    self._check_action_context()
                    if isinstance(action, VerificationReport):
                        verified_report = action
                        outcome = "STOPPED"
                        interaction_error = None
                        break
                    if isinstance(action, SubmitClaims):
                        try:
                            if self._submit_claims is None:
                                raise ContractViolation("VERIFICATION_UPDATE_UNAVAILABLE")
                            changed, local_refs = self._submit_claims(action)
                        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                            code, _, detail = str(exc).partition(":")
                            outcome = "REJECTED"
                            action_codes.add(code)
                            result_payload["committed"] = False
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
                            latest_reference_issues = (issue,)
                            rejected_evaluations += 1
                        except RuntimeError as exc:
                            if str(exc) != "VERIFICATION_PERSISTENCE_ERROR":
                                raise
                            outcome = "REJECTED"
                            action_codes.add(str(exc))
                        else:
                            if changed:
                                rejected_evaluations = 0
                                latest_reference_issues = ()
                                committed_cognition = True
                                tracker.note_cognition_commit()
                            else:
                                tracker.action(action, action.kind, repeated=True)
                            result_payload.update(committed=changed, refs=local_refs)
                            outcome = "COMMITTED" if changed else "NO_CHANGE"
                        continue

                    if isinstance(action, RequestVerificationScope):
                        try:
                            if self._request_scope is None:
                                raise PermissionDenied("VERIFICATION_SCOPE_REQUEST_UNAVAILABLE")
                            devices = self._request_scope(action)
                        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                            outcome = "REJECTED"
                            action_codes.add(str(exc))
                        else:
                            outcome = "GRANTED" if devices else "ALREADY_AUTHORIZED"
                            result_payload["authorized_devices"] = list(devices)
                        continue

                    if isinstance(action, ReportVerification):
                        try:
                            if self._prepare_report is None:
                                raise ContractViolation("VERIFICATION_REPORT_UNAVAILABLE")
                            verified_report = self._prepare_report(action, rounds)
                        except (ContractViolation, PermissionDenied) as exc:
                            outcome = "REJECTED"
                            interaction_error = str(exc).split(":", 1)[0]
                            action_codes.add(interaction_error)
                            result_payload["committed"] = False
                            result_payload["field_path"] = getattr(exc, "field", "report")
                            latest_reference_issues = (VerificationReferenceIssue(
                                field=getattr(exc, "field", "report"),
                                code=interaction_error,
                                invalid_refs=(ref,) if (ref := getattr(exc, "ref", None)) else (),
                                reference_source=getattr(exc, "guidance", str(exc)),
                            ),)
                            reference_issues.extend(latest_reference_issues)
                            rejected_evaluations += 1
                            if closing_reason:
                                stop = closing_reason
                                break
                            continue
                        outcome = "STOPPED"
                        interaction_error = None
                        break

                    if isinstance(action, (
                        ReadNetworkAction, ReadCliAction, LoadSkillAction, InspectEvidenceAction,
                    )):
                        outcome, acquisition_status, issue, boundary = await investigate_turn(
                            action, result_payload,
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
                                "observation_refs": report.observation_refs,
                            }
                        continue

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
                        or material_after[1] > material_before[1]
                    )
                    if advanced and not isinstance(action, (SubmitClaims, ReportVerification)):
                        # A productive investigation gets room to continue. Keep the last
                        # rejected reference visible until the Agent corrects its submission.
                        rejected_evaluations = 0
                    if note_result := getattr(self._planner, "note_action_result", None):
                        note_result({
                            "status": outcome,
                            "acquisition_status": acquisition_status,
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
                    if self._record_action is not None:
                        codes = {
                            code for issue in action_codes
                            if fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code := issue.split(":")[0])
                        }
                        reason_codes: list[JsonValue] = [code for code in sorted(codes)[:16]]
                        payload: dict[str, JsonValue] = {
                            "case_id": goal.case_id,
                            "goal_id": goal.goal_id,
                            "assignment_ref": assignment.assignment_ref,
                            "round": rounds,
                            "call_id": invocation,
                            "action_kind": (
                                "REPORT_VERIFICATION" if isinstance(action, VerificationReport)
                                else action.kind
                            ),
                            **({"report_digest": report_fingerprint(verified_report),
                                "native_invocation": verified_report.native_invocation,
                                "native_call_id": verified_report.native_call_id}
                               if isinstance(action, (ReportVerification, VerificationReport))
                               and verified_report is not None else {}),
                            "outcome": outcome,
                            "acquisition_status": acquisition_status,
                            "material_progress": advanced,
                            "rejections_before": rejects_before,
                            "rejections_after": rejected_evaluations + stalled_access,
                            "access_stalls": stalled_access,
                            "reason_codes": reason_codes,
                            "resources": {
                                name: value - usage_before.get(name, 0)
                                for name, value in self._host.resource_usage(assignment).items()
                                if value > usage_before.get(name, 0)
                            },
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
        investigation = tracker.snapshot(self._host.resource_usage(assignment))
        if verified_report is not None:
            return verified_report.model_copy(update={"investigation": investigation})
        if observations or committed_cognition:
            execution = "PARTIAL"
        elif interaction_error:
            execution = "FAILED"
        else:
            execution = "BLOCKED"
        return VerificationReport(
            goal_id=goal.goal_id,
            case_id=goal.case_id,
            assignment_ref=assignment.assignment_ref,
            answer=stop,
            agent_reported=False,
            execution_outcome=execution,
            investigation=investigation,
            decision_impact=decision_impact,
            reason_codes=(stop,),
            stop_reason=stop,
            closing_reason=closing_reason,
            interaction_error=interaction_error,
            rounds=rounds,
            unresolved_conditions=tuple(sorted(gaps | acquisition_gaps)),
            observation_refs=tuple(dict.fromkeys(observations)),
            span_refs=self._host.report_spans(assignment),
            read_statuses=tuple(statuses),
            read_coverages=tuple(coverages),
            reference_issues=tuple(reference_issues),
        )
