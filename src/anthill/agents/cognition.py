from typing import Literal

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.reasoning.records import EvidenceAssessment, Ref, RelationKind, Text

LOCAL_ALIAS = (
    "local:<name> (1–58 ASCII characters. Start with a letter, digit or underscore, then use "
    "letters, digits, underscores, dots or hyphens.)"
)
MATERIAL_BASIS = (
    "Use delivered applicable evidence_ref, source_ref or substantive evidence_id values, "
    "or committed Claim IDs. Bare raw-cli and Observation IDs locate archives only."
)
NEUTRAL_BASIS = MATERIAL_BASIS + " Delivered topology node and edge IDs are neutral GROUNDS only."
DEVICE_TARGETS = "Exact Case-authorized, non-excluded device IDs only. Put interfaces or config entries in the mechanism."


class ProposeHypothesis(StrictModel):
    ref: Ref | None = Field(
        default=None,
        description=f"Omit ref to get a formal hyp: ID from the Host. Never invent a hyp: ID. "
        f"Optional unique alias in this response: {LOCAL_ALIAS}",
    )
    mechanism: Text
    rationale: Text
    fault_targets: tuple[Ref, ...] = Field(default=(), max_length=10, description=DEVICE_TARGETS + " Omit if uncertain.")
    basis_refs: tuple[Ref, ...] = Field(
        default=(), max_length=8, description="Optional for an unassessed candidate. " + NEUTRAL_BASIS,
    )


class ProposeHypotheses(StrictModel):
    """Create unassessed candidates from a mechanism, rationale and legal fault targets. The Host returns committed hypothesis references for subsequent actions."""

    hypotheses: tuple[ProposeHypothesis, ...] = Field(min_length=1, max_length=8)


class ReviseHypothesis(StrictModel):
    """Edit a committed hypothesis by its Host-issued hyp: ID."""

    ref: Ref = Field(description="Formal hyp: ID from a prior accepted submission. Local aliases cannot be used here.")
    mechanism: Text | None = None
    rationale: Text | None = None
    fault_targets: tuple[Ref, ...] | None = Field(
        default=None, max_length=10, description=DEVICE_TARGETS + " Omit to preserve existing targets.",
    )
    status: EvidenceAssessment | None = None
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=8, description=NEUTRAL_BASIS)
    report_refs: tuple[Ref, ...] = Field(
        default=(), max_length=8,
        description="Use delivered, applicable full-mechanism HVA REPORT: IDs for this hypothesis and an explicit status.",
    )

    @model_validator(mode="after")
    def require_edit(self):
        if self.report_refs and self.status is None:
            raise ValueError("A report reference requires an explicit evaluation.")
        if self.model_fields_set == {"ref"}:
            raise ValueError("Supply an actual hypothesis edit.")
        if any(
            getattr(self, key) is None
            for key in self.model_fields_set & {"mechanism", "rationale", "fault_targets"}
        ):
            raise ValueError("Mechanism, rationale and fault targets cannot be null.")
        return self


class ClaimUpdate(StrictModel):
    ref: Ref = Field(
        description=f"Use a delivered formal claim: ID to edit, or a unique same-submission {LOCAL_ALIAS} to create.",
    )
    statement: Text | None = None
    status: EvidenceAssessment | None = None
    rationale: Text | None = None
    basis_refs: tuple[Ref, ...] = Field(
        default=(), max_length=12,
        description=NEUTRAL_BASIS + " A Claim alias from this submit_claims call can also be used.",
    )


class RelationUpdate(StrictModel):
    source_ref: Ref = Field(description=NEUTRAL_BASIS + " A same-submission Claim alias can also be used.")
    target_ref: Ref = Field(
        description="A delivered claim: ID, a same-submission Claim alias, or a committed hyp: ID in task scope.",
    )
    relation: RelationKind
    reason: Text | None = None


class SubmitClaims(StrictModel):
    """Save Claim or Relation changes together. Use hypothesis IDs returned by earlier propose_hypotheses calls."""

    kind: Literal["SUBMIT_CLAIMS"] = "SUBMIT_CLAIMS"
    claims: tuple[ClaimUpdate, ...] = Field(default=(), max_length=8)
    relations: tuple[RelationUpdate, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def require_update(self):
        if not (self.claims or self.relations):
            raise ValueError("Supply a claim or a relation.")
        return self
