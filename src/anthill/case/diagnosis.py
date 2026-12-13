from typing import Literal

from anthill.contracts.base import StrictModel
from anthill.evidence.records import ConfigPath, VersionAnchor
from anthill.reasoning.diagnosis import (
    DiagnosisBasisBinding,
    DiagnosisDecision,
    DiagnosisDecisionProposal,
    FaultAnchorBinding,
)


class DiagnosisResult(StrictModel):
    """Historical result recorded in the Case by the successful Host commit."""

    case_id: str
    case_revision: int
    proposal: DiagnosisDecisionProposal
    localization: dict[str, str]
    mechanisms: dict[str, str]
    configuration_sources: dict[str, ConfigPath] = {}
    anchor_bindings: dict[str, FaultAnchorBinding] = {}
    fault_reasons: dict[str, str] = {}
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
        return {
            DiagnosisDecision.CONCLUDE: "complete",
            DiagnosisDecision.PARTIAL: "partial",
            DiagnosisDecision.ABSTAIN: "abstain",
        }[self.proposal.decision]
