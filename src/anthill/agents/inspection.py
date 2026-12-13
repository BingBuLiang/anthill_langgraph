from typing import Annotated, Literal

from pydantic import Field, RootModel, StringConstraints

from anthill.contracts.base import StrictModel
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.topology.requests import QueryTopologyAction


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)]


class RecallEvidenceAction(StrictModel):
    """Revisit existing authorized knowledge or a real prior interaction, without rereading a device."""

    operation: Literal["recall"] = "recall"
    target: RecallTarget
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = None


EvidenceActionUnion = Annotated[
    SearchEvidenceAction
    | ReadEvidenceAction
    | QueryTopologyAction
    | RecallEvidenceAction,
    Field(discriminator="operation"),
]


class EvidenceAction(RootModel[EvidenceActionUnion]):
    """Discriminated union of bounded EvidenceAccess operations."""

    @property
    def operation(self) -> str:
        return self.root.operation
