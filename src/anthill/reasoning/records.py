from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel

RelationKind = Literal["GROUNDS", "SUPPORTS", "REFUTES"]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=400)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class Producer(StrictModel):
    role: Ref
    instance_handle: Ref


class Claim(StrictModel):
    ref: Ref
    statement: Text
    version: int = Field(strict=True, ge=1)
    producer: Producer


class BoundRef(StrictModel):
    ref: Ref
    version: Annotated[int, Field(strict=True, ge=1)] | Ref


class Relation(StrictModel):
    source: BoundRef
    target: BoundRef
    relation: RelationKind
    reason: Text | None = None
    producer: Producer
    citation_receipt_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)

    @property
    def ref(self) -> str:
        return (
            "rel:"
            + sha256(self.model_dump_json(exclude={"citation_receipt_ids"}).encode()).hexdigest()
        )

    @model_validator(mode="after")
    def check_reason(self):
        if self.relation != "GROUNDS" and not self.reason:
            raise ValueError("RELATION_REASON_REQUIRED")
        return self


class Hypothesis(StrictModel):
    ref: Ref
    mechanism: Text
    version: int = Field(strict=True, ge=1)
    producer: Producer
    fault_targets: tuple[Ref, ...] = ()


class CognitionCommit(StrictModel):
    schema_version: Literal[3] = 3
    case_id: Ref
    producer: Producer
    invocation: Ref
    tool_call_id: Ref
    request_digest: Ref
    local_refs: dict[str, str] = Field(default_factory=dict)
    hypotheses: tuple[Hypothesis, ...] = ()
    explanations: dict[Ref, Text] = Field(default_factory=dict)
    claims: tuple[Claim, ...] = ()
    relations: tuple[Relation, ...] = ()
