from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.evidence.excerpts import ObservationId, Offset
from anthill.evidence.observation_records import OutputStream
from anthill.network.raw_outputs import MAX_WINDOW_BYTES


def _validate_byte_range(byte_range: tuple[int, int] | None) -> None:
    if byte_range is not None and not 0 <= byte_range[0] < byte_range[1]:
        raise PydanticCustomError(
            "evidence_invalid_byte_range",
            "Provide a non-empty half-open byte_range [start, end) with 0 <= start < end.",
            {"field": "byte_range"},
        )


class SearchEvidenceAction(StrictModel):
    """Find matching bounded windows in the Evidence Pool without reading a device."""

    operation: Literal["search"] = "search"
    observation_ids: tuple[ObservationId, ...] = Field(min_length=1, max_length=4)
    stream: OutputStream | None = None
    query: str = Field(min_length=1, max_length=256, description="Search archived text for a literal term relevant to the current question.")
    byte_range: tuple[Offset, Offset] | None = None
    cursor: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def check_search(self) -> Self:
        if len(set(self.observation_ids)) != len(self.observation_ids):
            raise PydanticCustomError(
                "evidence_duplicate_observation_ids",
                "Use distinct observation_ids in search.",
                {"field": "observation_ids"},
            )
        if len(self.query.encode("utf-8")) > 256:
            raise PydanticCustomError(
                "evidence_query_too_long",
                "Keep search query within 256 UTF-8 bytes.",
                {"field": "query"},
            )
        _validate_byte_range(self.byte_range)
        return self


class ReadEvidenceAction(StrictModel):
    """Restore a capture. Omit byte and line selectors to let the Host deliver it in windows."""

    model_config = {"json_schema_extra": {
        "not": {"required": ["line", "byte_range"],
                "properties": {"line": {"type": "integer"}, "byte_range": {"type": "array"}}},
    }}

    operation: Literal["restore"] = "restore"
    observation_ids: tuple[ObservationId, ...] = Field(min_length=1, max_length=1)
    stream: OutputStream | None = None
    byte_range: tuple[Offset, Offset] | None = Field(
        default=None,
        description=f"Half-open byte interval [start,end), at most {MAX_WINDOW_BYTES} bytes. Omit for the first window; use next_byte for the remainder.",
    )
    line: int | None = Field(default=None, ge=1, description="One-based location. Omit when using byte_range.")
    before: int = Field(default=0, ge=0, le=100)
    after: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def check_read(self) -> Self:
        if self.byte_range is not None and self.line is not None:
            raise PydanticCustomError(
                "evidence_read_window_conflict",
                "Provide either byte_range or line (not both) when reading an observation.",
                {"field": "byte_range"},
            )
        if self.line is None and (self.before or self.after):
            raise PydanticCustomError(
                "evidence_read_context_requires_line",
                "before/after context lines are only allowed with line, not byte_range.",
                {"field": "before" if self.before else "after"},
            )
        return self
