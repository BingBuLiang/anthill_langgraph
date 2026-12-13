from typing import Literal

from anthill.case.result_contract import (
    DiagnosisBasisBinding,
    DiagnosisDecision,
    DiagnosisDecisionProposal,
    FaultAnchorBinding,
)
from anthill.contracts.base import StrictModel
from anthill.evidence.records import VersionAnchor


class DiagnosisResult(StrictModel):
    """Historical result recorded in the Case by the successful Host commit."""

    case_id: str
    case_revision: int
    proposal: DiagnosisDecisionProposal
    mechanisms: dict[str, str]
    anchor_bindings: tuple[FaultAnchorBinding, ...] = ()
    evidence_versions: dict[str, VersionAnchor]
    evidence_ids: tuple[str, ...] = ()
    basis_bindings: tuple[DiagnosisBasisBinding, ...] = ()
    action_identity: tuple[str, str] | None = None
    action_digest: str | None = None
    config_epoch: str | None = None
    semantic_profile_digests: tuple[str, ...] = ()
    host_admission: Literal["ACCEPTED_GROUNDED_AGENT_JUDGMENT"] = "ACCEPTED_GROUNDED_AGENT_JUDGMENT"

    @property
    def diagnostic_decision(self) -> Literal["complete", "partial", "abstain"]:
        match self.proposal.decision:
            case DiagnosisDecision.CONCLUDE:
                return "complete"
            case DiagnosisDecision.PARTIAL:
                return "partial"
            case DiagnosisDecision.ABSTAIN:
                return "abstain"
