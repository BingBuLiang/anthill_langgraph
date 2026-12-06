"""Verification planning interface and deterministic fake."""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from json import loads
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue
from pydantic_core import to_json, to_jsonable_python

from anthill.case.orchestration.verification_admission import policy_binding_discovery
from anthill.contracts.case import ReportedSymptom
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentRecord,
    EvaluateAction,
    GoalAnalysis,
    GoalAssessment,
    InspectEvidenceAction,
    InvestigationProgress,
    ReadNetworkAction,
    ReportVerification,
    RetryObligationAction,
    SubmitVerificationUpdate,
    VerificationAction,
    VerificationAssignment,
    VerificationCognitionRecord,
    VerificationGoal,
    VerificationObligation,
    VerificationReferenceIssue,
    VerificationTurnProposal,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    compact_model_context,
    exposed_tools,
    rejected_exchange,
    tool_calls,
    tool_failure,
    tool_result,
    validate_native_actions,
)
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    ModelDelivery,
    StructuredModel,
    VerificationModelCall,
    invoke_with_delivery,
    verification_model_call,
)
from anthill.diagnosis.agents.validation import bounded_issues
from anthill.diagnosis.hypothesis_verification.native_tools import (
    check_verification_batch,
    verification_native_action,
    verification_native_tools,
)
from anthill.verification.checkers.runtime import VerificationRuntime


