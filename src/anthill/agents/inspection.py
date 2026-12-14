from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from anthill.contracts.base import StrictModel


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description="For interaction use your own tool turn ID. Request and message IDs are not turns."
    )


class RecallEvidenceAction(StrictModel):
    """Revisit existing authorized knowledge or a real prior interaction, without rereading a device."""

    target: RecallTarget
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = None
