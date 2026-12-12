"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from asyncio import CancelledError
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import partial
from hashlib import sha256
from typing import Protocol

from pydantic import JsonValue, ValidationError

from anthill.case.orchestration.cognition import (
    CognitionUpdate, commit_cognition, note_cognition_delivery,
)
from anthill.case.orchestration.action_executor import DiagnosisActionExecutor
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
)
from anthill.case.orchestration.decision_admission import (
    admit_response,
    evidence_version,
)
from anthill.case.orchestration.diagnosis_read import (
    DiagnosisReadAlreadyObserved,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.read_coordinator import (
    _cli_admission_issue as _cli_admission_issue,
)
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.budget import protected_resources, wire_balance
from anthill.case.orchestration.report_admission import (
    delivered_report_refs, report_delivery_digest, report_matches_delivery, require_independent_reports,
)
from anthill.case.references import ReferenceIssue, canonical_ref, note_topology_delivery
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.communication import CommunicationAction
from anthill.contracts.case import SymptomType
from anthill.contracts.cognition import BoundRef, Producer, ProposeHypotheses, ReviseHypothesis
from anthill.contracts.context_pack import (
    EpochMatch,
    KnowledgeSlice,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    DiagnosisDecision,
    ObservationStatus,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    DomainError,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.goals import (
    VerificationGoalProposal,
    VerificationTargetBinding,
)
from anthill.diagnosis.agents.native_tools import project_topology_material, suppress_delivered_fact_duplicates
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    PartialAction,
    TerminalAction,
    DelegateScopingAction,
    DiagnosisAction,
    DiagnosisProposal,
    DiagnosisTurn,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReviseScopeAction,
    FullMechanism,
    VerifyOpenAction,
)
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputError


@dataclass(frozen=True)
class _AdmissionVerdict:
    """Report a rejected action without committing its effects."""

    reason: str
    feedback: JsonValue


class _ScopingAdmission(Protocol):
    @property
    def previous_delegations(self) -> dict[str, tuple[object, ...]]: ...

    @property
    def delivered_scoping_id(self) -> str | None: ...

    @delivered_scoping_id.setter
    def delivered_scoping_id(self, value: str | None) -> None: ...

    def scoping_snapshot(self) -> tuple[object, ...]: ...


@dataclass
class TurnAdmissionService:
    session: DiagnosisSession
    projector: DiagnosisContextProjector
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    scoping: _ScopingAdmission
    model_calls_remaining: Callable[[], int | None]
    symptom_types: set[SymptomType]
    validate_conclusion: Callable[[DiagnosisResult], None] | None
    admission_state: dict[str, JsonValue] = dataclass_field(
        default_factory=lambda: {"consecutive_rejections": 0},
        init=False,
    )
    dispatched_handoffs: set[tuple[str, int, int | None]] = dataclass_field(default_factory=set, init=False)
    observe_preparation: dict[str, dict] = dataclass_field(default_factory=dict, init=False)
    pool_feedback: dict[str, tuple[str, object, bool]] = dataclass_field(
        default_factory=dict, init=False,
    )
    pool_reasoning_progress: dict[str, set[tuple[object, ...]]] = dataclass_field(default_factory=dict, init=False)
    pending_batch_progress: dict = dataclass_field(default_factory=dict, init=False)
    fresh_observe_batches: set[str] = dataclass_field(default_factory=set, init=False)
    pending_pool_metadata: set[str] = dataclass_field(default_factory=set, init=False)
    reasoning_receipt: dict[str, JsonValue] = dataclass_field(default_factory=dict, init=False)
    processed_pool_batches: set[str] = dataclass_field(default_factory=set, init=False)
    processed_observe_batches: set[str] = dataclass_field(default_factory=set, init=False)

    history_archive_proofs: dict[tuple[str, str, str], tuple[int, ...]] = dataclass_field(
        default_factory=dict, init=False,
    )

    def _require_response_snapshot(
        self, tx: DomainTransaction | None = None, *, check_evidence: bool = True,
    ) -> None:
        session = self.session
        if tx is None:
            session.require_current_model_context()
            ledger = session.ledger.active_for_case(session.case.case_id)
        else:
            if tx.get(session.case.case_id) != session.case:
                raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
            session.require_current_read_context(tx, ())
            ledger = tx.evidence(session.case.case_id)
        current = session.case.revision, session.scope.revision, evidence_version(session.epochs, ledger)
        snapshot = self.projector.model_snapshot
        if snapshot is None or snapshot[:2] != current[:2]:
            raise ContractViolation("REASONING_CONTEXT_CHANGED")
        if check_evidence and snapshot[2] != current[2]:
            raise ContractViolation("REASONING_CONTEXT_CHANGED")

    def _reasoning_rejection(
        self, exc: ContractViolation, revision: int, tool_call: tuple[str, str], *,
        extra: dict | None = None,
    ) -> dict:
        reason = str(exc)
        if reason in {"MODEL_CASE_CONTEXT_CHANGED", "TOPOLOGY_CONTEXT_CHANGED"}:
            self.session.decision_conflict = True
        changed = reason.endswith(("_CHANGED", "_UNSYNCHRONIZED"))
        issue = {
            "stage": "HOST_ADMISSION", "code": reason.partition(":")[0], "reason": reason,
            **({"responsibility": "HOST", "reason": reason + ". Host snapshot changed. Editing parameters cannot restore it."}
               if changed else {}),
            **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            **(extra or {}),
        }
        self.session.trace.append("diagnosis_turn_rejected", {
            "diagnosis_revision": revision, "invocation": tool_call[0], "tool_call_id": tool_call[1],
            "reason": reason, "admission_issue": issue,
        })
        return issue

    def review_reasoning(
        self, delta: CognitionUpdate, revision: int, required_stop: str | None,
        tool_call: tuple[str, str], *, defer_progress: bool,
    ) -> tuple[dict[str, str], JsonValue | None]:
        session = self.session
        previous = session.epistemic
        self.reasoning_receipt = {}
        try:
            if required_stop is not None:
                raise ContractViolation(required_stop)
            session.refresh_projection_evidence()
            self._require_response_snapshot(check_evidence=False)
            changed, refs = commit_cognition(
                session, delta, producer=Producer(role="diagnosis.general"),
                tool_call=tool_call, revision=revision,
                resolve_material=partial(self.projector.cognition_material, delivered=True),
                current_material=self.projector.cognition_material,
                resolve_report=self.projector.hypothesis_report,
                bind_version=session.bind_cognition_version,
                validate_transaction=self._require_response_snapshot, evidence_access=session.access,
            )
        except (ContractViolation, PermissionDenied, ValidationError) as exc:
            return {}, self._reasoning_rejection(
                exc if isinstance(exc, ContractViolation) else ContractViolation(str(exc)),
                revision, tool_call, extra={"committed": False},
            )
        self.reasoning_receipt = {"changed": changed}
        rationale_only = isinstance(delta, ReviseHypothesis) and delta.model_fields_set <= {"ref", "rationale"}
        knowledge = (
            {("cognition", delta.model_dump_json(exclude_unset=True))}
            if changed and not rationale_only else set()
        )
        if changed and isinstance(delta, ProposeHypotheses):
            existing = {
                ("candidate", " ".join(row.mechanism.split()), frozenset(row.fault_targets))
                for ref in previous.hypothesis_refs if (row := previous.hypothesis(ref)) is not None
            }
            knowledge = {
                ("candidate", " ".join(row.mechanism.split()), frozenset(row.fault_targets))
                for row in delta.hypotheses
            } - existing
        if defer_progress:
            self.pool_reasoning_progress[tool_call[0]] = knowledge
        else:
            self.progress.record_progress(outcome="COGNITION_COMMITTED", committed_knowledge=knowledge)
        return refs, None

    def review_native_decision(
        self, action: TerminalAction, revision: int, required_stop: str | None,
        tool_call: tuple[str, str],
    ) -> JsonValue | None:
        session = self.session
        digest = sha256(action.model_dump_json().encode()).hexdigest()
        if result := session.case.diagnosis_result:
            if result.action_identity == tool_call and result.action_digest == digest:
                return None
            return {"stage": "HOST_ADMISSION", "code": "CASE_ALREADY_FINALIZED",
                    "reason": "The Case already has a formal response.", "retryable": False}

        session.refresh_projection_evidence()
        authority_kinds = {"cognition_committed", "verification_report", "verification_report_delivered"}
        authority = tuple(row for row in session.trace.events if row["kind"] in authority_kinds)
        try:
            self._require_response_snapshot()
            if isinstance(action, ConcludeAction):
                journal_reports = {
                    row["payload"].get("report_ref") for row in authority
                    if row["kind"] == "verification_report" and row["payload"].get("report_ref")
                }
                if journal_reports != {
                    row.report_ref for row in session.completed_reports.values() if row.report_ref
                }:
                    raise ContractViolation("DECISION_REPORT_AUTHORITY_UNSYNCHRONIZED")
            turn = DiagnosisTurn(action=action)
            candidate, issue = admit_response(
                self.projector, turn, action_identity=tool_call, action_digest=digest,
                validate_conclusion=self.validate_conclusion,
            )
        except ContractViolation as exc:
            if isinstance(exc, RawOutputError) or str(exc) == "DECISION_ANCHOR_ARCHIVE_INTEGRITY":
                raise
            return self._reasoning_rejection(exc, revision, tool_call, extra={"committed": False})
        if issue is not None:
            session.trace.append("diagnosis_turn_rejected", {
                "diagnosis_revision": revision, "invocation": tool_call[0], "tool_call_id": tool_call[1],
                "reason": issue["reason"], "admission_issue": issue,
            })
            return issue
        assert candidate is not None
        status = CaseStatus.ABSTAINED if isinstance(action, AbstainAction) else CaseStatus.COMPLETED
        completed = session.case.advance(status, result=candidate)
        previous_budget_revision = session.budget_revision
        def validate_snapshot(tx: DomainTransaction) -> None:
            self._require_response_snapshot(tx)
            if tuple(row for row in tx.diagnosis_events(session.case.case_id)
                     if row["kind"] in authority_kinds) != authority:
                raise ContractViolation("DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED")
            if isinstance(action, ConcludeAction):
                # Re-evaluate independent support under the same snapshot as the commit.
                # Do not forward private authority errors through terminal correction.
                try:
                    for hypothesis_ref, refs in candidate.proposal.reports_by_hypothesis.items():
                        require_independent_reports(
                            session, (hypothesis_ref,), refs, self.projector.cognition_material,
                            state=session.epistemic, tx=tx,
                        )
                except ContractViolation as exc:
                    raise ContractViolation("DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED") from exc
            session.persist_budget(tx)

        payload = {
            "action": action.model_dump(mode="json"),
            "diagnosis_revision": revision,
            "invocation": tool_call[0], "tool_call_id": tool_call[1], "action_digest": digest,
            "decision": turn.decision.value, "diagnostic_decision": candidate.diagnostic_decision,
            "proposal": candidate.proposal.model_dump(mode="json"),
            "host_admission": candidate.host_admission,
            "closing_trigger": required_stop,
        }
        try:
            session.trace.append("diagnosis_turn", payload, completion=completed, commit=validate_snapshot)
        except (Exception, CancelledError) as exc:
            if session.store is None:
                raise
            # Only the authoritative response, keyed to this action, can settle a lost acknowledgement.
            try:
                with session.store.transaction(write=False) as tx:
                    saved = tx.get(session.case.case_id)
                    revision_on_disk, _ = tx.budget(session.case.case_id, "VERIFICATION")
                    events = tx.diagnosis_events(session.case.case_id)
            except Exception:
                raise ContractViolation("DIAGNOSIS_COMMIT_UNCONFIRMED") from exc
            session.budget_revision = revision_on_disk
            if saved.diagnosis_result != candidate:
                session.budget_revision = previous_budget_revision
                if isinstance(exc, ContractViolation) and str(exc) in {
                    "DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED",
                    "DECISION_EVIDENCE_CHANGED", "REASONING_CONTEXT_CHANGED",
                    "MODEL_CASE_CONTEXT_CHANGED", "DIAGNOSIS_READ_SCOPE_CHANGED",
                    "TOPOLOGY_CONTEXT_CHANGED",
                }:
                    if saved != session.case or events != tuple(session.trace.events):
                        session.decision_conflict = True
                    session.trace.events[:] = events
                    return self._reasoning_rejection(exc, revision, tool_call, extra={"committed": False})
                raise
            completed = saved
            session.trace.events[:] = events
        session.case = completed
        session.approved_turn = turn.model_copy(update={"decision_proposal": candidate.proposal})
        return None

    def review_native_action(
        self, action: DiagnosisAction, revision: int, required_stop: str | None,
        tool_call: tuple[str, str],
    ) -> JsonValue | None:
        if isinstance(action, (
            ReadNetworkDiagnosisAction, ReadCliDiagnosisAction, InspectEvidenceDiagnosisAction,
            LoadSkillDiagnosisAction, ReviseScopeAction,
        )):
            self.session.refresh_projection_evidence()
            try:
                self._require_response_snapshot()
            except ContractViolation as exc:
                return self._reasoning_rejection(exc, revision, tool_call)
        return self.review_turn(action, revision, required_stop, tool_call=tool_call)

    def review_turn(
        self, incoming: DiagnosisAction | DiagnosisProposal, revision: int, required_stop: str | None,
        *, tool_call: tuple[str, str] | None = None,
    ) -> JsonValue | None:
        try:
            return self._admit_action(
                incoming, revision, required_stop, tool_call=tool_call,
            )
        finally:
            if self.session.access:
                self.session.access.discard_staged_spans()


    def bind_hypothesis(self, ref: str, field: str) -> BoundRef:
        session = self.session
        canonical = canonical_ref(ref)
        row = session.epistemic.hypothesis(canonical)
        if row is None:
            raise ReferenceIssue(
                "UNKNOWN_SELECTED" if field.startswith("selected_hypotheses")
                else "UNKNOWN_VERIFICATION" if field.startswith("target_hypotheses") else "UNKNOWN",
                "HYPOTHESIS", field, ref,
                guidance="Use a committed hypothesis from the current Workbench.",
            )
        session.bind_cognition_version(ref, field, row.snapshot_version, "HYPOTHESIS")
        return BoundRef(ref=canonical, version=row.snapshot_version)

    def bind_read_hypothesis_version(self, ref: str, field: str) -> str:
        return self.bind_hypothesis(ref, field).ref

    def _admit_action(
        self,
        incoming: DiagnosisAction | DiagnosisProposal,
        revision: int,
        required_stop: str | None,
        *,
        tool_call: tuple[str, str] | None = None,
    ) -> JsonValue | None:
        action = incoming.action if isinstance(incoming, DiagnosisProposal) else incoming
        if isinstance(action, (ConcludeAction, PartialAction, AbstainAction)):
            return self.review_native_decision(
                action, revision, required_stop, tool_call or (f"structured:{revision}", action.kind),
            )
        turn = DiagnosisTurn(action=action)
        session = self.session
        session.refresh_projection_evidence()
        current_version = evidence_version(
            session.epochs, session.ledger.active_for_case(session.case.case_id),
        )
        if isinstance(
            turn.action,
            (VerifyOpenAction, DelegateScopingAction),
        ):
            if self.projector.model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            authoritative_revision = session.case.revision
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(session.case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", self.projector.model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", self.projector.model_snapshot[1], session.scope.revision),
                ("EVIDENCE_VERSION", self.projector.model_snapshot[2], current_version),
            ):
                if proposed != actual:
                    if field == "CASE_REVISION":
                        session.decision_conflict = True
                    reason = f"DECISION_{field}_MISMATCH"
                    session.trace.append(
                        "diagnosis_turn_rejected",
                        {
                            "diagnosis_revision": revision,
                            "next_action": turn.next_action.value,
                            "reason": reason,
                        },
                    )
                    return {"stage": "HOST_ADMISSION", "code": reason, "reason": reason}
        context = self.projector.model_context
        if context is None or self.projector.model_snapshot != (
            session.case.revision, session.scope.revision, current_version,
        ):
            context = self.projector.pack()
        else:
            context = context.model_copy(update={"epistemic_state": self.projector.current_epistemic()})
        try:
            if isinstance(turn.action, VerifyOpenAction):
                action = turn.action
                spec = action.goal
                full = isinstance(spec, FullMechanism)
                refs = (spec.hypothesis,) if full else spec.related_hypotheses
                bindings = tuple(
                    self.bind_hypothesis(ref, f"target_hypotheses[{index}]")
                    for index, ref in enumerate(refs)
                )
                target_bindings = []
                for pin in bindings:
                    hypothesis = session.epistemic.hypothesis(pin.ref)
                    assert hypothesis is not None
                    target_bindings.append(VerificationTargetBinding(
                        hypothesis=pin, mechanism=hypothesis.mechanism,
                        mechanism_version=hypothesis.mechanism_version,
                        fault_targets=tuple(hypothesis.fault_targets),
                    ))
                if full:
                    selected = session.epistemic.hypothesis(bindings[0].ref)
                    assert selected is not None
                    if any(
                        not session.case.task.allows_fault_target(device)
                        for device in selected.fault_targets
                    ):
                        raise ContractViolation("VERIFICATION_FAULT_TARGET_EXCLUDED")
                    focus = spec.investigation_focus or (
                        selected.mechanism
                    )
                else:
                    focus = spec.question
                request = VerificationGoalProposal(
                    question=focus,
                    purpose=spec.purpose,
                    expected_decision_impact=action.expected_decision_impact,
                    object_refs=action.object_refs,
                    hypothesis_refs=tuple(pin.ref for pin in bindings),
                    hypothesis_bindings=bindings,
                    target_bindings=tuple(target_bindings),
                    conclusion_scope=action.conclusion_scope,
                    causal_scope="ACTUAL_FAULT_CONTRIBUTION" if full else spec.causal_scope,
                    verification_scope="FULL_MECHANISM" if full else "PREMISE_ONLY",
                    parent_goal_ref=action.parent_goal_ref,
                    reference_cues=action.reference_cues,
                    targets=action.targets,
                )
                turn = turn.model_copy(update={"verification_goal": request})
        except (ContractViolation, ValidationError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, ContractViolation)
                else (
                    f"INVALID_VERIFICATION_REQUEST: {exc.errors(include_input=False)[0]['msg']}"
                    if isinstance(turn.action, VerifyOpenAction)
                    else "INVALID_HYPOTHESIS_UPDATE: use compatible fields and evidence references"
                )
            )
            feedback = {
                "stage": "HOST_ADMISSION",
                "code": reason.partition(":")[0],
                "reason": reason,
                "committed": False,
                **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            }
            if isinstance(turn.action, VerifyOpenAction):
                if isinstance(exc, ValidationError):
                    issue = exc.errors(include_input=False)[0]
                    field = (issue.get("ctx") or {}).get("field") or next(
                        iter(issue["loc"]), "goal"
                    )
                    feedback["field_path"] = {
                        "hypothesis_refs": "target_hypotheses", "purpose": "purpose",
                    }.get(field, field)
                elif feedback["code"] == "VERIFICATION_FAULT_TARGET_EXCLUDED":
                    feedback["field_path"] = "target_hypotheses[0]"
            session.trace.append(
                "diagnosis_turn_rejected",
                {
                    "diagnosis_revision": revision,
                    "next_action": turn.next_action.value,
                    "reason": reason,
                    "admission_issue": feedback,
                    **({"invocation": tool_call[0], "tool_call_id": tool_call[1]} if tool_call else {}),
                },
            )
            return feedback
        verdict = None
        action = turn.action
        if required_stop is not None and turn.decision is DiagnosisDecision.CONTINUE:
            if isinstance(action, InspectEvidenceDiagnosisAction) and session.access is not None:
                try:
                    session.access.require_confirmed_restore(action.request.root)
                except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                    reason = str(exc)
                    verdict = _AdmissionVerdict(reason=reason, feedback={
                        "code": reason, "reason": reason,
                        "field_path": "request.byte_range",
                    })
            else:
                reason = f"{required_stop}: further investigation is unavailable"
                verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        activity = None
        if isinstance(action, (ReadCliDiagnosisAction, ReadNetworkDiagnosisAction)):
            activity = self.read_coordinator.read_identity(action.request)
        if (
            verdict is None
            and isinstance(action, InspectEvidenceDiagnosisAction)
            and session.access is None
        ):
            reason = "EVIDENCE_ACCESS_UNAVAILABLE"
            verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        payload = turn.model_dump(
            mode="json",
            exclude={"action"} if isinstance(action, InspectEvidenceDiagnosisAction) else set(),
        )
        if isinstance(action, InspectEvidenceDiagnosisAction):
            payload["action"] = {"kind": action.kind, "operation": action.request.operation}
        payload.update(
            diagnosis_revision=revision,
            scope_revision=context.investigation_scope.revision,
        )
        payload.update(decision=turn.decision.value, next_action=turn.next_action.value)
        if tool_call is not None:
            payload.update(invocation=tool_call[0], tool_call_id=tool_call[1])
        if turn.verification_goal is not None:
            payload["verification_goal_id"] = f"goal:{session.case.case_id}:{revision}:1"
        proposal = turn.decision_proposal
        admitted_read = None
        if verdict is None:
            try:
                if (
                    activity is not None
                    and self.progress.stall_key(activity) in self.progress.stalled_actions
                ):
                    raise ContractViolation("INVESTIGATION_ACTION_ALREADY_STALLED")
                if activity is not None and self.progress.stall_alternatives():
                    targets = self.progress.activity_devices(activity)
                    if targets and set(targets) <= set(self.progress.stalled_devices):
                        raise ContractViolation("INVESTIGATION_SWITCH_DEVICE_REQUIRED")
                if isinstance(action, ReadNetworkDiagnosisAction):
                    admitted_read = self.read_coordinator.prepare_read(
                        action.request,
                        context,
                        set(session.epistemic.hypothesis_refs),
                        session.read_seconds(),
                        bind_hypothesis_version=self.bind_read_hypothesis_version,
                    )
                if isinstance(action, ReadCliDiagnosisAction):
                    admitted_read = self.read_coordinator.prepare_cli_read(
                        action.request,
                        set(session.epistemic.hypothesis_refs),
                        session.read_seconds(),
                        bind_hypothesis_version=self.bind_read_hypothesis_version,
                    )
                scoping_request = None
                scoping_proof = None
                scoping_action = None
                if isinstance(action, DelegateScopingAction):
                    if tool_call is None or session.general_endpoint is None or session.store is None:
                        raise ContractViolation("SCOPING_REQUEST_REQUIRES_NATIVE_AUTHORITY")
                    self.scoping.require_request_sources(
                        action.goal, session.general_disclosures, self.scoping.delegation_source_allowed,
                    )
                    goal = self.scoping.directed_goal(action.goal)
                    if session.read_seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    remaining = self.model_calls_remaining()
                    if remaining is not None and remaining < 2:
                        raise ContractViolation("SCOPING_REQUIRES_DIAGNOSIS_FOLLOW_UP")
                    delegation_id = f"scoping:{session.case.case_id}:{session.case.revision + 1}"
                    scoping_action = CommunicationAction(invocation=tool_call[0], call_id=tool_call[1])
                    scoping_request = self.scoping.request_for(
                        action.goal, sender=session.general_endpoint, action=scoping_action,
                        delegation_id=delegation_id, revision=session.case.revision + 1,
                    )
                    if self.scoping.previous_delegations.get(
                        scoping_request.payload.model_dump_json(),
                    ) == self.scoping.scoping_snapshot():
                        raise ContractViolation("SCOPING_GOAL_ALREADY_INVESTIGATED")
                    from anthill.case.orchestration.history_authority import combine_source_proofs

                    try:
                        scoping_proof = combine_source_proofs(tuple(
                            proof for proof in session.general_source_proofs
                        )) if session.general_source_proofs and not session.general_source_gap else None
                    except (DomainError, AttributeError, KeyError, ValueError):
                        scoping_proof = None
                    payload["scoping_delegation_id"] = delegation_id
                    payload["communication_ref"] = scoping_request.message_id
                    payload["action"] = {"kind": action.kind, "communication_ref": scoping_request.message_id}
                successor = session.case.advance(CaseStatus.RUNNING)

                def commit_turn(tx: DomainTransaction) -> None:
                    if tool_call is not None or admitted_read is not None:
                        evidence_refs = (
                            action.request.evidence_refs
                            if isinstance(action, ReadNetworkDiagnosisAction)
                            else ()
                        )
                        session.require_current_read_context(tx, evidence_refs)
                    tx.replace(successor, session.case.revision)
                    if scoping_request is not None:
                        assert scoping_action is not None
                        tx.append_communication(scoping_request, action=scoping_action)
                    if admitted_read is not None and admitted_read.reused_from is None:
                        session.budget.reserve(admitted_read.lease, {BudgetResource.NETWORK_READ: 1})
                    session.persist_budget(tx)

                if admitted_read is not None:
                    payload.update(
                        case_revision=successor.revision,
                        read_request_id=admitted_read.request.request_id,
                        read_role="diagnosis.general",
                        hypothesis_refs=list(admitted_read.hypothesis_refs),
                    )
                if isinstance(action, DelegateScopingAction) or turn.verification_goal is not None:
                    payload["case_revision"] = successor.revision
                budget_before_commit = deepcopy(session.budget)
                previous_budget_revision = session.budget_revision
                try:
                    if (
                        admitted_read is not None
                        and admitted_read.reused_from is None
                        and session.store is None
                    ):
                        session.budget.reserve(
                            admitted_read.lease, {BudgetResource.NETWORK_READ: 1}
                        )
                    session.trace.append(
                    "diagnosis_turn", payload, commit=commit_turn,
                    communication_sources=scoping_proof.model_dump(mode="json") if scoping_proof else None,
                )
                except Exception:
                    session.budget.__dict__.update(deepcopy(budget_before_commit.__dict__))
                    session.budget_revision = previous_budget_revision
                    raise
                session.case = successor
                if admitted_read is not None and isinstance(action, ReadNetworkDiagnosisAction):
                    session.pending_read = (action.request, admitted_read)
                if admitted_read is not None and isinstance(action, ReadCliDiagnosisAction):
                    session.pending_cli_read = (action.request, admitted_read)
                if isinstance(action, DelegateScopingAction):
                    assert scoping_request is not None
                    session.pending_scoping = goal, scoping_request
            except (
                BudgetExceeded,
                ContractViolation,
                PermissionDenied,
                UnsupportedCapability,
            ) as exc:
                if admitted_read is not None and admitted_read.lease in session.budget.reservations:
                    # A failure while journaling admission must never dispatch this read.
                    raise
                reason = str(exc)
                cli_issue = _cli_admission_issue(exc)
                if cli_issue is not None:
                    reason = str(cli_issue["reason"])
                elif isinstance(
                    action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)
                ) and isinstance(
                    exc,
                    (PermissionDenied, UnsupportedCapability),
                ):
                    code = (
                        "UNSUPPORTED_OPERATION"
                        if isinstance(exc, UnsupportedCapability)
                        else "READ_NOT_AUTHORIZED"
                    )
                    reason = f"{code}: {reason}"
                if reason.startswith("SQLite domain constraint failed"):
                    raise
                if reason.startswith(("CASE_REVISION_CONFLICT", "MODEL_CASE_CONTEXT_CHANGED", "TOPOLOGY_CONTEXT_CHANGED")):
                    session.decision_conflict = True
                feedback: dict[str, JsonValue] = {
                    "stage": "RESOURCE" if isinstance(exc, BudgetExceeded) else "HOST_ADMISSION",
                    "code": reason.partition(":")[0],
                    "reason": reason,
                    "selected_hypotheses": list(proposal.selected_hypotheses) if proposal else [],
                }
                if cli_issue is not None:
                    feedback.update(cli_issue)
                if isinstance(exc, ReferenceIssue):
                    feedback.update(exc.feedback())
                if activity is not None and feedback["code"] in {
                    "READ_NOT_AUTHORIZED",
                    "PERMISSION_DENIED",
                    "INVESTIGATION_ACTION_ALREADY_STALLED",
                }:
                    feedback["stalled_action"] = self.progress.note_stall(
                        activity,
                        reason.partition(":")[0],
                    )
                    feedback["next_step"] = self.progress.stall_guidance()
                if feedback["code"] == "INVESTIGATION_SWITCH_DEVICE_REQUIRED":
                    feedback["alternative_targets"] = list[JsonValue](
                        self.progress.stall_alternatives()
                    )
                    feedback["next_step"] = self.progress.stall_guidance()
                if isinstance(exc, DiagnosisReadAlreadyObserved):
                    visible = {
                        row.evidence_id: row
                        for row in context.evidence_summary
                        if row.active and row.epoch_match is not EpochMatch.MISMATCH
                    }
                    rows = [visible[ref] for ref in exc.evidence_refs if ref in visible]
                    if rows:
                        feedback["existing_observation_id"] = rows[0].observation_id
                    feedback["existing_evidence"] = [
                        {"evidence_id": row.evidence_id, "observation_id": row.observation_id}
                        for row in rows[:4]
                    ]
                    feedback["new_observation"] = False
                    feedback["next_step"] = (
                        "The capture is already archived. Use the workbench window, "
                        "or look restore if Host folded it."
                    )
                verdict = _AdmissionVerdict(reason=reason, feedback=feedback)
        if verdict is not None:
            if session.access is not None:
                session.access.discard_staged_spans()
            if isinstance(verdict.feedback, dict):
                payload["admission_issue"] = verdict.feedback
            payload["reason"] = verdict.reason
            session.trace.append("diagnosis_turn_rejected", payload)
            return verdict.feedback
        session.approved_turn = turn
        session.pending_access = (
            (action.request, tool_call) if isinstance(action, InspectEvidenceDiagnosisAction) else None
        )
        session.pending_skill_load = (
            action.request if isinstance(action, LoadSkillDiagnosisAction) else None
        )
        return None

    def execute_pool_batch(
        self,
        executor: DiagnosisActionExecutor,
        calls: tuple[tuple[str, str, InspectEvidenceDiagnosisAction | LoadSkillDiagnosisAction], ...],
        revision: int,
        invocation: str,
        *,
        record_result: Callable[[dict, dict | None], None] = lambda *_: None,
    ) -> list[dict]:
        from anthill.diagnosis.general_diagnosis.native_tools import independent_lookup

        if invocation in self.processed_pool_batches:
            raise ContractViolation("POOL_BATCH_ALREADY_PROCESSED")
        if not all(independent_lookup(action) for _, _, action in calls):
            raise ContractViolation("POOL_BATCH_REQUIRES_INDEPENDENT_QUERIES")
        self.processed_pool_batches.add(invocation)
        session = self.session
        access = session.access
        start = self.projector.model_snapshot
        expected_revision = session.case.revision
        fixed_epochs = session.epochs.model_copy()
        known_cursors = [
            not isinstance(action, InspectEvidenceDiagnosisAction)
            or access is None or access.knows_cursor(action.request)
            for _, _, action in calls
        ]
        previous_skills = session.skill_state.knowledge_refs()
        new_refs = {
            ref
            for event in session.trace.events if event["kind"] == "cognition_committed"
            and event["payload"].get("invocation") == invocation
            for ref in (event["payload"].get("local_refs") or {}).values()
        }
        hard_stop = None
        has_pending_coverage = False
        empty_search = None
        results: list[dict] = []

        def complete(result: dict, feedback: dict | None = None) -> None:
            record_result(result, feedback)
            results.append(result)

        for (call_id, name, action), known_cursor in zip(calls, known_cursors, strict=True):
            item = {"call_id": call_id, "tool": name, "executed": False}
            hard_stop = hard_stop or self.progress.hard_stop()
            if session.read_seconds() <= 0:
                hard_stop = "LLM_CASE_DEADLINE"
            if hard_stop is None:
                try:
                    session.require_current_model_context()
                    session.refresh_projection_evidence()
                    version = evidence_version(
                        session.epochs, session.ledger.active_for_case(session.case.case_id),
                    )
                    if (
                        start is None or (not results and start[0] != expected_revision)
                        or session.case.revision != expected_revision
                        or (session.scope.revision, version) != start[1:]
                        or session.epochs != fixed_epochs
                    ):
                        raise ContractViolation("POOL_BATCH_CONTEXT_CHANGED")
                except ContractViolation:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
            if hard_stop is not None:
                complete({**item, "status": "SKIPPED", "code": hard_stop})
                continue
            selectors = (
                getattr(action.request.root, "refs", ())
                if isinstance(action, InspectEvidenceDiagnosisAction) else ()
            )
            if new_refs.intersection(canonical_ref(ref) for ref in selectors):
                complete({**item, "status": "REJECTED", "code": "POOL_BATCH_FUTURE_REFERENCE"})
                continue
            if not known_cursor:
                complete({**item, "status": "REJECTED", "code": "EVIDENCE_CURSOR_MISMATCH"})
                continue
            issue = self.review_turn(action, revision, None, tool_call=(invocation, call_id))
            if issue is not None:
                code = issue.get("code") if isinstance(issue, dict) else str(issue).partition(":")[0]
                complete({**item, "status": "REJECTED", "code": code, "issue": issue})
                if code in {"CASE_REVISION_CONFLICT", "DIAGNOSIS_READ_SCOPE_CHANGED"}:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
                continue
            # The synchronous read-only admission above owns this administrative revision.
            expected_revision += 1
            if isinstance(action, LoadSkillDiagnosisAction):
                result = executor.execute_load_skill(action.request, defer_progress=True)
                self.pool_reasoning_progress.setdefault(invocation, set()).update(
                    session.skill_state.knowledge_refs() - previous_skills
                )
                ok = result in {"LOADED", "REUSED"}
                complete({**item, "status": "OK" if ok else "REJECTED",
                                "executed": True, "code": f"SKILL_{result}"})
                continue
            assert access is not None
            new_material = executor.inspect_evidence(action.request, defer_progress=True)
            if access.exhausted_empty_search:
                empty_search = action.request.root.model_dump(mode="json", exclude_none=True)
                new_material = False
            if new_material:
                has_pending_coverage = True
                if not access.has_pending_raw:
                    self.pending_pool_metadata.add(call_id)
            state = access.detach_feedback()
            assert state is not None
            self.pool_feedback[call_id] = invocation, state, new_material
            status = state[0]["status"]
            complete({
                **item, "status": status, "executed": status != "REJECTED",
                "access_attempted": True,
                **({"code": state[0]["code"]} if status == "REJECTED" else {}),
            }, state[0])
        if not has_pending_coverage and empty_search is not None:
            self.progress.note_stall(empty_search, "EMPTY_ARCHIVE_SEARCH")
        return results

    async def execute_observe_batch(
        self,
        calls: tuple[tuple[str, str, ReadNetworkDiagnosisAction | ReadCliDiagnosisAction], ...],
        revision: int,
        invocation: str,
        *,
        record_result: Callable[[dict, dict | None], None] = lambda *_: None,
    ) -> list[dict]:
        if invocation in self.processed_observe_batches:
            raise ContractViolation("OBSERVE_BATCH_ALREADY_PROCESSED")
        if not calls:
            raise ContractViolation("OBSERVE_BATCH_REQUIRES_READS")
        self.processed_observe_batches.add(invocation)
        session = self.session
        results: list[dict] = []

        def complete(result: dict, feedback: dict | None = None) -> None:
            record_result(result, feedback)
            results.append(result)

        hard_stop = None
        for call_id, name, action in calls:
            item = {"call_id": call_id, "tool": name, "executed": False}
            hard_stop = hard_stop or self.progress.hard_stop()
            if session.read_seconds() <= 0:
                hard_stop = "LLM_CASE_DEADLINE"
            if hard_stop is not None:
                complete({**item, "status": "SKIPPED", "code": hard_stop})
                continue
            issue = self.review_turn(action, revision, None, tool_call=(invocation, call_id))
            if issue is not None:
                code = issue.get("code") if isinstance(issue, dict) else str(issue).partition(":")[0]
                complete({**item, "status": "REJECTED", "code": code, "issue": issue})
                if code in {"CASE_REVISION_CONFLICT", "DIAGNOSIS_READ_SCOPE_CHANGED"}:
                    hard_stop = "OBSERVE_BATCH_CONTEXT_CHANGED"
                continue
            if isinstance(action, ReadCliDiagnosisAction):
                fresh = await self.read_coordinator.execute_cli_read(action.request, defer_progress=True)
            else:
                fresh = await self.read_coordinator.execute_read(action.request, defer_progress=True)
            if fresh:
                self.fresh_observe_batches.add(invocation)
            feedback = session.read_feedback
            status = "OK" if feedback and feedback.status is ObservationStatus.SUCCEEDED else "FAILED"
            complete({
                **item,
                "status": status,
                "executed": bool(feedback is not None and not feedback.reused),
                **self.action_receipt(action),
            })
        return results

    def finish_action_batch(self, invocation: str, results: list[dict]) -> None:
        """Classify one logical response; each actual tool outcome is recorded independently."""
        self.progress.round_invocation = invocation
        batch_feedback = {
            call: (state[0], novel) for call, (origin, state, novel) in self.pool_feedback.items()
            if origin == invocation
        }
        repeated = ordinary = False
        for row in results:
            status = row["status"]
            item, novel = batch_feedback.get(row["call_id"], ({}, False))
            if (status in {"ALREADY_IN_CONTEXT", "REUSED_QUERY", "REUSED"}
                    or row.get("code") in {"SKILL_REUSED", "DIAGNOSIS_READ_ALREADY_OBSERVED"}
                    or status == "OK" and row.get("reused")
                    or status == "ADMITTED" and row.get("changed") is False):
                repeated = True
            elif status in {"OK", "PARTIAL"}:
                folded = (item.get("operation") == "restore" and item.get("windows") and not novel)
                ordinary |= not folded
        fresh = invocation in self.fresh_observe_batches
        self.fresh_observe_batches.discard(invocation)
        classification = {
            "committed_knowledge": self.pool_reasoning_progress.pop(invocation, set()),
            "new_observation": fresh,
            "freeze": not (repeated or ordinary),
        }
        if any(novel for _, novel in batch_feedback.values()):
            self.pending_batch_progress = classification
            self.progress.pending_evidence_progress = True
        else:
            self.progress.record_progress(outcome="ACTION_BATCH", **classification)

    def note_general_delivery(
        self, payload: dict, invocation: str, tool_results: tuple[dict, ...] = (),
    ) -> None:
        session = self.session
        session.general_disclosures.append(self.bind_general_history(payload, tool_results))
        wire = payload.get("context_pack", {})
        session.request_cognition_versions.clear()
        note_cognition_delivery(
            session.request_cognition_versions, wire.get("cognition_graph"),
            wire.get("epistemic_state", {}).get("hypotheses", ()),
        )
        feedback = wire.get("evidence_access_feedback")
        note_topology_delivery(session.request_cognition_versions, wire.get("topology", {}))
        handoff = wire.get("scoping_result") or {}
        if (
            self.projector.general_scoping is not None
            and handoff.get("delegation_id") == self.projector.general_scoping.delegation_id
            and self.projector.general_scoping.delegation_id != self.scoping.delivered_scoping_id
        ):
            session.trace.append(
                "scoping_diagnosis_context",
                {
                    "delegation_id": self.projector.general_scoping.delegation_id,
                    "case_revision": session.case.revision,
                    "diagnosis_revision": int(invocation.split(":")[1]),
                    "invocation": invocation,
                    "topology_refs": handoff.get("topology_refs", []),
                    "observation_refs": handoff.get("observation_refs", []),
                    "evidence_refs": handoff.get("evidence_refs", []),
                    "span_refs": handoff.get("span_refs", []),
                },
            )
            self.scoping.delivered_scoping_id = self.projector.general_scoping.delegation_id
        initial_handoff = wire.get("initial_handoff")
        if initial_handoff:
            envelope = self.projector.initial_handoff()
            if envelope is None or envelope.model_dump(mode="json", exclude_none=True) != initial_handoff:
                raise PermissionDenied("SCOPING_HANDOFF_DISCLOSURE_CHANGED")
            if not any(event["kind"] == "scoping_handoff_delivered"
                       and event["payload"].get("communication_ref") == envelope.message_id
                       for event in session.trace.events):
                session.trace.append("scoping_handoff_delivered", {
                    "invocation": invocation, "communication_ref": envelope.message_id,
                    "receiver": envelope.receiver.execution_ref,
                })
        self.require_directed_reports(payload)
        for report in wire.get("directed_scoping_reports", ()):
            ref = report["message_id"]
            if not any(event["kind"] == "scoping_report_delivered"
                       and event["payload"].get("communication_ref") == ref for event in session.trace.events):
                session.trace.append("scoping_report_delivered", {
                    "communication_ref": ref, "invocation": invocation,
                    "receiver": session.general_endpoint.execution_ref,
                })
        delivered_feedback = [feedback]
        if session.access is not None:
            if self.progress.verification_settlement is not None:
                session.require_current_model_context()
            first_event = len(session.trace.events)
            windows = payload.get("evidence_working_set", [])
            new_refs = list(session.access.confirm_working_set(invocation, windows))
            session.access.confirm_topology_versions(wire.get("topology") or {})
            new_refs.extend(session.access.delivered(feedback, invocation))
            metadata_delivered = (
                self.progress.pending_metadata_delivery and isinstance(feedback, dict)
                and feedback.get("status") in {"OK", "PARTIAL"}
            )
            for result in tool_results:
                if result.get("call_id") in self.pool_feedback:
                    sent = result.get("evidence_access_feedback")
                    if isinstance(sent, dict):
                        new_refs.extend(session.access.delivered(sent, invocation))
                        delivered_feedback.append(sent)
                        if result.get("call_id") in self.pending_pool_metadata:
                            metadata_delivered |= sent.get("status") in {"OK", "PARTIAL"}
                        if inspected := session.access.delivered_inspected_evidence(sent):
                            session.delivered_material_refs.add(inspected)
            self.pool_feedback.clear()
            self.pending_pool_metadata.clear()
            if self.progress.pending_evidence_progress:
                self.progress.pending_evidence_progress = False
                self.progress.pending_metadata_delivery = False
                settle = self.progress.verification_settlement
                self.progress.verification_settlement = None
                settle = settle or partial(
                    self.progress.record_progress,
                    outcome="ACTION_BATCH" if self.pending_batch_progress else "EVIDENCE_ACCESS",
                )
                window_events = [
                    event["payload"] for event in session.trace.events[first_event:]
                    if event["kind"] == "evidence_window_delivered"
                    and isinstance(event.get("payload"), dict)
                ]
                new_bytes = sum(
                    amount for row in window_events
                    if row.get("epoch_match") == "MATCH"
                    and isinstance(amount := row.get("new_coverage_bytes"), int)
                )
                restored_folded = any(
                    row.get("epoch_match") == "MATCH"
                    and row.get("new_coverage_bytes") == 0
                    and row.get("projection_source") == "ACCESS"
                    for row in window_events
                )
                substantive = metadata_delivered or new_bytes > 0
                if substantive:
                    self.progress.consecutive_stalls = 0
                batch = self.pending_batch_progress.copy()
                freeze = batch.pop("freeze", restored_folded)
                settle(
                    new_material=substantive,
                    confirmed_coverage_bytes=new_bytes,
                    freeze=freeze and not substantive,
                    **batch,
                )
                self.pending_batch_progress.clear()
            if ref := session.access.delivered_inspected_evidence(feedback):
                session.delivered_material_refs.add(ref)
            for locator in self.dispatched_handoffs:
                session.verification_handoff_windows.pop(locator, None)
            self.dispatched_handoffs.clear()
        self.progress.round_invocation = invocation
        for item in delivered_feedback:
            if not isinstance(item, dict) or item.get("operation") != "query_topology":
                continue
            note_topology_delivery(session.request_cognition_versions, item)
        if slices := wire.get("knowledge_slices"):
            refs = [
                session.skill_state.canonical_ref(KnowledgeSlice.model_validate(row))
                for row in slices if row.get("content")
            ]
            session.trace.append("diagnosis_knowledge_delivered", {
                "invocation": invocation, "knowledge_refs": refs,
            })
            session.skill_state.confirm_delivery(refs)
        general_basis = {
            row["evidence_id"] for row in wire.get("evidence_summary", ())
            if row.get("active", True) and row.get("epoch_match") != "MISMATCH" and row.get("fact")
        }
        if session.access:
            general_basis.update(
                row["evidence_id"] for row in wire.get("evidence_catalog", ())
                if row["content_kind"] == "RAW_CAPTURE" and row["active"]
                and row["epoch_match"] != "MISMATCH"
                and session.access.delivered_answer_receipts(row["observation_id"])
            )
        if session.access:
            general_basis.update(
                row["span_id"] for row in wire.get("retained_spans", [])
                if session.access.delivered_span(row["span_id"], substantive=True)
            )
        report_feedback = payload.get("feedback")
        reported = delivered_report_refs(session.trace.events)
        for report in (
            report_feedback, *wire.get("verification_reports", ()),
            *(report for item in delivered_feedback if isinstance(item, dict)
              for report in item.get("verification_reports", ())),
        ):
            if not isinstance(report, dict) or report.get("report_ref") in reported:
                continue
            persisted = session.completed_reports.get(report.get("goal_id"))
            if persisted and persisted.report_ref and self.projector.can_disclose_report(persisted) and report_matches_delivery(
                persisted, {key: value for key, value in report.items() if key != "applicable"},
            ):
                session.trace.append("verification_report_delivered", {
                    "report_ref": persisted.report_ref, "assignment_ref": persisted.assignment_ref,
                    "goal_id": persisted.goal_id, "wire_digest": report_delivery_digest(persisted),
                    "invocation": invocation,
                })
                reported.add(persisted.report_ref)
        if isinstance(report := report_feedback, dict):
            goal_id = report.get("goal_id")
            if (
                not report.get("report_ref") and isinstance(goal_id, str)
                and "assignment_ref" in report and "stop_reason" in report
            ):
                session.trace.append("verification_status_delivered", {
                    "goal_id": goal_id, "assignment_ref": report.get("assignment_ref"),
                    "status": report.get("status"), "invocation": invocation,
                })
        session.delivered_material_refs.update(general_basis)
        for item in delivered_feedback:
            if session.access is None or not isinstance(item, dict):
                continue
            graph = item.get("cognition_graph")
            if item.get("operation") == "recall" and isinstance(graph, dict):
                graph = {**graph, "nodes": [
                    row for row in graph.get("nodes", ()) if not row.get("historical")
                ]}
            note_cognition_delivery(session.request_cognition_versions, graph)
            retained = item.get("span")
            if isinstance(retained, dict) and isinstance(ref := retained.get("span_id"), str):
                if session.access.delivered_span(ref, substantive=True):
                    session.delivered_material_refs.add(ref)
            normalized = item.get("normalized_evidence")
            if isinstance(normalized, dict) and isinstance(
                ref := normalized.get("evidence_id"), str
            ):
                if (
                    item.get("active") and item.get("epoch_match") != "HISTORICAL"
                    and normalized.get("fact")
                ):
                    session.delivered_material_refs.add(ref)
        for ref, versions in session.request_cognition_versions.items():
            session.delivered_cognition_versions.setdefault(ref, set()).update(versions)
        if session.access is not None:
            session.access.discard_feedback()
            # Neither planning nor provider dispatch settles first presentation.
            # At this point actual Receipt writes and the trusted feedback have succeeded.
            presented = {
                window["observation_id"] for window in payload.get("evidence_working_set", ())
                if window.get("receipt_id") in session.access.receipts
            }
            presented.update(
                result["observation_id"] for result in tool_results
                if "observation_id" in result and isinstance(result.get("raw_delivery"), dict)
                and (result["raw_delivery"].get("code")
                     or result["raw_delivery"].get("ranges_in_this_request"))
            )
            session.observe_window_pins[:] = [
                ref for ref in session.observe_window_pins if ref not in presented
            ]

        try:
            session.general_source_proofs.append(session.general_disclosures[-1].freeze())
        except (DomainError, AttributeError, KeyError, ValueError) as exc:
            session.general_source_gap = True
            session.trace.append("diagnosis_disclosure_unresolved", {
                "invocation": invocation, "failure_type": type(exc).__name__,
                "reason": str(exc).partition(":")[0] if isinstance(exc, DomainError) else "UNPROVEN",
            })

    def take_general_evidence(self) -> dict[str, JsonValue] | None:
        access = self.session.access
        return access.take_feedback(consume=False) if access is not None else None

    def action_receipt(self, action: DiagnosisAction) -> dict[str, JsonValue]:
        if isinstance(action, VerifyOpenAction) and self.session.verification_cue_warnings:
            return {"warnings": self.session.verification_cue_warnings}
        if isinstance(action, InspectEvidenceDiagnosisAction):
            feedback = self.take_general_evidence() or {}
            status = feedback.get("status", "UNAVAILABLE")
            return {"execution_status": status, "executed": status != "REJECTED",
                    "code": feedback.get("code"),
                    **({"stage": feedback["stage"]} if feedback.get("stage") else {})}
        if isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)):
            feedback = self.session.read_feedback
            if feedback is not None:
                return {"execution_status": feedback.status.value, "executed": not feedback.reused,
                        "observation_id": feedback.observation_id, "reused": feedback.reused,
                        **({"code": feedback.error_code} if feedback.error_code else {})}
        return {}

    def prepare_general_evidence(
        self, payload: dict, invocation: str, fits: Callable[[dict], bool],
        tool_results: list[dict] | None = None,
    ) -> dict:
        session = self.session
        session.refresh_projection_evidence()
        try:
            session.require_current_model_context()
        except ContractViolation as exc:
            raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED") from exc
        current = self.projector.pack()
        snapshot = (
            session.case.revision, session.scope.revision,
            evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id)),
        )
        original = self.projector.model_context
        if (
            snapshot != self.projector.model_snapshot or original is None
            or current.authorized_investigation != original.authorized_investigation
            or current.observation_summary != original.observation_summary
            or current.evidence_summary != original.evidence_summary
            or current.retained_spans != original.retained_spans
        ):
            raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED")
        access = session.access
        if access is None:
            return payload
        wire = dict(payload["context_pack"])
        payload = {**payload, "context_pack": wire}
        remaining = {
            resource.value: session.budget.remaining(resource) for resource in session.budget.limits
        }
        call_limit = payload.get("remaining_llm_calls")
        if isinstance(call_limit, int):
            available = remaining.get("LLM_CALL", call_limit)
            closing = protected_resources(session.budget, "settlement").get(BudgetResource.LLM_CALL, 0)
            calls = call_limit if available is None else min(call_limit, available + closing)
            payload["remaining_llm_calls"] = calls
            remaining["LLM_CALL"] = max(0, calls - 1)
        terminal = payload.get("final_turn") is True
        self.observe_preparation.clear()
        access_options = wire.get("evidence_access_options")
        if isinstance(access_options, dict):
            wire["evidence_access_options"] = access_options = {
                **access_options, "new_raw_coverage_available_after_dispatch": False,
            }

        feedback = wire.get("evidence_access_feedback")
        if feedback is not None:
            feedback = access.prepare_delivery(feedback, invocation)
            wire["evidence_access_feedback"] = feedback
        batch_feedback = []
        for index, result in enumerate(tool_results or ()):
            if (binding := self.pool_feedback.get(result.get("call_id"))) is None:
                continue
            original_invocation, state, _ = binding
            checked = access.revalidate_detached(state, f"{invocation}:pool:{index}")[0]
            if checked.get("operation") == "query_topology":
                project_topology_material(checked)
            if checked.get("windows"):
                checked = {**checked, "windows": [
                    {**window, "tool_call_id": result["call_id"], "query_invocation": original_invocation}
                    for window in checked["windows"]
                ]}
            result["evidence_access_feedback"] = checked
            batch_feedback.append(checked)
        wire = suppress_delivered_fact_duplicates(wire, feedback, *batch_feedback)
        restored_reports = {
            report["report_ref"]
            for item in (feedback, *batch_feedback)
            if isinstance(item, dict)
            for report in item.get("verification_reports", ())
            if report.get("report_ref") and report.get("rationale")
        }
        if restored_reports and "verification_reports" in wire:
            wire["verification_reports"] = [
                report for report in wire["verification_reports"]
                if report["report_ref"] not in restored_reports
            ]
        payload["context_pack"] = wire
        handoffs, handoff_ranges = ([], {}) if terminal else self._general_handoffs(invocation)
        all_feedback = [row for row in (feedback, *batch_feedback, *handoffs) if row is not None]
        allow_terminal_restore = (
            terminal and payload.get("settlement", {}).get("may_restore_missing_range", False)
            and remaining.get("LLM_CALL", 0) >= 2 and payload["remaining_supervisor_turns"] >= 3
        )
        if terminal:
            payload.pop("settlement_restore_available", None)
            if payload.get("settlement"):
                payload["settlement"].pop("restore_options", None)
        if terminal and remaining.get("LLM_CALL", 0) < 1 and payload.get("settlement"):
            payload["settlement"]["response_correction_available"] = False

        # A wide Handoff is a source of authorized references, not an
        # instruction to serialize the entire graph into a single SDK request.
        # Keep its formal record unchanged; only the current ranked view may shrink.
        topology = wire.get("topology", {})
        handoff = wire.get("scoping_result") or {}
        bounded_handoff_view = (
            not terminal and (handoff.get("goal") or {}).get("mode") == "INITIAL_SCOPE"
            and self.session.wide_initial_topology
        )
        edges = tuple(topology.get("edges", ()))
        nodes = tuple(topology.get("nodes", ()))
        associations = tuple(topology.get("reference_associations", ()))
        omitted = {k: topology.get("omitted_" + k, 0)
                   for k in ("edges", "nodes", "reference_associations")}

        def graph_view(edge_count: int, node_count: int) -> None:
            shown = edges[:edge_count]
            anchors = {row["id"] for row in shown}
            for key, whole, chosen in (
                ("edges", edges, shown), ("nodes", nodes, nodes[:node_count]),
                ("reference_associations", associations,
                 tuple(row for row in associations if row["report_ref"] in anchors)),
            ):
                if chosen:
                    topology[key] = list(chosen)
                else:
                    topology.pop(key, None)
                if count := omitted[key] + len(whole) - len(chosen):
                    topology["omitted_" + key] = count
                else:
                    topology.pop("omitted_" + key, None)

        def fits_windows(windows: list[dict]) -> bool:
            if windows:
                payload["evidence_working_set"] = windows
            else:
                payload.pop("evidence_working_set", None)
            if not bounded_handoff_view or not edges and not nodes:
                return fits(payload)
            graph_view(len(edges), len(nodes))
            if fits(payload):
                return True
            # Preserve the highest-ranked whole relationship (with its own
            # typed endpoints / sources) when trying a raw window. No budget
            # increase or bypass if even the minimal authorized projection fails.
            floor = min(1, len(edges))
            graph_view(floor, 0)
            if not fits(payload):
                graph_view(len(edges), len(nodes))
                return False
            low, high = floor, len(edges)
            while low < high:
                mid = (low + high + 1) // 2
                graph_view(mid, 0)
                if fits(payload):
                    low = mid
                else:
                    high = mid - 1
            kept = low
            low, high = 0, len(nodes)
            while low < high:
                mid = (low + high + 1) // 2
                graph_view(kept, mid)
                if fits(payload):
                    low = mid
                else:
                    high = mid - 1
            graph_view(kept, low)
            return True

        from anthill.case.evidence_access import projection_basis

        counters = [
            report for report in wire.get("verification_reports", ())
            if report.get("applicable") and report.get("delivered")
        ]
        if isinstance(current := payload.get("feedback"), dict) and current.get("report_ref"):
            counters.append(current)
        decisions, associated = projection_basis(wire, confirmed_counter_reports=counters)
        windows = access.select_working_set(
            all_feedback, fits=fits_windows, confirmed_only=terminal, retain_unconfirmed=True,
            terminal=terminal, decision_refs=decisions, associated_refs=associated,
        )
        if bounded_handoff_view:
            fits_windows(windows)
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        if allow_terminal_restore:
            options = access.settlement_restore_options(windows)
            if options:
                payload["settlement_restore_available"] = True
                payload["settlement"]["restore_options"] = options
                # Never sacrifice existing selected material to display optional actions.
                if not fits(payload):
                    payload.pop("settlement_restore_available", None)
                    payload["settlement"].pop("restore_options")
        if terminal and payload.get("settlement"):
            payload["settlement"]["may_restore_missing_range"] = bool(payload.get("settlement_restore_available"))
        self.dispatched_handoffs.clear()
        for locator, bounds in handoff_ranges.items():
            observation_id, _, _ = locator
            covered = access.merge_ranges([
                (window["start_byte"], window["end_byte"]) for window in windows
                if window["observation_id"] == observation_id and window["stream"] == "stdout"
                and window.get("receipt_id")
            ])
            if any(left <= bounds[0] < bounds[1] <= right for left, right in covered):
                self.dispatched_handoffs.add(locator)
        if self.progress.verification_settlement is not None:
            if access.planned_new_handoff(windows):
                self.progress.pending_evidence_progress = True
                payload["context_pack"]["investigation_progress"][
                    "awaiting_evidence_confirmation"
                ] = True
            else:
                self.settle_unconfirmed_progress()
                progress = self.projector.investigation_progress()
                payload["context_pack"]["investigation_progress"] = progress
        remaining.update({key: value for key, value in access.remaining().items() if isinstance(value, int)})
        remaining["MODEL_RAW_BYTES"] = access.preview_first_delivery_remaining(
            windows, feedbacks=all_feedback,
        )
        if isinstance(access_options, dict):
            access_options["new_raw_coverage_available_after_dispatch"] = (
                not terminal and session.allow_model_raw_output and all(
                    remaining[resource.value] != 0 for resource in (
                        BudgetResource.MODEL_RAW_BYTES, BudgetResource.ARCHIVE_SCAN_BYTES,
                        BudgetResource.EVIDENCE_ACCESS,
                    )
                )
            )
        payload["remaining_after_planned_dispatch"] = {
            name: wire_balance(balance) for name, balance in remaining.items()
        }
        return payload

    def settle_unconfirmed_progress(self) -> None:
        if self.progress.pending_evidence_progress or self.progress.verification_settlement:
            self.progress.pending_evidence_progress = False
            self.progress.pending_metadata_delivery = False
            settle = self.progress.verification_settlement
            self.progress.verification_settlement = None
            if settle:
                settle()
            else:
                self.progress.record_progress(
                    outcome="EVIDENCE_DELIVERY_UNCONFIRMED", **self.pending_batch_progress,
                )
            self.pending_batch_progress.clear()
            self.pending_pool_metadata.clear()

    def _general_handoffs(
        self, invocation: str,
    ) -> tuple[list[dict], dict[tuple[str, int, int | None], tuple[int, int]]]:
        access = self.session.access
        assert access is not None
        pending = access.unconfirmed_dispatch_windows()
        locators: dict[tuple[str, int, int | None], str] = {
            (ref, 0, None): "TOOL_RESULT" for ref in self.session.observe_window_pins
        }
        for key in self.session.verification_handoff_windows:
            locators.setdefault(key, "HANDOFF")
        sources = {row.observation_id: row for row in self.session.committed_observations}
        raw_observations = {
            row.observation_id for row in self.session.ledger.active_for_case(self.session.case.case_id)
            if row.fact.get("kind") == "raw_cli"
        }
        excluded = self.session.case.task.excluded_fault_targets

        def pin_capture(observation_id: str, source: str) -> None:
            locators.setdefault((observation_id, 0, None), source)

        scoping_preview_bytes = {}
        scoping_sizes = {}
        if access.raw_turn_capacity() and (
            (handoff := self.projector.general_scoping) is not None
        ):
            for row in self.session.committed_observations:
                if (
                    row.observation_id in raw_observations
                    and row.status is ObservationStatus.SUCCEEDED
                    and self.session.permits_relation_source(row)
                    and (
                        row.observation_id in handoff.observation_refs
                        or row.device in excluded
                    )
                    and (hint := access.archived_stdout_hint(row.observation_id))
                ):
                    scoping_sizes[row.observation_id] = hint["captured_bytes"]
            scoping_order = list(scoping_sizes)
            if sum(scoping_sizes.values()) > access.raw_turn_capacity():
                scoping_order.sort(key=scoping_sizes.__getitem__)
                scoping_preview_bytes = {
                    ref: min(MAX_WINDOW_BYTES, size) for ref, size in scoping_sizes.items()
                }
            for observation_id in scoping_order:
                pin_capture(observation_id, "HANDOFF")
        feedbacks = []
        staged = {}
        for index, locator in enumerate(locators):
            observation_id, start, end = locator
            source = locators[locator]
            row = sources.get(observation_id)
            if row is None or not self.session.permits_relation_source(row):
                continue
            if (hint := access.archived_stdout_hint(
                observation_id, include_incomplete=True, current_only=source == "TOOL_RESULT",
            )) is None:
                continue
            requested_end = end if end is not None else hint["captured_bytes"]
            if digest := self.session.verification_handoff_windows.get(locator):
                coverage = access.stdout_coverage(observation_id, expected_digest=digest)
                if coverage is None or not any(
                    left < requested_end and start < right for left, right in coverage["unread_ranges"]
                ):
                    self.session.verification_handoff_windows.pop(locator, None)
                    continue
            raw_capacity = scoping_preview_bytes.get(observation_id) if (
                source == "HANDOFF" and locator not in self.session.verification_handoff_windows
            ) else None
            if raw_capacity is not None:
                # One window per capture under pressure. Leave the remainder
                # discoverable and restore it only when diagnosis needs it.
                coverage = access.stdout_coverage(observation_id)
                if coverage is not None and not any(
                    left < raw_capacity for left, _ in coverage["unread_ranges"]
                ):
                    continue
            request_end = end
            if source == "TOOL_RESULT":
                stdout = next(ref for ref in row.raw_output_refs if ref.stream == "stdout")
                ranges = access.merge_ranges(pending.get((observation_id, "stdout", stdout.digest), ()))
                if ranges:
                    # Do not re-read a fully unresolved capture. For a partial
                    # unknown use the next lawful interval, within look limits.
                    request_end = requested_end
                    for left, right in ranges:
                        if start < left:
                            request_end = min(request_end, left)
                            break
                        start = max(start, right)
                    if start >= request_end:
                        continue
                    request_end = min(request_end, start + MAX_WINDOW_BYTES)
                elif not hint["capture_complete"]:
                    request_end = min(requested_end, start + MAX_WINDOW_BYTES)
            state = access.prepare_handoff(observation_id, request_end, start=start, raw_capacity=raw_capacity)
            if state is not None:
                feedback = {
                    **access.revalidate_detached(
                        state, f"{invocation}:handoff:{index}", current_only=source == "TOOL_RESULT",
                    )[0],
                    "_projection_source": source,
                }
                feedbacks.append(feedback)
                if source == "TOOL_RESULT":
                    self.observe_preparation[observation_id] = feedback
                if locator in self.session.verification_handoff_windows:
                    staged[locator] = start, requested_end
        return feedbacks, staged

    def annotate_general_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        access = self.session.access
        if access is None:
            return
        access.annotate_wire(payload, results)
        coverage = {}
        for result in results:
            if (result.get("execution_status") != ObservationStatus.SUCCEEDED
                    or not isinstance(ref := result.get("observation_id"), str)):
                continue
            if ref not in coverage:
                preparation = self.observe_preparation.get(ref, {})
                coverage[ref] = access.observe_stdout_delivery(
                    ref, payload.get("evidence_working_set", []),
                    terminal=payload.get("final_turn") is True,
                    preparation_code=preparation.get("code"),
                )
            result["raw_delivery"] = coverage[ref]
        if coverage and (scoping := payload.get("context_pack", {}).get("scoping_result")):
            scoping["coverage_scope"] = "AT_SCOPING_HANDOFF"

    def require_directed_reports(self, payload: dict) -> None:
        for report in payload.get("context_pack", {}).get("directed_scoping_reports", ()):
            ref = report.get("message_id")
            load = self.projector.scoping.directed_reports.get(ref)
            if load is None or load() != report:
                raise PermissionDenied("SCOPING_REPORT_DISCLOSURE_CHANGED")

    def authorize_general_material(self, payload: dict, results: tuple[dict, ...]) -> None:
        if handoff := payload.get("context_pack", {}).get("initial_handoff"):
            envelope = self.projector.initial_handoff()
            if envelope is None or envelope.model_dump(mode="json", exclude_none=True) != handoff:
                raise PermissionDenied("SCOPING_HANDOFF_DISCLOSURE_CHANGED")
        self.require_directed_reports(payload)
        self.projector.authorize_report_wire(payload, results)
        if self.session.access is not None:
            self.session.access.authorize_wire(payload, results)
            self.session.access.authorize_observe_stdout(results)

    def bind_general_history(self, payload: dict, results: tuple[dict, ...]) -> Callable[[], None]:
        from anthill.case.orchestration.history_authority import bind_disclosed_sources

        session = self.session
        authorize_sources = bind_disclosed_sources(
            session, payload, results, permitted=session.permits_relation_source,
            relations=self.projector.read_relation_projection, access=session.access,
            skills=session.skill_state, report_material=self.projector.cognition_material,
            archive_proofs=self.history_archive_proofs,
        )

        handoff = payload.get("context_pack", {}).get("initial_handoff")
        directed = payload.get("context_pack", {}).get("directed_scoping_reports")
        if not handoff and not directed:
            return authorize_sources

        def validate(recipient=None) -> None:
            authorize_sources(recipient)
            self.require_directed_reports(payload)
            if recipient is not None and directed:
                sender = session.general_endpoint
                if sender is None or any(
                    self.scoping.directed_report(row["message_id"], sender, recipient) is None
                    for row in directed
                ):
                    raise PermissionDenied("SCOPING_REPORT_FURTHER_DISCLOSURE_UNPROVEN")
            if not handoff:
                return
            authorize_handoff = self.projector.scoping.handoff_authority
            envelope = self.projector.initial_handoff()
            if recipient is not None and envelope is not None and authorize_handoff is not None:
                authorize_handoff(envelope, recipient)
            if envelope is None or envelope.model_dump(mode="json", exclude_none=True) != handoff:
                raise PermissionDenied("SCOPING_HANDOFF_DISCLOSURE_CHANGED")

        validate.freeze = authorize_sources.freeze
        return validate

    def authorize_general_wire(self) -> None:
        access = self.session.access
        if access is not None and access.allow_text != self.session.allow_model_raw_output:
            raise PermissionDenied("MODEL_WIRE_RAW_POLICY_CHANGED")
        self.session.refresh_projection_evidence()
        self._require_response_snapshot()

    def dispatch_general_evidence(
        self, payload: dict, invocation: str, tool_results: tuple[dict, ...] = (),
    ) -> None:
        access = self.session.access
        self.session.require_current_model_context()
        if access is not None:
            access.dispatch_working_set(
                invocation, payload.get("evidence_working_set", []),
                feedbacks=[row for row in (
                    payload["context_pack"].get("evidence_access_feedback"),
                    *(result.get("evidence_access_feedback") for result in tool_results),
                ) if isinstance(row, dict)],
                retain_unconfirmed=True,
            )
        self.session.trace.append("diagnosis_action_space_dispatched", {
            "invocation": invocation,
            "tools": payload.get("available_tools", []),
            "combinations": payload.get("call_combinations"),
            "required_stop": payload.get("required_stop"),
            "action_availability": (payload.get("context_pack") or {}).get("action_availability"),
            "planned_remaining": payload.get("remaining_after_planned_dispatch"),
            "actual_remaining": {
                resource.value: self.session.budget.remaining(resource)
                for resource in self.session.budget.limits
            },
        })
        if payload.get("replanning"):
            paths = payload["context_pack"]["investigation_progress"]["conditional_paths"]
            self.progress.begin_replanning(paths, invocation)

    def record_correction(self, payload: dict[str, JsonValue]) -> None:
        session = self.session
        self.admission_state.update(payload)
        session.trace.append("diagnosis_correction", payload)
