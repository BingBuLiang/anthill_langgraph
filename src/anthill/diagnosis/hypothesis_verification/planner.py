"""Verification planning interface and deterministic fake."""

from collections import Counter, deque
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
from json import loads
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue
from pydantic_core import to_json

from anthill.case.references import ReferenceIssue
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.case import ReportedSymptom
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.goals import (
    MAX_REPORT_RATIONALE_LENGTH,
    InspectEvidenceAction,
    InvestigationProgress,
    ReadNetworkAction,
    ReportVerification,
    VerificationAction,
    VerificationAssignment,
    VerificationGoal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    project_workbench,
    suppress_delivered_fact_duplicates,
    exposed_tools,
    error_result,
    tool_calls,
    tool_failure,
    tool_result,
    validate_native_actions,
)
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    ModelDelivery,
    NativeHistoryBatch,
    ReadOnlyHistoryProof,
    StructuredModel,
    VerificationModelCall,
    invoke_with_delivery,
    verification_model_call,
)
from anthill.diagnosis.agents.validation import bounded_issues
from anthill.network.capabilities import CapabilityRegistry
from anthill.diagnosis.hypothesis_verification.native_tools import (
    check_verification_batch,
    verification_native_action,
    verification_native_tools,
)


@dataclass(frozen=True, slots=True)
class VerificationProgress:
    rounds: int
    gaps: tuple[str, ...]
    read_statuses: tuple[str, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    remaining_budget: dict[str, int] = field(default_factory=dict)
    investigation: InvestigationProgress | None = None
    remaining_seconds: float | None = None
    closing_reason: str | None = None


class PlannerExhausted(Exception):
    """The planner has no additional proposals."""


class VerificationPlanner(Protocol):
    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationAction | VerificationReport: ...


class ModelVerificationPlanner:
    """Propose actions for one assignment using its exact Host-granted targets."""

    def __init__(
        self,
        model: StructuredModel,
        assignment: VerificationAssignment,
        context: ContextPack,
        *,
        record: Callable[[str, dict[str, JsonValue]], None],
        capabilities: CapabilityRegistry | None = None,
        evidence_delivered: Callable[[dict, tuple[dict, ...], str], None] = lambda *_: None,
        evidence_prepare: Callable[
            [dict, dict[str, dict], str, Callable[[dict], bool]], list[dict]
        ] | None = None,
        evidence_dispatch: Callable[[dict, tuple[dict, ...], str], None] = lambda *_: None,
        evidence_release: Callable[[], None] | None = None,
        evidence_cleanup: Callable[[], None] = lambda: None,
        structured_retries: int = 2,
        refresh_context: Callable[[], ContextPack] | None = None,
        before_model_call: Callable[[], None] = lambda: None,
        authorize_model_call: Callable[[], None] = lambda: None,
        check_dispatch: Callable[[], None] = lambda: None,
        annotate_wire: Callable[[dict, tuple[dict, ...]], None] | None = None,
        authorize_wire_material: Callable[[dict, tuple[dict, ...]], None] | None = None,
        remaining_assignment_resources: Callable[[], dict[str, int]] | None = None,
        remaining_seconds: Callable[[], float] | None = None,
        remaining_case_resources: Callable[[], dict[str, int]] = dict,
        read_targets: Callable[[], dict[str, list[dict]]] | None = None,
        reported_symptoms: tuple[ReportedSymptom, ...] = (),
        discovery_available: bool = False,
        evidence_available: bool = True,
        raw_text_available: Callable[[], bool] = lambda: True,
        scope_expansion_available: Callable[[], bool] = lambda: False,
        investigation_targets: Callable[[], tuple] | None = None,
        preflight_reads: Callable[[VerificationAction, bool], None] = lambda *_: None,
        prepare_closing_report: Callable[[ReportVerification, int], VerificationReport] | None = None,
        bind_history: Callable[[dict, tuple[dict, ...]], Callable[[], None]] | None = None,
        require_private_history: bool = False,
        readonly_history_proofs: bool = False,
        detached_feedback: Callable[[str], dict | None] = lambda _: None,
    ) -> None:
        if structured_retries < 0:
            raise ValueError("structured_retries must be non-negative")
        self._model = model
        self._assignment = assignment
        self._read_capabilities = capabilities
        role = AgentRoleRegistry.from_package().get("diagnosis.verifier")
        self._instructions = role.instructions.rstrip()
        self._context = context
        self._refresh_context = refresh_context
        self._before_model_call = before_model_call
        self._authorize_model_call = authorize_model_call
        self._check_dispatch = check_dispatch
        self._annotate_wire = annotate_wire
        self._authorize_wire_material = authorize_wire_material
        self._remaining_assignment_resources = remaining_assignment_resources
        self._remaining_seconds = remaining_seconds
        self._remaining_case_resources = remaining_case_resources
        self._read_targets = read_targets or dict
        self._constrain_reads = read_targets is not None
        self._reported_symptoms = reported_symptoms
        self._discovery_available = discovery_available
        self._evidence_available = evidence_available
        self._raw_text_available = raw_text_available
        self._readonly_history_proofs = readonly_history_proofs
        self._scope_expansion_available = scope_expansion_available
        self._investigation_targets = investigation_targets or (lambda: self._assignment.granted_scope.targets)
        self._preflight_reads = preflight_reads
        self._prepare_closing_report = prepare_closing_report
        self._record = record
        self._evidence_delivered = evidence_delivered
        self._evidence_prepare = evidence_prepare
        self._evidence_dispatch = evidence_dispatch
        self._evidence_release = evidence_release
        self._evidence_cleanup = evidence_cleanup
        self._structured_retries = structured_retries
        self._actor = assignment.assignment_ref
        self._archive = getattr(model, "grouped_interaction_archive", lambda *_: None)(
            "diagnosis.verifier", self._actor,
        )
        self._require_private_history = require_private_history
        self._bind_history = bind_history
        self._detached_feedback = detached_feedback
        self._archive_failure: ModelCallFailed | None = None
        self._history: list[NativeHistoryBatch] = []
        self._dependencies: dict[str, dict[tuple[str, str], Callable[[], None]]] = {}
        self._current: tuple[dict, ...] = ()
        self._current_invocation: str | None = None
        self._pending_message: dict | None = None
        self._pending_invocation: str | None = None
        self._terminal_call: tuple[str, str] | None = None
        self._pending_actions: deque[tuple[str, VerificationAction]] = deque()
        self._active_call: str | None = None
        self._batch_results: dict[str, dict] = {}
        self.last_invocation: str | None = None
        self.closing_reason: str | None = None

    @property
    def active_call_id(self) -> str | None:
        return self._active_call

    def _archive_frame(self, kind: str, invocation: str, payload: dict, **extra) -> dict:
        binding = {"invocation": invocation, "role": "diagnosis.verifier", "actor": self._actor, **extra}
        if self._archive is None and not self._require_private_history:
            return {}
        record = (self._archive.append(kind, binding, payload) if self._archive is not None
                  else {"status": "UNAVAILABLE"})
        self._record("verification_interaction_" + kind, {**binding, "record": record})
        if record["status"] not in {"SAVED", "SAVED_WITH_OMISSION"}:
            raise self._fail_archive()
        return record

    def _fail_archive(self) -> ModelCallFailed:
        if self._archive_failure is None:
            self._archive_failure = ModelCallFailed(
                "VERIFICATION_INTERACTION_ARCHIVE_FAILED", code="VERIFICATION_INTERACTION_ARCHIVE_FAILED",
                stage="HOST_EXECUTION",
            )
        return self._archive_failure

    @property
    def interaction_archive_failed(self) -> bool:
        return self._archive_failure is not None

    def _record_outcome(
        self, invocation: str, call_id: str, result: dict, *, detached: dict | None = None,
    ) -> None:
        message = tool_result(call_id, result)
        if detached is not None:
            message["detached_feedback"] = detached
        try:
            self._archive_frame("tool_outcome", invocation, message, tool_call_id=call_id)
        except ModelCallFailed:
            # The business action has already happened. Do not erase its normal
            # journal entry; the worker stops before another action or dispatch.
            pass

    def note_action_result(self, result: dict) -> None:
        if self._active_call is None:
            return
        assert self._pending_invocation is not None
        self._batch_results[self._active_call] = result
        if result["status"] == "STOPPED":
            self._terminal_call = self._pending_invocation, self._active_call
        else:
            self._record_outcome(
                self._pending_invocation, self._active_call, result,
                detached=self._detached_feedback(self._active_call),
            )
        self._active_call = None
        if not self._pending_actions:
            self.finish_batch()

    def note_report_settlement(self, report: VerificationReport | None) -> None:
        if self._terminal_call is None:
            return
        invocation, call_id = self._terminal_call
        self._terminal_call = None
        result = (
            {"status": "COMMITTED", "executed": True, "report": report.model_dump(mode="json")}
            if report is not None else {"status": "INTERRUPTED", "committed": False}
        )
        self._record_outcome(invocation, call_id, result)
        self._current, self._current_invocation = (), None

    def reject_dependent_report(self) -> None:
        if any(isinstance(action, ReportVerification) for _, action in self._pending_actions):
            self.finish_batch("VERIFICATION_UPDATE_REJECTED")

    def take_pending_action(self) -> VerificationAction | None:
        if not self._pending_actions or self.interaction_archive_failed:
            return None
        self._active_call, action = self._pending_actions.popleft()
        return action

    def finish_batch(self, reason: str = "VERIFICATION_BATCH_INTERRUPTED") -> None:
        if self._pending_message is None:
            return
        message, invocation = self._pending_message, self._pending_invocation
        assert invocation is not None
        try:
            calls = tool_calls(message)
        except ModelCallFailed as failure:
            # Keep the original in the archive. A malformed provider envelope
            # cannot participate in an SDK-native assistant/tool pair.
            self._record("verification_interaction_unpairable", {
                "assignment_ref": self._actor, "invocation": invocation, "code": failure.code,
            })
            calls = []
        results = []
        for call in calls:
            call_id = call["id"]
            if call_id not in self._batch_results:
                result = {"status": "SKIPPED", "executed": False, "code": reason}
                self._record_outcome(invocation, call_id, result)
            else:
                result = self._batch_results[call_id]
            results.append((call_id, result))
        self._current = (message, *(tool_result(cid, result) for cid, result in results)) if results else ()
        self._current_invocation = invocation if results else None
        self._record("native_tool_batch", {
            "role": "diagnosis.verifier", "invocation": invocation, "assignment_ref": self._actor,
            "results": [{"call_id": call_id, "status": result["status"]}
                        for call_id, result in results],
        })
        self._pending_message = None
        self._pending_invocation = None
        self._pending_actions.clear()
        self._batch_results.clear()
        self._active_call = None

    @staticmethod
    def _verify_dependencies(dependencies: dict[tuple[str, str], Callable[[], None]]) -> None:
        for check in dependencies.values():
            check()

    def _history_proof(
        self, dependencies: dict[tuple[str, str], Callable[[], None]], *, raw_text_available: bool,
    ) -> Callable[[], None]:
        # A plain binder may be stateful; only coalesce explicitly read-only Host
        # proofs. Raw-capable assignments retain their existing check path.
        if self._readonly_history_proofs and not raw_text_available:
            return ReadOnlyHistoryProof(tuple(dependencies.values()))
        return lambda: self._verify_dependencies(dependencies)

    def _reject_response(self, failure: ModelCallFailed, rejected: dict[str, dict]) -> None:
        assert self._pending_message is not None and self._pending_invocation is not None
        raw_calls = self._pending_message.get("tool_calls")
        calls = [row for row in raw_calls if isinstance(row, dict)] if isinstance(raw_calls, list) else []
        # Even an invalid provider batch can have uniquely identified calls.
        # Never attach a result to a missing/ambiguous ID or replay that batch.
        ids = Counter(row["id"] for row in calls if isinstance(row.get("id"), str) and row["id"].strip())
        for call in calls:
            call_id = call.get("id")
            if not isinstance(call_id, str) or ids[call_id] != 1 or call_id in self._batch_results:
                continue
            function = call.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            result = rejected.get(call_id) or error_result(failure, tool=name if isinstance(name, str) else None)
            result["executed"] = False
            self._batch_results[call_id] = result
            self._record_outcome(self._pending_invocation, call_id, result)

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationAction | VerificationReport:
        if self._archive_failure is not None:
            raise self._archive_failure
        if self._require_private_history and self._archive is None:
            self._record("verification_interaction_archive_unavailable", {"assignment_ref": self._actor})
            raise self._fail_archive()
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
                if "observe" not in exposed:
                    payload.pop("executable_read_targets", None)
                elif "READ_CLI" in payload["executable_read_targets"]:
                    rows = payload["executable_read_targets"]["READ_CLI"]
                    if any("replay_projection" in row for row in rows):
                        payload["cli_read_examples"] = (
                            "Static replay: choose an exact authorized device and command. "
                            "NORMALIZED_FACTS_POSSIBLE can produce citable facts; "
                            "STRUCTURE_ONLY_POSSIBLE supplies navigation, not direct facts; "
                            "ARCHIVE_ONLY provides a capture locator, not a direct fact; "
                            "UNATTESTED_PLATFORM means the parser status is unverified. "
                            "Raw access remains subject to the assignment policy. "
                            "If relevant, observe a prior_sealed_capture to request its recorded facts "
                            "under your own assignment. Reuse is not an independent measurement. "
                            "Cite only material actually delivered to you, not these labels."
                        )
                    else:
                        payload["cli_read_examples"] = (
                            "Listed CLI commands are examples. You may choose other work within your "
                            "Assignment's read-only scope. Each command is checked when submitted."
                        )
                if "observe" not in exposed:
                    for capability in payload["context"].get("available_capabilities", ()):
                        capability.pop("parameters", None)
                if progress.closing_reason:
                    payload.pop("binding_discovery", None)
                    payload.pop("allowed_operations", None)
                if correction:
                    payload["schema_feedback"] = correction
                project = getattr(self._model, "project_payload", lambda value: value)
                return [*deepcopy(previous), {"role": "user", "content": to_json(project(payload)).decode()}]

            def project_evidence(wire: object, fits: Callable[[object], bool]) -> object:
                assert isinstance(wire, list) and self._evidence_prepare is not None
                project = getattr(self._model, "project_payload", lambda value: value)
                payload = loads(wire[-1]["content"])
                current_wires = delivery.current_wire_results(wire)
                results = {row["tool_call_id"]: loads(row["content"]) for row in current_wires}

                def encode(current: dict) -> list[dict]:
                    messages = list(wire)
                    for i, row in enumerate(current_wires, len(wire) - len(current_wires) - 1):
                        messages[i] = {**row, "content": to_json(project(results[row["tool_call_id"]])).decode()}
                    messages[-1] = {**wire[-1], "content": to_json(project(current)).decode()}
                    return messages

                windows = self._evidence_prepare(
                    payload, results, call.call_id, lambda current: fits(encode(current)),
                )
                context = suppress_delivered_fact_duplicates(
                    payload.get("context", {}),
                    *(result.get("evidence_access_feedback") for result in (payload, *results.values())),
                )
                payload["context"] = context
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

            total = 1 + (min(self._structured_retries, 1) if progress.closing_reason
                         else self._structured_retries)
            for attempt in range(1, total + 1):
                resources = self._assignment_resources(progress)
                if resources.get("LLM_CALL") == 1:
                    progress = replace(progress, closing_reason=progress.closing_reason or "BUDGET_EXCEEDED")
                self.closing_reason = progress.closing_reason
                raw_text_available = self._raw_text_available()
                tools = verification_native_tools(
                    self._assignment,
                    discovery=self._discovery_available,
                    evidence=self._evidence_available
                    and resources.get(
                        "EVIDENCE_ACCESS",
                        int(self._remaining_assignment_resources is None),
                    )
                    > 0,
                    closing=progress.closing_reason is not None,
                    raw_text_available=raw_text_available,
                    network_reads=resources.get("NETWORK_READ") != 0,
                    read_operations=self._read_targets().keys() if self._constrain_reads else None,
                    scope_expansion=self._scope_expansion_available(),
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
                previous = self._current
                previous_invocation = self._current_invocation
                previous_dependencies = dict(self._dependencies[previous_invocation]) if previous_invocation else {}
                if previous and previous_invocation and self._bind_history is not None:
                    previous_dependencies["outcome", previous_invocation] = self._bind_history(
                        {"history_assistant": previous[0]},
                        tuple(loads(row["content"]) for row in previous[1:]),
                    )
                sent_current: tuple[dict, ...] = ()
                response_dependencies: dict[tuple[str, str], Callable[[], None]] = {}

                def on_sent(actual: Sequence[dict]) -> None:
                    nonlocal sent_current
                    current, results = delivery.current_material(actual)
                    wire_results = delivery.current_wire_results(actual)
                    response_dependencies.clear()
                    for old in delivery.sent_history(actual):
                        response_dependencies.update(self._dependencies[old.invocation])
                    if wire_results and previous_invocation:
                        sent_current = tuple(deepcopy(actual[-len(wire_results) - 2:-1]))
                        self._archive_frame(
                            "tools_sent", previous_invocation, {"messages": list(wire_results)},
                            sent_invocation=delivery.invocation,
                        )
                        response_dependencies.update(previous_dependencies)
                    if self._bind_history is not None:
                        response_dependencies["input", delivery.invocation] = self._bind_history(current, results)

                def on_response(message: dict) -> None:
                    public = {key: value for key, value in message.items()
                              if key in {"role", "content", "tool_calls", "refusal", "name"}}
                    saved = self._archive_frame("assistant_received", delivery.invocation, public, round=progress.rounds)
                    self._pending_message = {key: value for key, value in public.items()
                                             if key not in saved.get("omitted_fields", ())}
                    self._pending_invocation = delivery.invocation
                    self._dependencies[delivery.invocation] = dict(response_dependencies)

                def confirm(current: dict, results: tuple[dict, ...], invocation: str) -> None:
                    nonlocal confirmed
                    confirmed = True
                    self._evidence_delivered(current, results, invocation)
                    if previous and previous_invocation:
                        frames = sent_current or previous
                        dependencies = dict(previous_dependencies)
                        if sent_current and self._bind_history is not None:
                            dependencies["delivery", previous_invocation] = self._bind_history(
                                {"history_assistant": frames[0]}, tuple(loads(row["content"]) for row in frames[1:]),
                            )
                        self._dependencies[previous_invocation] = dependencies
                        self._history.append(NativeHistoryBatch(
                            previous_invocation, frames,
                            self._history_proof(dependencies, raw_text_available=raw_text_available),
                            actor=self._actor,
                        ))
                        self._current, self._current_invocation = (), None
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
                    on_release=self._evidence_release,
                    prepare=project_evidence if self._evidence_prepare is not None else None,
                    authorize_wire=self._check_dispatch, annotate=self._annotate_wire,
                    validate_material=self._authorize_wire_material,
                    actor=self._actor, history=tuple(self._history),
                    current_tool_ids=tuple(row["tool_call_id"] for row in previous[1:]),
                    authorize_current=self._history_proof(
                        previous_dependencies, raw_text_available=raw_text_available,
                    ),
                    on_response=on_response, on_sent=on_sent,
                )
                token = verification_model_call.set(call)
                rejected: dict[str, dict] = {}
                try:
                    admitted_report = None
                    messages = []
                    if not getattr(self._model, "manages_verification_dispatch", False):
                        messages = delivery.prepare_native_current(prepare())
                        if delivery.prepare is not None:
                            messages = delivery.prepare(messages, lambda _: True)
                        instructions = call.instructions()
                        messages = delivery.render(messages)
                        delivery.check_wire_authority(messages)
                        delivery.record_wire(messages)
                        dispatch()
                        call.dispatched = True
                        delivery.dispatch(messages)
                    response = await invoke_with_delivery(
                        dispatch_tools("diagnosis.verifier", instructions, messages, tools),
                        delivery, messages,
                        managed=getattr(self._model, "manages_model_delivery", False), native=True,
                    )
                    calls = tool_calls(response)
                    observes = any(row["function"]["name"] == "observe" for row in calls)
                    actions = validate_native_actions(
                        calls, exposed,
                        lambda name, arguments: verification_native_action(
                            name, arguments, raw_text_available=raw_text_available,
                        ),
                        first_action=True, role="verification",
                        case_id=goal.case_id, capabilities=self._read_capabilities,
                        audit=lambda data, invocation=call.call_id: self._record(
                            "native_tool_arguments", {
                                **binding, "invocation": invocation, **data,
                            },
                        ),
                        check_batch=check_verification_batch,
                        rejected=rejected,
                        preflight=lambda item: self._check_batch_item(item, observes),
                    )
                    if len(actions) == 1:
                        check_verification_batch(actions)
                    if progress.closing_reason and self._prepare_closing_report:
                        if len(actions) != 1:
                            raise tool_failure(
                                "INVALID_VERIFICATION_BATCH", "tool_calls", "Submit report alone.",
                            )
                        [submission] = actions
                        assert isinstance(submission, ReportVerification)
                        self.last_invocation = call.call_id
                        self._active_call = calls[0]["id"]
                        try:
                            admitted_report = self._prepare_closing_report(
                                submission, progress.rounds,
                            )
                        except ReferenceIssue as issue:
                            raise ModelCallFailed(
                                issue.code, code=issue.code, stage="HOST_ADMISSION",
                                retryable=True, detail=({
                                    **issue.feedback(), "stage": "HOST_ADMISSION",
                                    "error_type": issue.code, "constraint": issue.code,
                                    "message": issue.guidance, "retryable": True,
                                },),
                            ) from None
                        finally:
                            self._active_call = None
                    self._batch_results.update(rejected)
                    for rejected_id, result in rejected.items():
                        self._record_outcome(call.call_id, rejected_id, result)
                    if self._archive_failure is not None:
                        self.finish_batch(self._archive_failure.code)
                        raise self._archive_failure
                    self._pending_actions.extend(sorted(
                        ((tool["id"], action) for tool, action in zip(calls, actions, strict=True)
                         if action is not None),
                        key=lambda item: not isinstance(item[1], SubmitClaims),
                    ))
                    action = self.take_pending_action()
                    assert action is not None
                except ModelCallFailed as failure:
                    if self._pending_invocation == call.call_id:
                        if self._archive_failure is None and delivery.confirmed:
                            self._reject_response(failure, rejected)
                        self.finish_batch("VERIFICATION_RESPONSE_NOT_CONFIRMED")
                    if self._archive_failure is not None:
                        failure = self._archive_failure
                    actual_calls += int(call.dispatched)
                    if delivery.confirmed:
                        self._evidence_cleanup()
                    detail = bounded_issues(failure.detail)
                    is_schema = bool(detail) and all(
                        issue.get("stage") in {"TOOL_PROTOCOL", "TOOL_ARGUMENT_VALIDATION"} for issue in detail
                    )
                    stage = failure.stage
                    is_admission = stage == "HOST_ADMISSION" and failure.retryable
                    correctable = is_schema or is_admission
                    signature = _issue_signature(detail) if correctable else None
                    retryable = (
                        all(issue.get("retryable") is True for issue in detail)
                        if correctable else failure.retryable
                    )
                    remaining_calls = self._assignment_resources(progress).get("LLM_CALL")
                    closing_correction = (
                        progress.closing_reason is not None and delivery.confirmed
                        and remaining_calls is not None and remaining_calls > 0
                        and correctable
                    )
                    if not retryable:
                        decision = "TERMINAL_FAILURE"
                    elif remaining_calls == 0:
                        decision = "NO_REMAINING_CALLS"
                    elif signature is not None and signature in corrections:
                        decision = "REPEATED_SCHEMA_ERROR"
                    elif attempt >= total or (progress.closing_reason and not closing_correction):
                        decision = "ATTEMPT_LIMIT"
                    elif is_schema:
                        decision = "CORRECT_SCHEMA"
                    elif is_admission:
                        decision = "CORRECT_ADMISSION"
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
                    if decision in {"CORRECT_SCHEMA", "CORRECT_ADMISSION"} and signature is not None:
                        if closing_correction:
                            corrections[signature] = (
                                "Resubmit report once. Only report is available. "
                                "For reference corrections, choose applicable references already "
                                "delivered to this assignment. " + _correction_hint(detail)
                            )
                        else:
                            corrections[signature] = "" if self._current else _correction_hint(detail)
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
                self._record("verification_action_proposed", {
                    **binding, "call_id": call.call_id, "attempt": attempt,
                    "action": self._trace_action(action),
                })
                self.last_invocation = call.call_id
                return admitted_report or action
            raise PlannerExhausted  # pragma: no cover
        finally:
            if confirmed:
                self._evidence_cleanup()

    def _assignment_resources(self, progress: VerificationProgress) -> dict[str, int]:
        if self._remaining_assignment_resources is None:
            return progress.remaining_budget
        return self._remaining_assignment_resources()

    def _check_batch_item(self, action: VerificationAction, observes: bool) -> None:
        try:
            self._preflight_reads(action, observes)
        except ReferenceIssue as issue:
            raise tool_failure(
                issue.code, issue.field, issue.guidance, stage="HOST_ADMISSION",
            ) from None
        except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
            raise tool_failure(
                "VERIFICATION_BATCH_READ_NOT_AUTHORIZED", "tool_calls", str(exc),
                stage="TOOL_ARGUMENT_VALIDATION",
            ) from None

    def _payload(self, goal: VerificationGoal, progress: VerificationProgress) -> dict[str, object]:
        cli_only = (
            self._assignment.observation_operations == {"READ_CLI"}
        )
        context = self._context.model_dump(
            mode="json",
            exclude_defaults=True,
            exclude={
                "case_id",
                "target_epochs",
                "remaining_budget",
                "budget_stage",
                "evidence_lineage",
                "epistemic_state",
            },
        )
        if scope := context.get("investigation_scope"):
            scope.pop("scope_id", None)
            scope.pop("revision", None)
        bindings = [
            {"kind": "hypothesis", "ref": target.hypothesis.ref,
             "version_ref": f"{target.hypothesis.ref}@{target.hypothesis.version}",
             "version": target.mechanism_version, "snapshot_version": target.hypothesis.version,
             "mechanism": target.mechanism, "fault_targets": list(target.fault_targets)}
            for target in goal.target_bindings
        ]
        if bindings or context.get("cognition_graph") is not None:
            graph = context.setdefault("cognition_graph", {"nodes": [], "relations": []})
            # Only the accepted target bindings describe candidates. Keep graph
            # Claims and their attributed evidence, not GDA's aggregate judgment.
            graph["nodes"] = [row for row in graph["nodes"] if row["kind"] != "hypothesis"] + bindings
        if cli_only:
            if not self._assignment.normalized_config_devices:
                constraints = context.get("task_constraints", {})
                constraints.pop("allowed_config_sections", None)
                constraints.pop("denied_config_sections", None)
            context.get("evidence_access_options", {}).pop("remaining", None)
        goal_view = goal.model_dump(mode="json", exclude={
            "case_id", "goal_id", "diagnosis_revision", "scope_revision",
            "mechanism_subject", "mechanism_revision", "mechanism_statement", "hypothesis_bindings", "target_bindings",
            "requested_scope_ref", "question", "hypothesis_refs",
        })
        if bindings:
            goal_view["hypothesis_refs"] = [row["version_ref"] for row in bindings]
        if goal.question != goal.proposition:
            goal_view["question"] = goal.question
        context.pop("diagnosis_goal", None)
        goal_material = context.get("evidence_access_options", {}).get("goal_material_access", {})
        visible_evidence = {row["evidence_id"] for row in context.get("evidence_summary", ())}
        goal_view["reference_cues"] = context.get("evidence_access_options", {}).pop(
            "reference_cues", [],
        )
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
            "allowed_operations": sorted(self._assignment.observation_operations),
            "executable_read_targets": self._read_targets(),
            "execution_phase": "CLOSING" if progress.closing_reason else "INVESTIGATION",
            "exact_targets": [
                target.model_dump(mode="json", exclude_none=True)
                for target in self._investigation_targets()
            ],
            "context": project_workbench(context),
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
        if not cli_only:
            payload["remaining_case_resources"] = self._remaining_case_resources()
        if progress.closing_reason:
            payload["closing_reason"] = progress.closing_reason
            payload["action_contract"] = (
                "Use report with the available evidence and unresolved conditions. "
                f"Keep rationale within {MAX_REPORT_RATIONALE_LENGTH} characters. "
                "For archived text, cite evidence_ref or receipt_ref from delivered_windows. "
                "Raw capture IDs in evidence_catalog only locate archived material. "
                "Use UNDETERMINED when the evidence supports no reliable directional judgment."
            )
        return payload

    def _trace_action(self, action: VerificationAction) -> dict[str, JsonValue]:
        projection: dict[str, JsonValue] = {"kind": action.kind}
        if isinstance(action, InspectEvidenceAction):
            # Omit request coordinates, selectors and evidence access material.
            projection["operation"] = action.request.operation
            return projection
        # Model-supplied text can quote delivered material. Keep a bounded fingerprint.
        projection["parameters_sha256"] = sha256(action.model_dump_json().encode()).hexdigest()
        if isinstance(action, ReadNetworkAction):
            if action.request.operation in self._assignment.observation_operations:
                projection["operation"] = action.request.operation
        return projection

    @staticmethod
    def _correction_text(corrections: dict[str, str]) -> str:
        if not corrections:
            return ""
        return "\n".join(filter(None, corrections.values()))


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
