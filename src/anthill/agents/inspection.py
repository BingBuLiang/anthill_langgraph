from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from anthill.contracts.base import StrictModel


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction", "message"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description="Use message for a sent or received message_id (including REQUEST IDs), "
        "interaction for your own turn ID."
    )


class InspectEvidenceAction(StrictModel):
    ref: Annotated[str, StringConstraints(min_length=1)]


class RecallEvidenceAction(StrictModel):
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)]
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = None
