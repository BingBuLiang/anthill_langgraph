from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.evidence.observation_records import OutputStream

ObservationId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Offset = Annotated[int, Field(strict=True, ge=0)]


class EvidenceQuote(StrictModel):
    """An exact excerpt of confirmed stdout from one visible observation or raw Evidence."""

    source: ObservationId
    quote: str = Field(min_length=1, max_length=2048)
    stream: Literal["stdout"] = "stdout"


class EvidenceSpan(StrictModel):
    """Coordinates of an exact retained slice or a previously delivered raw window."""

    span_id: str
    observation_id: str
    stream: OutputStream
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    blob_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    slice_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    retained_by: str
    receipt_id: str

    def overlaps(self, other: "EvidenceSpan") -> bool:
        """Compare spans within one case; spans do not carry a case identifier."""
        return (
            self.observation_id == other.observation_id
            and self.stream == other.stream
            and self.blob_digest == other.blob_digest
            and self.start_byte < other.end_byte
            and other.start_byte < self.end_byte
        )

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if self.end_byte <= self.start_byte:
            raise ValueError("invalid evidence span byte range")
        return self
