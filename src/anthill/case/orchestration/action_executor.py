"""Execute diagnosis evidence, skill, and scope actions after admission."""

from dataclasses import dataclass

from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.scoping import revise_scope
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.diagnosis import (
    SkillLoadProposal,
)
from anthill.contracts.enums import (
    BudgetResource,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
)
from anthill.contracts.evidence_access import (
    EvidenceAction,
    SearchEvidenceAction,
)
from anthill.contracts.scopes import ScopeExpansionRequest
from anthill.diagnosis.general_diagnosis.supervisor import (
    ReviseScopeAction,
)


@dataclass
class DiagnosisActionExecutor:
    session: DiagnosisSession
    progress: ProgressAndStallTracker

    def inspect_evidence(
        self, action: EvidenceAction, *, tool_call: tuple[str, str] | None = None,
    ) -> bool:
        session = self.session
        approved, session.pending_access = session.pending_access, None
        if session.access is None or approved != action:
            raise ContractViolation("EVIDENCE_ACCESS_TURN_NOT_COMMITTED")
        new_material = session.access.execute(action, tool_call=tool_call)
        if tool_call is not None:
            # The caller settles progress after all independent items have run.
            return new_material
        if isinstance(action.root, SearchEvidenceAction) and session.access.exhausted_empty_search:
            self.progress.note_stall(
                action.root.model_dump(mode="json", exclude_none=True), "EMPTY_ARCHIVE_SEARCH"
            )
            new_material = False
        elif new_material and session.access.has_pending_raw:
            self.progress.pending_evidence_progress = True
            return new_material
        elif new_material:
            self.progress.consecutive_stalls = 0
        self.progress.record_progress(outcome="EVIDENCE_ACCESS", new_material=new_material)
        return new_material

    def execute_load_skill(self, proposal: SkillLoadProposal) -> None:
        session = self.session
        approved, session.pending_skill_load = session.pending_skill_load, None
        if approved != proposal:
            raise ContractViolation("SKILL_LOAD_TURN_NOT_COMMITTED")
        before = {
            session.skill_state.canonical_ref(item) for item in session.skill_state.slices()[0]
        }
        status = session.load_skill(
            proposal, session.skill_state, session.known_hypotheses, "diagnosis.general"
        )
        after = {
            session.skill_state.canonical_ref(item) for item in session.skill_state.slices()[0]
        }
        self.progress.record_progress(outcome=f"SKILL_{status}", new_material=bool(after - before))

    async def review_scope(self, proposal: ReviseScopeAction | ScopeExpansionRequest) -> str:
        session = self.session
        request = (
            proposal.to_scope_expansion_request(
                request_id=f"scope-req:{session.case.case_id}:{session.case.revision}",
                goal_id=f"diagnosis:{session.case.case_id}",
                case_id=session.case.case_id,
                current_scope_ref=session.scope.scope_id,
            )
            if isinstance(proposal, ReviseScopeAction)
            else proposal
        )
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            if set(request.supporting_evidence_refs) - session.active_evidence_ids():
                raise ContractViolation("INVALID_SCOPE_EVIDENCE_REFS")
            candidate = revise_scope(session.scope, request, task=session.case.task)
            if candidate == session.scope:
                self.progress.record_progress()
                return "SCOPE_UNCHANGED"
            session.budget.reserve(lease, quota)
            session.budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            session.trace.append(
                "scope_review", {"request_id": request.request_id, "reason": str(exc)}
            )
            self.progress.record_progress()
            return str(exc)

        def persist_scope(tx: DomainTransaction) -> None:
            tx.replace_scope(candidate, expected_revision=session.scope.revision)
            session.persist_budget(tx)

        session.trace.append(
            "scope_revised", candidate.model_dump(mode="json"), commit=persist_scope
        )
        session.scope = candidate
        for host in session.assignment_hosts:
            revised = host.revise_scope(session.scope)
            if revised:
                session.trace.append(
                    "verification_obligations_revised",
                    {
                        "scope_ref": session.scope.scope_id,
                        "scope_revision": session.scope.revision,
                        "obligations": [item.model_dump(mode="json") for item in revised],
                    },
                )
        session.assignment_hosts.clear()
        session.current.clear()
        self.progress.record_progress(scope_changed=True)
        return f"SCOPE_REVISED: {session.scope.scope_id} revision {session.scope.revision}"
