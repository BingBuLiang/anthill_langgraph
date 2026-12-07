"""Open-ended diagnosis cognition and its journal representation."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel

EvidenceAssessment = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
RelationKind = Literal["GROUNDS", "SUPPORTS", "REFUTES"]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=400)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class ProposeHypothesis(StrictModel):
    ref: Ref | None = None
    mechanism: Text
    rationale: Text
    fault_targets: tuple[Ref, ...] = Field(default=(), max_length=10)
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=8)


class ProposeHypotheses(StrictModel):
    hypotheses: tuple[ProposeHypothesis, ...] = Field(min_length=1, max_length=8)


class ReviseHypothesis(StrictModel):
    ref: Ref
    mechanism: Text | None = None
    rationale: Text | None = None
    fault_targets: tuple[Ref, ...] | None = Field(default=None, max_length=10)
    status: EvidenceAssessment | None = None
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    report_refs: tuple[Ref, ...] = Field(default=(), max_length=8)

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
    ref: Ref
    statement: Text | None = None
    status: EvidenceAssessment | None = None
    rationale: Text | None = None
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=12)


class RelationUpdate(StrictModel):
    source_ref: Ref
    target_ref: Ref
    relation: RelationKind
    reason: Text | None = None


class SubmitClaims(StrictModel):
    kind: Literal["SUBMIT_CLAIMS"] = "SUBMIT_CLAIMS"
    claims: tuple[ClaimUpdate, ...] = Field(default=(), max_length=8)
    relations: tuple[RelationUpdate, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def require_update(self):
        if not (self.claims or self.relations):
            raise ValueError("Supply a claim or a relation.")
        return self


class Producer(StrictModel):
    role: Literal["diagnosis.general", "diagnosis.verifier"]
    assignment_ref: str | None = None

    @model_validator(mode="after")
    def require_assignment(self):
        if bool(self.assignment_ref) != (self.role == "diagnosis.verifier"):
            raise ValueError("Only the verifier has an assignment identity.")
        return self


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


class Relation(StrictModel):
    source: BoundRef
    target: BoundRef
    relation: RelationKind
    reason: str | None = None
    producer: Producer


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
