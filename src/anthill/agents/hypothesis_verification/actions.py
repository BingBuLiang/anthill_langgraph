from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from anthill.agents.cognition import SubmitClaims
from anthill.agents.inspection import EvidenceAction
from anthill.agents.reads import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.communication.messages import ScopingRequestFields
from anthill.communication.verification import MAX_REPORT_RATIONALE_LENGTH, ReportRationale
from anthill.contracts.base import ProposalText, StrictModel
from anthill.reasoning.records import EvidenceAssessment


class ReadNetworkAction(StrictModel):
    kind: Literal["READ_NETWORK"]
    request: DiagnosisReadProposal


class ReadCliAction(StrictModel):
    kind: Literal["READ_CLI"]
    request: CliReadProposal


class InspectEvidenceAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    request: EvidenceAction


class LoadSkillAction(StrictModel):
    kind: Literal["LOAD_SKILL"]
    request: SkillLoadProposal


MAX_VERIFICATION_STATEMENT_LENGTH = 1200
VerificationStatement = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_VERIFICATION_STATEMENT_LENGTH, pattern=r"\S"),
]


class ReportVerification(StrictModel):
    kind: Literal["REPORT_VERIFICATION"]
    status: EvidenceAssessment | None
    rationale: ReportRationale = Field(
        description=f"Explain the assessment in at most {MAX_REPORT_RATIONALE_LENGTH} characters.",
    )
    basis_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=12,
        description="Use delivered applicable evidence_ref, your own source_ref or substantive evidence_id values, "
        "or delivered formal claim: IDs with a valid basis. Topology IDs are neutral only. "
        "Bare raw-cli IDs and local aliases cannot be cited.",
    )
    unresolved: tuple[VerificationStatement, ...] = Field(default=(), max_length=8)
    incomplete: bool = False
    limitations: tuple[VerificationStatement, ...] = Field(default=(), max_length=8)
    reviewed_report_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8, description="Delivered applicable REPORT: IDs for refutations reviewed for this mechanism.",
    )


class RequestDiscoveryAction(ScopingRequestFields[ProposalText, ProposalText]):
    kind: Literal["REQUEST_DISCOVERY"]


VerificationAction = Annotated[
    ReadNetworkAction | ReadCliAction | InspectEvidenceAction | LoadSkillAction
    | RequestDiscoveryAction | ReportVerification
    | SubmitClaims,
    Field(discriminator="kind"),
]
