from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel

EvidenceAssessment = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
RelationKind = Literal["GROUNDS", "SUPPORTS", "REFUTES"]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=400)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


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
