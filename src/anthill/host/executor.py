"""Commit native tool actions, execute authorized batches, and report their actual effects."""

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import partial

from pydantic import JsonValue, ValidationError

from anthill.agents.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisAction,
    DiagnosisTurn,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    PartialAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    TerminalAction,
    VerifyOpenAction,
)
from anthill.communication.messages import (
    CommunicationAction,
    VerificationTargetBinding,
)
from anthill.communication.protocol import verification_request
from anthill.communication.scoping import scoping_request
from anthill.contracts.cognition import BoundRef, Producer
from anthill.contracts.context_pack import (
    EpochMatch,
)
from anthill.contracts.diagnosis import (
    SkillLoadProposal,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    ObservationStatus,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    DomainError,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import ScopeExpansionRequest
from anthill.evidence.decision_basis import evidence_version
from anthill.evidence.disclosure import require_scoping_cues
from anthill.evidence.references import ReferenceIssue
from anthill.host.cognition import commit_cognition, reasoning_rejection, require_response_snapshot
from anthill.host.context_projector import DiagnosisContextProjector
from anthill.host.diagnosis_read import (
    DiagnosisReadAlreadyObserved,
)
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.read_coordinator import DiagnosisReadCoordinator
from anthill.host.scope import revise_scope
from anthill.host.scoping import ScopingRunner
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.network.cli_policy import cli_admission_issue
from anthill.reasoning.cognition import CognitionUpdate
from anthill.reasoning.versions import bind_hypothesis, canonical_ref


@dataclass
class DiagnosisActionExecutor:
    session: DiagnosisSession
    projector: DiagnosisContextProjector
    read_coordinator: DiagnosisReadCoordinator
    scoping: ScopingRunner
    model_calls_remaining: Callable[[], int | None]
    commit_response: Callable[[TerminalAction, int, str | None, tuple[str, str]], JsonValue | None]
    consecutive_rejections: int = dataclass_field(default=0, init=False)
    reasoning_receipt: dict[str, JsonValue] = dataclass_field(default_factory=dict, init=False)
    processed_pool_batches: set[str] = dataclass_field(default_factory=set, init=False)
    processed_observe_batches: set[str] = dataclass_field(default_factory=set, init=False)

    def inspect_evidence(self, action: EvidenceAction) -> None:
        session = self.session
        approved, session.pending_access = session.pending_access, None
        if session.access is None or approved is None or approved[0] != action:
            raise ContractViolation("EVIDENCE_ACCESS_TURN_NOT_COMMITTED")
        session.access.execute(action, tool_call=approved[1])

    def execute_load_skill(self, proposal: SkillLoadProposal) -> str:
        session = self.session
        approved, session.pending_skill_load = session.pending_skill_load, None
        if approved != proposal:
            raise ContractViolation("SKILL_LOAD_TURN_NOT_COMMITTED")
        return session.load_skill(
            proposal, session.skill_state, session.known_hypotheses, "diagnosis.general"
        )

    async def review_scope(self, request: ScopeExpansionRequest) -> str:
        session = self.session
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            if set(request.supporting_evidence_refs) - session.active_evidence_ids():
                raise ContractViolation("INVALID_SCOPE_EVIDENCE_REFS")
            candidate = revise_scope(session.scope, request, task=session.case.task)
            if candidate == session.scope:
                return "SCOPE_UNCHANGED"
            session.budget.reserve(lease, quota)
            session.budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            session.trace.append(
                "scope_review", {"request_id": request.request_id, "reason": str(exc)}
            )
            return str(exc)

        def persist_scope(tx: DomainTransaction) -> None:
            tx.replace_scope(candidate, expected_revision=session.scope.revision)
            session.persist_budget(tx)

        session.trace.append(
            "scope_revised", candidate.model_dump(mode="json"), commit=persist_scope
        )
        session.scope = candidate
        for host in session.assignment_hosts:
            host.revise_scope(session.scope)
        session.assignment_hosts.clear()
        return f"SCOPE_REVISED: {session.scope.scope_id} revision {session.scope.revision}"

    def review_reasoning(
        self, delta: CognitionUpdate, revision: int, required_stop: str | None,
        tool_call: tuple[str, str],
    ) -> tuple[dict[str, str], JsonValue | None]:
        session = self.session
        self.reasoning_receipt = {}
        try:
            if required_stop is not None:
                raise ContractViolation(required_stop)
            session.refresh_projection_evidence()
            snapshot = self.projector.model_snapshot
            require_response_snapshot(session, snapshot, check_evidence=False)
            changed, refs = commit_cognition(
                session, delta, producer=Producer(role="diagnosis.general"),
                tool_call=tool_call, revision=revision,
                resolve_material=partial(self.projector.cognition_material, delivered=True),
                current_material=self.projector.cognition_material,
                resolve_report=self.projector.hypothesis_report,
                bind_version=session.bind_cognition_version,
                validate_transaction=partial(require_response_snapshot, session, snapshot),
                evidence_access=session.access,
            )
        except (ContractViolation, PermissionDenied, ValidationError) as exc:
            return {}, reasoning_rejection(
                session,
                exc if isinstance(exc, ContractViolation) else ContractViolation(str(exc)),
                revision, tool_call, extra={"committed": False},
            )
        self.reasoning_receipt = {"changed": changed}
        return refs, None

    def review_native_action(
        self, action: DiagnosisAction, revision: int, required_stop: str | None,
        tool_call: tuple[str, str],
    ) -> JsonValue | None:
        try:
            if isinstance(action, (ConcludeAction, PartialAction, AbstainAction)):
                return self.commit_response(action, revision, required_stop, tool_call)
            session = self.session
            session.refresh_projection_evidence()
            snapshot = self.projector.model_snapshot
            if isinstance(action, (VerifyOpenAction, DelegateScopingAction)):
                version = evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id))
            else:
                try:
                    require_response_snapshot(session, snapshot)
                except ContractViolation as exc:
                    return reasoning_rejection(session, exc, revision, tool_call)
                assert snapshot is not None
                version = snapshot[2]
            return self._commit_tool(action, revision, required_stop, tool_call=tool_call, version=version)
        finally:
            if self.session.access:
                self.session.access.discard_staged_spans()

    def _commit_tool(
        self,
        action: DiagnosisAction,
        revision: int,
        required_stop: str | None,
        *,
        tool_call: tuple[str, str],
        version: str,
    ) -> JsonValue | None:
        turn = DiagnosisTurn(action=action)
        session = self.session
        if isinstance(action, (VerifyOpenAction, DelegateScopingAction)):
            if self.projector.model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            authoritative_revision = session.case.revision
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(session.case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", self.projector.model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", self.projector.model_snapshot[1], session.scope.revision),
                ("EVIDENCE_VERSION", self.projector.model_snapshot[2], version),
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
        context = None
        if isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)):
            context = self.projector.model_context
            if context is None or self.projector.model_snapshot != (
                session.case.revision, session.scope.revision, version,
            ):
                context = self.projector.pack()
            else:
                context = context.model_copy(update={"epistemic_state": self.projector.current_epistemic()})
        outgoing = None
        origin_action = None
        try:
            if isinstance(action, VerifyOpenAction):
                if not tool_call or not session.general_endpoint or not session.store:
                    raise ContractViolation("VERIFICATION_REQUEST_REQUIRES_NATIVE_AUTHORITY")
                full = action.coverage == "full_mechanism"
                target_bindings = []
                for index, ref in enumerate(action.target_hypotheses):
                    hypothesis = bind_hypothesis(
                        ref, f"target_hypotheses[{index}]", state=session.epistemic,
                        bind_version=session.bind_cognition_version,
                    )
                    target_bindings.append(VerificationTargetBinding(
                        hypothesis=BoundRef(ref=hypothesis.ref, version=hypothesis.snapshot_version),
                        mechanism=hypothesis.mechanism,
                        mechanism_version=hypothesis.mechanism_version,
                        fault_targets=tuple(hypothesis.fault_targets),
                    ))
                if full and any(
                    not session.case.task.allows_fault_target(device)
                    for device in target_bindings[0].fault_targets
                ):
                    raise ContractViolation("VERIFICATION_FAULT_TARGET_EXCLUDED")
                origin_action = CommunicationAction(invocation=tool_call[0], call_id=tool_call[1])
                outgoing = verification_request(
                    case=session.case, scope=session.scope, sender=session.general_endpoint,
                    origin=origin_action, revision=revision, target_bindings=tuple(target_bindings),
                    full=full, question=action.question, purpose=action.purpose, rationale=action.rationale,
                    reference_cues=action.reference_cues, focus_devices=action.focus_devices,
                )
        except (ContractViolation, ValidationError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, ContractViolation)
                else f"INVALID_VERIFICATION_REQUEST: {exc.errors(include_input=False)[0]['msg']}"
            )
            feedback = {
                "stage": "HOST_ADMISSION",
                "code": reason.partition(":")[0],
                "reason": reason,
                "committed": False,
                **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            }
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
        rejection = None
        if required_stop is not None:
            if isinstance(action, InspectEvidenceDiagnosisAction) and session.access is not None:
                try:
                    session.access.require_confirmed_restore(action.request.root)
                except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                    reason = str(exc)
                    rejection = {
                        "code": reason, "reason": reason,
                        "field_path": "request.byte_range",
                    }
            else:
                reason = f"{required_stop}: further investigation is unavailable"
                rejection = reason
        if (
            rejection is None
            and isinstance(action, InspectEvidenceDiagnosisAction)
            and session.access is None
        ):
            reason = "EVIDENCE_ACCESS_UNAVAILABLE"
            rejection = reason
        payload = turn.model_dump(
            mode="json",
            exclude={"action"} if isinstance(action, InspectEvidenceDiagnosisAction) else set(),
        )
        if isinstance(action, InspectEvidenceDiagnosisAction):
            payload["action"] = {"kind": action.kind, "operation": action.request.operation}
        payload.update(
            diagnosis_revision=revision,
            scope_revision=session.scope.revision,
        )
        payload.update(decision=turn.decision.value, next_action=turn.next_action.value)
        payload.update(invocation=tool_call[0], tool_call_id=tool_call[1])
        admitted_read = None
        if rejection is None:
            try:
                if isinstance(action, ReadNetworkDiagnosisAction):
                    assert context is not None
                    admitted_read = self.read_coordinator.prepare_read(
                        action.request,
                        context,
                        set(session.epistemic.hypothesis_refs),
                        session.read_seconds(),
                        bind_hypothesis_version=session.bind_read_hypothesis_version,
                    )
                if isinstance(action, ReadCliDiagnosisAction):
                    admitted_read = self.read_coordinator.prepare_cli_read(
                        action.request,
                        set(session.epistemic.hypothesis_refs),
                        session.read_seconds(),
                        bind_hypothesis_version=session.bind_read_hypothesis_version,
                    )
                source_proof = None
                if isinstance(action, DelegateScopingAction):
                    if not tool_call or session.general_endpoint is None or session.store is None:
                        raise ContractViolation("SCOPING_REQUEST_REQUIRES_NATIVE_AUTHORITY")
                    require_scoping_cues(
                        action.context_cues, disclosed=session.general_disclosures,
                        permits=self.scoping.delegation_source_allowed, rows=session.committed_observations,
                        ledger=session.ledger, epochs=session.epochs,
                    )
                    if session.read_seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    remaining = self.model_calls_remaining()
                    if remaining is not None and remaining < 2:
                        raise ContractViolation("SCOPING_REQUIRES_DIAGNOSIS_FOLLOW_UP")
                    origin_action = CommunicationAction(invocation=tool_call[0], call_id=tool_call[1])
                    outgoing = scoping_request(
                        action, case=session.case, sender=session.general_endpoint, action=origin_action,
                        revision=session.case.revision + 1, scope_revision=session.scope.revision,
                        devices=session.delegation_authority().observation_targets & session.readable_devices(),
                    )
                if outgoing is not None:
                    from anthill.communication.delivery import combine_source_proofs

                    try:
                        if session.general_source_proofs and not session.general_source_gap:
                            source_proof = combine_source_proofs(tuple(session.general_source_proofs))
                    except (DomainError, AttributeError, KeyError, ValueError):
                        source_proof = None
                    payload["communication_ref"] = outgoing.message_id
                    payload["action"] = {"kind": action.kind, "communication_ref": outgoing.message_id}
                successor = session.case.advance(CaseStatus.RUNNING)

                if admitted_read is not None:
                    payload.update(
                        case_revision=successor.revision,
                        read_request_id=admitted_read.request.request_id,
                        read_role="diagnosis.general",
                        hypothesis_refs=list(admitted_read.hypothesis_refs),
                    )
                if outgoing is not None:
                    payload["case_revision"] = successor.revision
                session.record_tool(
                    "diagnosis_turn", payload, successor=successor, outgoing=outgoing,
                    origin=origin_action, source_proof=source_proof,
                    evidence_refs=action.request.evidence_refs if isinstance(action, ReadNetworkDiagnosisAction) else (),
                    read_lease=(admitted_read.lease if admitted_read and admitted_read.reused_from is None else None),
                )
                if admitted_read is not None and isinstance(action, ReadNetworkDiagnosisAction):
                    session.pending_read = (action.request, admitted_read)
                if admitted_read is not None and isinstance(action, ReadCliDiagnosisAction):
                    session.pending_cli_read = (action.request, admitted_read)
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
                cli_issue = cli_admission_issue(exc)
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
                }
                if cli_issue is not None:
                    feedback.update(cli_issue)
                if isinstance(exc, ReferenceIssue):
                    feedback.update(exc.feedback())
                if isinstance(exc, DiagnosisReadAlreadyObserved):
                    assert context is not None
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
                rejection = feedback
        if rejection is not None:
            if isinstance(rejection, dict):
                payload["admission_issue"] = rejection
            payload["reason"] = reason
            session.trace.append("diagnosis_turn_rejected", payload)
            return rejection
        session.pending_access = (
            (action.request, tool_call) if isinstance(action, InspectEvidenceDiagnosisAction) else None
        )
        session.pending_skill_load = (
            action.request if isinstance(action, LoadSkillDiagnosisAction) else None
        )
        return None

    def execute_pool_batch(
        self,
        calls: tuple[tuple[str, str, InspectEvidenceDiagnosisAction | LoadSkillDiagnosisAction], ...],
        revision: int,
        invocation: str,
        record_result: Callable[[dict, dict | None], None],
    ) -> None:
        from anthill.agents.general_diagnosis.native_tools import independent_lookup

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
        new_refs = {
            ref
            for event in session.trace.events if event["kind"] == "cognition_committed"
            and event["payload"].get("invocation") == invocation
            for ref in (event["payload"].get("local_refs") or {}).values()
        }
        hard_stop = None
        for index, ((call_id, name, action), known_cursor) in enumerate(zip(calls, known_cursors, strict=True)):
            item = {"call_id": call_id, "tool": name, "executed": False}
            hard_stop = hard_stop or session.hard_stop()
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
                        start is None or (index == 0 and start[0] != expected_revision)
                        or session.case.revision != expected_revision
                        or (session.scope.revision, version) != start[1:]
                        or session.epochs != fixed_epochs
                    ):
                        raise ContractViolation("POOL_BATCH_CONTEXT_CHANGED")
                except ContractViolation:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
            if hard_stop is not None:
                record_result({**item, "status": "SKIPPED", "code": hard_stop}, None)
                continue
            selectors = (
                getattr(action.request.root, "refs", ())
                if isinstance(action, InspectEvidenceDiagnosisAction) else ()
            )
            if new_refs.intersection(canonical_ref(ref) for ref in selectors):
                record_result({**item, "status": "REJECTED", "code": "POOL_BATCH_FUTURE_REFERENCE"}, None)
                continue
            if not known_cursor:
                record_result({**item, "status": "REJECTED", "code": "EVIDENCE_CURSOR_MISMATCH"}, None)
                continue
            try:
                issue = self._commit_tool(action, revision, None, tool_call=(invocation, call_id), version=version)
            finally:
                if session.access:
                    session.access.discard_staged_spans()
            if issue is not None:
                code = issue.get("code") if isinstance(issue, dict) else str(issue).partition(":")[0]
                record_result({**item, "status": "REJECTED", "code": code, "issue": issue}, None)
                if code in {"CASE_REVISION_CONFLICT", "DIAGNOSIS_READ_SCOPE_CHANGED"}:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
                continue
            # The synchronous read-only admission above owns this administrative revision.
            expected_revision += 1
            if isinstance(action, LoadSkillDiagnosisAction):
                result = self.execute_load_skill(action.request)
                ok = result in {"LOADED", "REUSED"}
                record_result({**item, "status": "OK" if ok else "REJECTED",
                                "executed": True, "code": f"SKILL_{result}"}, None)
                continue
            assert access is not None
            self.inspect_evidence(action.request)
            state = access.detach_feedback()
            assert state is not None
            session.pool_feedback[call_id] = invocation, state
            status = state[0]["status"]
            record_result({
                **item, "status": status, "executed": status != "REJECTED",
                "access_attempted": True,
                **({"code": state[0]["code"]} if status == "REJECTED" else {}),
            }, state[0])

    async def execute_observe_batch(
        self,
        calls: tuple[tuple[str, str, ReadNetworkDiagnosisAction | ReadCliDiagnosisAction], ...],
        revision: int,
        invocation: str,
        record_result: Callable[[dict, dict | None], None],
    ) -> None:
        if invocation in self.processed_observe_batches:
            raise ContractViolation("OBSERVE_BATCH_ALREADY_PROCESSED")
        if not calls:
            raise ContractViolation("OBSERVE_BATCH_REQUIRES_READS")
        self.processed_observe_batches.add(invocation)
        session = self.session
        hard_stop = None
        for call_id, name, action in calls:
            item = {"call_id": call_id, "tool": name, "executed": False}
            hard_stop = hard_stop or session.hard_stop()
            if session.read_seconds() <= 0:
                hard_stop = "LLM_CASE_DEADLINE"
            if hard_stop is not None:
                record_result({**item, "status": "SKIPPED", "code": hard_stop}, None)
                continue
            try:
                session.refresh_projection_evidence()
                version = evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id))
                issue = self._commit_tool(action, revision, None, tool_call=(invocation, call_id), version=version)
            finally:
                if session.access:
                    session.access.discard_staged_spans()
            if issue is not None:
                code = issue.get("code") if isinstance(issue, dict) else str(issue).partition(":")[0]
                record_result({**item, "status": "REJECTED", "code": code, "issue": issue}, None)
                if code in {"CASE_REVISION_CONFLICT", "DIAGNOSIS_READ_SCOPE_CHANGED"}:
                    hard_stop = "OBSERVE_BATCH_CONTEXT_CHANGED"
                continue
            if isinstance(action, ReadCliDiagnosisAction):
                await self.read_coordinator.execute_cli_read(action.request)
            else:
                await self.read_coordinator.execute_read(action.request)
            feedback = session.read_feedback
            status = "OK" if feedback and feedback.status is ObservationStatus.SUCCEEDED else "FAILED"
            record_result({
                **item,
                "status": status,
                "executed": bool(feedback is not None and not feedback.reused),
                **self.action_receipt(action),
            }, None)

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

    def record_correction(self, payload: dict[str, JsonValue]) -> None:
        if isinstance(count := payload.get("consecutive_rejections"), int):
            self.consecutive_rejections = count
        self.session.trace.append("diagnosis_correction", payload)
