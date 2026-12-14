from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.reasoning.records import Ref, RelationKind, Text

NEUTRAL_BASIS = "Delivered evidence, spans or grounded Claims. Topology is neutral only."
DEVICE_TARGETS = "Allowed fault devices only. Describe interfaces in the mechanism."


class ProposeHypothesis(StrictModel):
    mechanism: Text
    rationale: Text | None = None
    fault_targets: tuple[Ref, ...] = Field(
        default=(), max_length=10, description=DEVICE_TARGETS + " Omit if uncertain."
    )
    basis_refs: tuple[Ref, ...] = Field(
        default=(),
        max_length=8,
        description="Optional. " + NEUTRAL_BASIS,
    )


class ProposeHypotheses(StrictModel):
    hypotheses: tuple[ProposeHypothesis, ...] = Field(min_length=1, max_length=8)


class ReviseHypothesis(StrictModel):
    """Omit unchanged fields."""

    ref: Ref = Field(
        pattern=r"^hyp:",
        description="Exact current hypothesis version.",
    )
    mechanism: Text | None = None
    rationale: Text | None = None
    fault_targets: tuple[Ref, ...] | None = Field(
        default=None,
        max_length=10,
        description=DEVICE_TARGETS + " Omit to preserve existing targets.",
    )
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=8, description=NEUTRAL_BASIS)

    @model_validator(mode="after")
    def require_edit(self):
        if self.model_fields_set == {"ref"}:
            raise ValueError("Supply an actual hypothesis edit.")
        if any(
            getattr(self, key) is None
            for key in self.model_fields_set & {"mechanism", "rationale", "fault_targets"}
        ):
            raise ValueError("Mechanism, rationale and fault targets cannot be null.")
        return self


class ClaimUpdate(StrictModel):
    ref: Ref | None = Field(
        default=None, description="Current version for edits or local:name for batch links."
    )
    statement: Text
    basis_refs: tuple[Ref, ...] = Field(
        default=(),
        max_length=12,
        description=NEUTRAL_BASIS + " A Claim alias from this submit_claims call can also be used.",
    )


class RelationUpdate(StrictModel):
    source_ref: Ref = Field(
        description=NEUTRAL_BASIS + " A same-submission Claim alias can also be used."
    )
    target_ref: Ref = Field(
        description="A delivered claim: ID, a same-submission Claim alias, or a committed hyp: ID in task scope.",
    )
    relation: RelationKind
    reason: Text | None = None


class SubmitClaims(StrictModel):
    claims: tuple[ClaimUpdate, ...] = Field(default=(), max_length=8)
    relations: tuple[RelationUpdate, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def require_update(self):
        if not (self.claims or self.relations):
            raise ValueError("Supply a claim or a relation.")
        return self
