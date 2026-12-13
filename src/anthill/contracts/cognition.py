"""Open-ended diagnosis cognition and its journal representation."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel

EvidenceAssessment = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
RelationKind = Literal["GROUNDS", "SUPPORTS", "REFUTES"]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=400)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]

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


class Producer(StrictModel):
    role: Ref
    instance_handle: Ref


class Claim(StrictModel):
    ref: str
    statement: str
    version: int
    producer: Producer


class BoundRef(StrictModel):
    ref: str
    version: int | str


class ClaimEvaluation(StrictModel):
    subject: BoundRef
    producer: Producer
    status: EvidenceAssessment | None
    rationale: str | None = None
    basis: tuple[BoundRef, ...] = ()
    basis_receipts: dict[str, tuple[str, ...]] = Field(default_factory=dict, exclude_if=lambda value: not value)


class Relation(StrictModel):
    source: BoundRef
    target: BoundRef
    relation: RelationKind
    reason: str | None = None
    producer: Producer
    citation_receipt_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    evaluation_producers: tuple[Producer, ...] = Field(default=(), exclude_if=lambda value: not value)


class Hypothesis(StrictModel):
    ref: Ref
    mechanism: Text
    rationale: Text
    fault_targets: tuple[Ref, ...] = ()
    evidence_assessment: EvidenceAssessment | None = None


class CognitionCommit(StrictModel):
    schema_version: Literal[2] = 2
    case_id: str
    producer: Producer
    invocation: str
    tool_call_id: str
    request_digest: str
    local_refs: dict[str, str] = Field(default_factory=dict)
    revision: int
    hypotheses: tuple[Hypothesis, ...] = ()
    hypothesis_evaluation_basis: dict[str, tuple[BoundRef, ...]] = Field(default_factory=dict)
    claims: tuple[Claim, ...] = ()
    evaluations: tuple[ClaimEvaluation, ...] = ()
    relations: tuple[Relation, ...] = ()



class IndependentEvaluation(StrictModel):
    """An independent judgment. Identity, provenance and delivery are not model inputs."""

    target_ref: Ref = Field(description="Exact Hypothesis or Claim version_ref from the request.")
    coverage: Literal["FULL_MECHANISM", "PARTIAL"]
    verdict: EvidenceAssessment
    references: list[Ref]
    content: Text = Field(
        description="State the actual judgment, basis, counterevidence and limits. "
        "For PARTIAL, identify the specific proposition evaluated."
    )

    @model_validator(mode="after")
    def require_directional_basis(self):
        if self.verdict in {"SUPPORTED", "REFUTED"} and not self.references:
            raise ValueError("A directional evaluation requires lawful evidence.")
        if len(set(self.references)) != len(self.references):
            raise ValueError("Cite each reference only once.")
        return self
