"""Execute diagnosis evidence, skill, and scope actions after admission."""

from dataclasses import dataclass

from anthill.case.orchestration.session import DiagnosisSession
from anthill.host.scope import revise_scope
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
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
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import ScopeExpansionRequest


@dataclass
class DiagnosisActionExecutor:
    session: DiagnosisSession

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