@dataclass(frozen=True, slots=True)
class VerificationProgress:
    rounds: int
    findings: tuple[VerificationFinding, ...]
    gaps: tuple[str, ...]
    read_statuses: tuple[str, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    obligations: tuple[VerificationObligation, ...] = ()
    remaining_budget: dict[str, int] = field(default_factory=dict)
    requirements: tuple[dict[str, object], ...] = ()
    admitted_assessments: tuple[AssessmentRecord, ...] = ()
    rejected_assessments: tuple[VerificationReferenceIssue, ...] = ()
    omitted_assessments: int = 0
    agent_assessment: GoalAssessment | None = None
    investigation: InvestigationProgress | None = None
    formal_answered: bool = False
    remaining_seconds: float | None = None
    goal_analysis: GoalAnalysis | None = None
    closing_reason: str | None = None
    cognition: tuple[VerificationCognitionRecord, ...] = ()


def _compact_assessment_records(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep each premise and its basis together, with assignment metadata supplied once."""
    fields = {
        "assessment_id", "premise_id", "plan_revision", "previous_assessment_ref",
        "proposal", "direct_goal_answer", "grounding_span_refs", "argument",
    }
    return [{key: value for key, value in row.items() if key in fields} for row in rows]


class PlannerExhausted(Exception):
    """The planner has no additional proposals."""


class VerificationPlanner(Protocol):
    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationAction | VerificationTurnProposal: ...


class FakeVerificationPlanner:
    def __init__(self, plans: Iterable[VerificationTurnProposal]) -> None:
        self._plans = iter(plan.model_copy(deep=True) for plan in plans)

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationTurnProposal:
        plan = next(self._plans, None)
        if plan is None:
            raise PlannerExhausted
        return plan


class ModelVerificationPlanner:
    """Propose actions for one assignment using its exact Host-granted targets."""

    def __init__(
        self,
        model: StructuredModel,
        assignment: VerificationAssignment,
        runtime: VerificationRuntime,
        context: ContextPack,
        *,
        record: Callable[[str, dict[str, JsonValue]], None],
        evidence_delivered: Callable[[dict, tuple[dict, ...], str], None] = lambda *_: None,
        evidence_prepare: Callable[
            [dict, dict[str, dict], str, Callable[[dict], bool]], list[dict]
        ] | None = None,
        evidence_dispatch: Callable[[dict, tuple[dict, ...], str], None] = lambda *_: None,
        evidence_cleanup: Callable[[], None] = lambda: None,
        structured_retries: int = 2,
        refresh_context: Callable[[], ContextPack] | None = None,
        before_model_call: Callable[[], None] = lambda: None,
        authorize_model_call: Callable[[], None] = lambda: None,
        check_dispatch: Callable[[], None] = lambda: None,
        remaining_assignment_resources: Callable[[], dict[str, int]] | None = None,
        remaining_seconds: Callable[[], float] | None = None,
        candidate_interpretations: Callable[[], tuple[dict[str, JsonValue], ...]] = lambda: (),
        remaining_case_resources: Callable[[], dict[str, int]] = dict,
        read_targets: Callable[[], dict[str, list[dict]]] | None = None,
        reported_symptoms: tuple[ReportedSymptom, ...] = (),
        formal_requested: bool = True,
        discovery_available: bool = False,
        evidence_available: bool = True,
        request_read_available: Callable[[], bool] = lambda: False,
        preflight_reads: Callable[[tuple[VerificationAction, ...]], None] = lambda _: None,
    ) -> None:
        if structured_retries < 0:
            raise ValueError("structured_retries must be non-negative")
        self._model = model
        self._assignment = assignment
        self._runtime = runtime
        role = AgentRoleRegistry.from_package().get("diagnosis.verifier")
        self._instructions = role.instructions.rstrip()
        self._context = context
        self._refresh_context = refresh_context
        self._before_model_call = before_model_call
        self._authorize_model_call = authorize_model_call
        self._check_dispatch = check_dispatch
        self._remaining_assignment_resources = remaining_assignment_resources
        self._remaining_seconds = remaining_seconds
        self._candidate_interpretations = candidate_interpretations
        self._remaining_case_resources = remaining_case_resources
        self._read_targets = read_targets or dict
        self._constrain_reads = read_targets is not None
        self._reported_symptoms = reported_symptoms
        self._formal_requested = formal_requested
        self._discovery_available = discovery_available
        self._evidence_available = evidence_available
        self._request_read_available = request_read_available
        self._preflight_reads = preflight_reads
        self._record = record
        self._evidence_delivered = evidence_delivered
        self._evidence_prepare = evidence_prepare
        self._evidence_dispatch = evidence_dispatch
        self._evidence_cleanup = evidence_cleanup
        self._structured_retries = structured_retries
        self._exchange: list[dict] = []
        self._pending_message: dict | None = None
        self._pending_actions: deque[tuple[str, VerificationAction]] = deque()
        self._active_call: str | None = None
        self._batch_results: dict[str, dict] = {}
        self.last_invocation: str | None = None
        self.closing_reason: str | None = None

    @property
    def active_call_id(self) -> str | None:
        return self._active_call

    def note_action_result(self, result: dict) -> None:
        if self._active_call is None:
            return
        self._batch_results[self._active_call] = result
        self._active_call = None
        if not self._pending_actions:
            self.finish_batch()

    def reject_dependent_report(self) -> None:
        if any(isinstance(action, ReportVerification) for _, action in self._pending_actions):
            self.finish_batch("VERIFICATION_UPDATE_REJECTED")

    def take_pending_action(self) -> VerificationAction | None:
        if not self._pending_actions:
            return None
        self._active_call, action = self._pending_actions.popleft()
        return action

    def finish_batch(self, reason: str = "VERIFICATION_BATCH_INTERRUPTED") -> None:
        if self._pending_message is None:
            return
        message = self._pending_message
        results = [
            (call["id"], self._batch_results.get(call["id"], {
                "status": "SKIPPED", "executed": False, "code": reason,
            }))
            for call in message["tool_calls"]
        ]
        self._exchange = [
            {"role": "user", "content": "Previous verification response."},
            message, *(tool_result(call_id, result) for call_id, result in results),
        ]
        self._record("native_tool_batch", {
            "role": "diagnosis.verifier", "invocation": self.last_invocation,
            "results": [{"call_id": call_id, "status": result["status"]}
                        for call_id, result in results],
        })
        self._pending_message = None
        self._pending_actions.clear()
        self._batch_results.clear()
        self._active_call = None

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationAction:
        if (goal.case_id, goal.goal_id) != (
            self._assignment.goal.case_id, self._assignment.goal.goal_id,
        ):
            raise ValueError("Goal mismatch")
        goal = self._assignment.goal
        corrections: dict[str, str] = {}
        correction = ""
        transport_retried = False
        actual_calls = 0
        confirmed = False
        binding = {
            "case_id": goal.case_id, "goal_id": goal.goal_id,
            "assignment_ref": self._assignment.assignment_ref, "round": progress.rounds,
        }
        dispatch_tools = getattr(self._model, "propose_tools", None)
        if dispatch_tools is None:
            raise ModelCallFailed("MODEL_TOOLS_UNSUPPORTED", code="MODEL_TOOLS_UNSUPPORTED")
        try:
            def prepare() -> object:
                self._authorize_model_call()
                if self._refresh_context is not None:
                    refreshed = self._refresh_context()
                    if attempt > 1 and refreshed.skill_feedback is None:
                        refreshed = refreshed.model_copy(
                            update={"skill_feedback": self._context.skill_feedback},
                        )
                    self._context = refreshed
                payload = self._payload(goal, progress)
                payload["available_tools"] = sorted(exposed)
                if "read_network" not in exposed and "read_cli" not in exposed:
                    payload.pop("executable_read_targets", None)
                if "check_claims" in exposed or "retry_obligation" in exposed:
                    payload["verification_capabilities"] = self._capabilities()
                    payload["allowed_addresses_refs"] = sorted(goal.plan_addressable_refs)
                if progress.closing_reason:
                    payload.pop("binding_discovery", None)
                    payload.pop("allowed_operations", None)
                if correction:
                    payload["schema_feedback"] = correction
                project = getattr(self._model, "project_payload", lambda value: value)
                return [*self._exchange, {"role": "user", "content": to_json(project(payload)).decode()}]

            def project_evidence(wire: object, fits: Callable[[object], bool]) -> object:
                assert isinstance(wire, list) and self._evidence_prepare is not None
                project = getattr(self._model, "project_payload", lambda value: value)
                payload = loads(wire[-1]["content"])
                results = {
                    message["tool_call_id"]: loads(message["content"])
                    for message in wire if message["role"] == "tool"
                }

                def encode(current: dict) -> list[dict]:
                    return [
                        {**message, "content": to_json(project(results[message["tool_call_id"]])).decode()}
                        if message["role"] == "tool" else message
                        for message in wire[:-1]
                    ] + [{**wire[-1], "content": to_json(project(current)).decode()}]

                windows = self._evidence_prepare(
                    payload, results, call.call_id, lambda current: fits(encode(current)),
                )
                context = payload.get("context", {})
                access = context.get("evidence_access_options", {})
                visible = {window["receipt_id"] for window in windows if window.get("receipt_id")}
                for window in access.get("delivered_windows", []):
                    window["in_context"] = window["receipt_id"] in visible
                facts_in_context = {
                    row["evidence_id"] for row in context.get("evidence_summary", []) if row.get("fact")
                }
                for feedback in [payload, *results.values()]:
                    if normalized := (feedback.get("evidence_access_feedback") or {}).get("normalized_evidence"):
                        if normalized.get("fact"):
                            facts_in_context.add(normalized["evidence_id"])
                for row in access.get("delivered_projections", []):
                    row["in_context"] = row["evidence_id"] in facts_in_context
                return encode(payload)

            def dispatch() -> None:
                self._check_dispatch()
                self._before_model_call()
                call.precharged = True

            total = 1 if progress.closing_reason else 1 + self._structured_retries
            for attempt in range(1, total + 1):
                resources = self._assignment_resources(progress)
                if resources.get("LLM_CALL") == 1:
                    progress = replace(progress, closing_reason=progress.closing_reason or "BUDGET_EXCEEDED")
                self.closing_reason = progress.closing_reason
                tools = verification_native_tools(
                    self._assignment,
                    formal=self._formal_requested and resources.get("VERIFY_STEP") != 0,
                    discovery=self._discovery_available,
                    evidence=self._evidence_available
                    and resources.get(
                        "EVIDENCE_ACCESS",
                        int(self._remaining_assignment_resources is None),
                    )
                    > 0,
                    closing=progress.closing_reason is not None,
                    network_reads=resources.get("NETWORK_READ") != 0,
                    read_operations=self._read_targets().keys() if self._constrain_reads else None,
                    request_read=self._request_read_available(),
                    symptom_count=len(self._reported_symptoms),
                )
                exposed = exposed_tools(tools)
                correction = self._correction_text(corrections)
                call = VerificationModelCall(
                    call_id=f"llm:{uuid4().hex}", case_id=goal.case_id, goal_id=goal.goal_id,
                    assignment_ref=self._assignment.assignment_ref, round=progress.rounds,
                    attempt=attempt, prepare=prepare, on_dispatch=dispatch,
                    instructions=lambda: self._instructions,
                    correction_bytes=len(correction.encode()),
                )
                instructions = ""
                token = verification_model_call.set(call)
                def confirm(current: dict, results: tuple[dict, ...], invocation: str) -> None:
                    nonlocal confirmed
                    confirmed = True
                    self._evidence_delivered(current, results, invocation)
                    for result in results:
                        report = result.get("discovery_report")
                        if isinstance(report, dict) and "delegation_id" in report:
                            self._record("scoping_report_delivered", {
                                **binding, "invocation": invocation,
                                "delegation_id": report["delegation_id"],
                                "outcome": report.get("outcome"),
                            })

                delivery = ModelDelivery(
                    "diagnosis.verifier", call.call_id, confirm,
                    on_dispatch=self._evidence_dispatch,
                    prepare=project_evidence if self._evidence_prepare is not None else None,
                )
                try:
                    messages = []
                    if not getattr(self._model, "manages_verification_dispatch", False):
                        messages = prepare()
                        if delivery.prepare is not None:
                            messages = delivery.prepare(messages, lambda _: True)
                        instructions = call.instructions()
                        dispatch()
                        call.dispatched = True
                        delivery.dispatch(messages)
                    response = await invoke_with_delivery(
                        dispatch_tools("diagnosis.verifier", instructions, messages, tools),
                        delivery, messages,
                        managed=getattr(self._model, "manages_model_delivery", False), native=True,
                    )
                    self._exchange = []
                    calls = tool_calls(response)
                    try:
                        actions = validate_native_actions(
                            calls, exposed, lambda name, args: verification_native_action(
                                name, args, symptom_count=len(self._reported_symptoms),
                            ),
                            first_action=True, role="verification",
                            case_id=goal.case_id, capabilities=self._runtime.resolver.capabilities,
                            audit=lambda data, invocation=call.call_id: self._record(
                                "native_tool_arguments", {
                                    **binding, "invocation": invocation, **data,
                                },
                            ),
                            check_batch=self._check_batch,
                        )
                        if len(actions) == 1:
                            check_verification_batch(actions)
                    except ModelCallFailed as failure:
                        self._exchange = rejected_exchange("Previous verification action.", response, calls, failure)
                        raise
                    self._pending_message = response
                    self._pending_actions.extend(sorted(
                        ((tool["id"], action) for tool, action in zip(calls, actions, strict=True)),
                        key=lambda item: not isinstance(item[1], SubmitVerificationUpdate),
                    ))
                    action = self.take_pending_action()
                    assert action is not None
                except ModelCallFailed as failure:
                    actual_calls += int(call.dispatched)
                    if delivery.confirmed:
                        self._evidence_cleanup()
                    detail = bounded_issues(failure.detail)
                    is_schema = bool(detail) and all(
                        issue.get("stage") in {"TOOL_PROTOCOL", "TOOL_ARGUMENT_VALIDATION"} for issue in detail
                    )
                    stage = failure.stage
                    signature = _issue_signature(detail) if is_schema else None
                    retryable = (
                        all(issue.get("retryable") is True for issue in detail)
                        if is_schema else failure.retryable
                    )
                    if not retryable:
                        decision = "TERMINAL_FAILURE"
                    elif self._assignment_resources(progress).get("LLM_CALL") == 0:
                        decision = "NO_REMAINING_CALLS"
                    elif signature is not None and signature in corrections:
                        decision = "REPEATED_SCHEMA_ERROR"
                    elif attempt >= total:
                        decision = "ATTEMPT_LIMIT"
                    elif is_schema:
                        decision = "CORRECT_SCHEMA"
                    elif transport_retried:
                        decision = "TRANSPORT_LIMIT"
                    else:
                        decision = "RETRY_TRANSPORT"
                    self._record("verification_model_failure", {
                        **binding, "call_id": call.call_id, "attempt": attempt,
                        "stage": stage,
                        "code": failure.code,
                        "detail": list(detail), "signature": signature, "decision": decision,
                        "retryable": retryable,
                        "actual_calls": actual_calls, "corrections": len(corrections),
                        "precharged": call.precharged, "dispatched": call.dispatched,
                        "remaining_assignment_resources": dict(
                            self._assignment_resources(progress),
                        ),
                        "remaining_case_resources": dict(self._remaining_case_resources()),
                    })
                    if decision == "CORRECT_SCHEMA" and signature is not None:
                        corrections[signature] = "" if self._exchange else _correction_hint(detail)
                        continue
                    if decision == "RETRY_TRANSPORT":
                        transport_retried = True
                        continue
                    raise failure from None
                except (BudgetExceeded, ContractViolation, PermissionDenied, TimeoutError) as exc:
                    self._record("verification_model_failure", {
                        **binding, "call_id": call.call_id, "attempt": attempt,
                        "stage": "HOST_DISPATCH",
                        "code": "DEADLINE_REACHED" if isinstance(exc, TimeoutError) else str(exc),
                        "decision": "TERMINAL_FAILURE",
                        "actual_calls": actual_calls + int(call.dispatched),
                        "corrections": len(corrections),
                        "precharged": call.precharged, "dispatched": call.dispatched,
                        "remaining_assignment_resources": dict(
                            self._assignment_resources(progress),
                        ),
                        "remaining_case_resources": dict(self._remaining_case_resources()),
                    })
                    raise
                finally:
                    verification_model_call.reset(token)
                self._record("verification_plan", {
                    **binding, "call_id": call.call_id, "attempt": attempt,
                    "action": self._trace_action(action),
                })
                self.last_invocation = call.call_id
                return action
            raise PlannerExhausted  # pragma: no cover
        finally:
            if confirmed:
                self._evidence_cleanup()

    def _assignment_resources(self, progress: VerificationProgress) -> dict[str, int]:
        if self._remaining_assignment_resources is None:
            return progress.remaining_budget
        return self._remaining_assignment_resources()

    def _check_batch(self, actions: tuple[VerificationAction, ...]) -> None:
        check_verification_batch(actions)
        try:
            self._preflight_reads(actions)
        except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
            raise tool_failure(
                "VERIFICATION_BATCH_READ_NOT_AUTHORIZED", "tool_calls", str(exc),
                stage="TOOL_ARGUMENT_VALIDATION",
            ) from None

    def _payload(self, goal: VerificationGoal, progress: VerificationProgress) -> dict[str, object]:
        cli_only = (
            not self._formal_requested and self._assignment.observation_operations == {"READ_CLI"}
        )
        context = self._context.model_dump(
            mode="json",
            exclude_defaults=True,
            exclude={
                "case_id",
                "target_epochs",
                "remaining_budget",
                "budget_stage",
                "hypothesis_lineage",
            },
        )
        if scope := context.get("investigation_scope"):
            scope.pop("scope_id", None)
            scope.pop("revision", None)
        for hypothesis in context.get("epistemic_state", {}).get("hypotheses", ()):
            hypothesis.pop("assessment", None)
            if (cli_only and hypothesis["ref"] == goal.mechanism_subject
                    and hypothesis.get("mechanism") == goal.proposition):
                hypothesis.pop("mechanism")
        if cli_only:
            if not self._assignment.normalized_config_devices:
                constraints = context.get("task_constraints", {})
                constraints.pop("allowed_config_sections", None)
                constraints.pop("denied_config_sections", None)
            context.get("evidence_access_options", {}).pop("remaining", None)
        if graph := context.get("reasoning_graph"):
            for node in graph.get("nodes", ()):
                if node["kind"] == "hypothesis":
                    node.pop("status", None)
                    for field in ("assessment", "evidence_assessment", "rationale", "investigation_priority"):
                        node["payload"].pop(field, None)
        own_findings = {row.finding_id for row in progress.findings}
        if own_findings and (summaries := context.get("finding_summary")):
            context["finding_summary"] = [
                row for row in summaries if row["finding"]["finding_id"] not in own_findings
            ]
            payload_claims = {
                row["finding"]["finding_id"]: row["claim"]
                for row in summaries if row["finding"]["finding_id"] in own_findings
            }
        else:
            payload_claims = {}
        goal_view = goal.model_dump(mode="json", exclude={
            "case_id", "goal_id", "diagnosis_revision", "scope_revision",
            "mechanism_subject", "mechanism_revision", "mechanism_statement",
            "requested_scope_ref", "evaluation_context_ref", "question",
        })
        if goal.question != goal.proposition:
            goal_view["investigation_focus"] = goal.question
        if cli_only and goal.route_input_evidence_ref is None:
            goal_view.pop("route_input_evidence_ref", None)
        context.pop("diagnosis_goal", None)
        goal_material = context.get("evidence_access_options", {}).get("goal_material_access", {})
        visible_evidence = {row["evidence_id"] for row in context.get("evidence_summary", ())}
        goal_view["evidence_refs"] = [
            ref for ref in goal.evidence_refs if ref in goal_material or ref in visible_evidence
        ]
        payload: dict[str, object] = {
            "goal": {**goal_view, "proposition": goal.proposition},
            "reported_symptoms": [
                {
                    "description": row.description,
                    **({"object_hints": list(row.object_hints)} if row.object_hints else {}),
                    **({"index": i} if len(self._reported_symptoms) > 1 else {}),
                }
                for i, row in enumerate(self._reported_symptoms)
            ],
            "allowed_operations": sorted(self._assignment.allowed_operations),
            "executable_read_targets": self._read_targets(),
            "investigation_mode": "FORMAL" if self._formal_requested else "OPEN",
            "execution_phase": "CLOSING" if progress.closing_reason else "INVESTIGATION",
            "action_contract": (
                "An overall assessment needs judgment, rationale and basis_refs. "
                "Submit incremental updates as needed, then call report."
                if not self._formal_requested
                else (
                    "Formal completion requires discharged obligations. Use report for "
                    "outstanding work."
                )
            ),
            "allow_decisive_claims": self._assignment.allow_decisive_claims,
            "exact_targets": [
                target.model_dump(mode="json", exclude_none=True)
                for target in self._assignment.granted_scope.targets
            ],
            "context": compact_model_context(context),
            "progress": replace(
                progress,
                remaining_budget=self._assignment_resources(progress),
                remaining_seconds=(
                    progress.remaining_seconds
                    if self._remaining_seconds is None
                    else self._remaining_seconds()
                ),
            ),
        }
        candidates = self._candidate_interpretations()
        if candidates or not cli_only:
            payload["candidate_interpretations"] = candidates
        if not cli_only:
            payload["remaining_case_resources"] = self._remaining_case_resources()
        progress_view = to_jsonable_python(payload["progress"])
        if cli_only:
            for field in ("obligations", "requirements", "formal_answered", "goal_analysis"):
                if not progress_view.get(field):
                    progress_view.pop(field, None)
            aggregate = progress_view.get("agent_assessment") or {}
            if aggregate.get("statement") == goal.proposition:
                aggregate.pop("statement")
            for field in ("case_id", "goal_id", "assignment_ref", "diagnosis_revision",
                          "scope_revision", "authority"):
                aggregate.pop(field, None)
        progress_view["admitted_assessments"] = _compact_assessment_records(
            [
                row.model_dump(mode="json", exclude_defaults=True)
                | {"direct_goal_answer": row.direct_goal_answer}
                for row in progress.admitted_assessments
            ],
        )
        payload["progress"] = progress_view
        if progress.cognition:
            progress_view["cognition"] = [
                row.model_dump(mode="json", exclude_defaults=True, exclude={"assignment_ref", "field_basis_refs"})
                for row in progress.cognition
            ]
        if progress.closing_reason:
            payload["closing_reason"] = progress.closing_reason
            payload["action_contract"] = (
                "Use delivered evidence to submit or correct an assessment and explicitly report. "
                "Use both tools in one response. Report can select the sole overall assessment."
            )
        if payload_claims:
            payload["progress_finding_claims"] = payload_claims
        if discovery := policy_binding_discovery(self._assignment):
            payload["binding_discovery"] = {
                token: option.claim_target for token, option in discovery.items()
            }
        return payload

    def _trace_action(self, action: VerificationAction) -> dict[str, JsonValue]:
        projection: dict[str, JsonValue] = {"kind": action.kind}
        if isinstance(action, InspectEvidenceAction):
            # Omit request coordinates, selectors and evidence access material.
            projection["operation"] = action.request.operation
            return projection
        # Model-supplied text can quote delivered material. Keep a bounded fingerprint.
        projection["parameters_sha256"] = sha256(action.model_dump_json().encode()).hexdigest()
        if isinstance(action, (EvaluateAction, SubmitVerificationUpdate)):
            projection.update(claims=len(action.claims), assessments=len(action.assessments))
        elif isinstance(action, ReadNetworkAction):
            if action.request.operation in self._assignment.observation_operations:
                projection["operation"] = action.request.operation
        elif isinstance(action, RetryObligationAction):
            projection["obligations"] = len(action.obligation_refs)
        return projection

    @staticmethod
    def _correction_text(corrections: dict[str, str]) -> str:
        if not corrections:
            return ""
        return "\n".join(filter(None, corrections.values()))

    def _capabilities(self) -> list[dict[str, object]]:
        installed = self._runtime.checker_ids
        available = self._runtime.resolver.capabilities.operations
        approved = self._assignment.allowed_operations
        capabilities = []
        for spec in self._runtime.resolver.predicates.specifications:
            operations = set(spec.acquisition_operations) & available
            if spec.checker_id not in installed or not operations.intersection(approved):
                continue
            model = spec.semantic_model
            profiles = [
                profile for profile in self._runtime.profiles.all_profiles()
                if model is not None and model.accepts(profile) and profile.platform_versions
            ]
            capabilities.append({
                "predicate": spec.name.value,
                "object_type": spec.subject_type.value,
                "args": spec.args_model.model_json_schema(),
                "identity": self._runtime.resolver.predicates.identity_schema(spec.subject_type),
                "checker_id": spec.checker_id,
                "proof_scope": spec.proof_scope,
                "authorized_operations": sorted(operations & approved),
                "semantic_scope": None if model is None else {
                    "model_version": model.model_version,
                    "afi_safi": sorted(model.afi_safi),
                    "stages": sorted(model.stages),
                    "features": sorted(model.supported_features),
                    "approved_profiles": [
                        {
                            "profile_id": item.profile_id,
                            "platform": item.platform,
                            "platform_versions": item.platform_versions,
                            "config_views": sorted(item.parser.config_views),
                        }
                        for item in profiles
                    ],
                    "confirmation": "AWAITING_ATTESTATION" if profiles else "NO_APPROVED_PROFILE",
                },
            })
        return capabilities


def _issue_signature(issues: tuple[dict[str, JsonValue], ...]) -> str:
    # Constraint codes carry semantic identity. Messages are guidance, never identity.
    identities = sorted({
        tuple(str(issue.get(key, ""))[:160] for key in ("field_path", "error_type", "constraint"))
        for issue in issues
    })
    return sha256(repr(identities).encode()).hexdigest()


def _correction_hint(issues: tuple[dict[str, JsonValue], ...]) -> str:
    return "The previous function call was rejected.\n" + "\n".join(
        f"- {issue.get('field_path', '$')} ({issue.get('constraint', 'schema')}): "
        f"{issue.get('message', 'Follow the declared action schema.')}"
        for issue in issues
    )[:1600]
