"""Public observation selectors. Authorization, delivery and paging belong to the Host."""

from typing import Annotated, Self

from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES

ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]
Offset = Annotated[int, Field(strict=True, ge=0)]

# Classify recorded events only. These sets are not tool registrations.
OBSERVATION_READ_ACTIONS = frozenset({"read_observation"})
OBSERVATION_SEARCH_ACTIONS = frozenset({"search_observations"})


class SearchObservations(StrictModel):
    """Locate literal text in archived stdout. Each page covers at most one observation. Follow
    next_cursor for more. Matches locate text for read_observation and cannot serve as
    citations."""

    observations: tuple[ObservationId, ...] = Field(
        min_length=1,
        max_length=4,
        description="Distinct O IDs (e.g. O1) with archived stdout, in search order.",
    )
    query: str = Field(
        min_length=1, max_length=256, description="Literal text, up to 256 UTF-8 bytes."
    )
    cursor: str | None = Field(
        default=None,
        max_length=80,
        description="Use next_cursor with the same ordered observations and query.",
    )

    @field_validator("observations")
    @classmethod
    def distinct(cls, refs):
        if len(set(refs)) != len(refs):
            raise PydanticCustomError(
                "evidence_duplicate_observations", "Use distinct observation references."
            )
        return refs

    @field_validator("query")
    @classmethod
    def bounded_query(cls, value):
        if len(value.encode("utf-8")) > 256:
            raise PydanticCustomError(
                "evidence_query_too_long", "Keep search query within 256 UTF-8 bytes."
            )
        return value


Line = Annotated[int, Field(strict=True, ge=1)]


class ReadObservation(StrictModel):
    """Read archived stdout by observation. Omit ranges for the next unseen window. Follow
    continuation for truncated text. ALREADY_VISIBLE returns no new text. Reuse the delivered material_ref or specify a range to restore it."""

    model_config = {
        "json_schema_extra": {
            "not": {
                "required": ["lines", "byte_range"],
                "properties": {"lines": {"type": "array"}, "byte_range": {"type": "array"}},
            },
        }
    }

    observation: ObservationId = Field(
        description="O ID (e.g. O1) for archived stdout, not an evidence or span reference.",
    )
    lines: tuple[Line, Line] | None = Field(
        default=None, description="One-based inclusive [start, end]. Omit when using byte_range."
    )
    byte_range: tuple[Offset, Offset] | None = Field(
        default=None, description=f"Exact half-open [start, end), at most {MAX_WINDOW_BYTES} bytes."
    )

    @field_validator("lines", "byte_range", mode="wrap")
    @classmethod
    def valid_range(cls, value, handler, info):
        if value is None:
            return None
        lines = info.field_name == "lines"
        try:
            start, end = handler(value)
        except ValidationError:
            pass
        else:
            if start < end or (lines and start == end):
                return start, end
        if lines:
            raise PydanticCustomError(
                "evidence_invalid_line_range",
                "Use an inclusive line range [start, end] with 1 <= start <= end.",
            )
        raise PydanticCustomError(
            "evidence_invalid_byte_range",
            "Provide a non-empty half-open byte_range [start, end) with 0 <= start < end.",
        )

    def line_selector(self) -> dict[str, int]:
        """Anchor the first requested line and leave any remaining lines for continuation."""
        if self.lines is None:
            raise ValueError("line selector required")
        first, last = self.lines
        return {"line": first, "before": 0, "after": min(last - first, 100)}

    @model_validator(mode="after")
    def one_window(self) -> Self:
        if self.lines is not None and self.byte_range is not None:
            raise PydanticCustomError(
                "evidence_read_window_conflict",
                "Provide either byte_range or lines (not both) when reading an observation.",
                {"field": "byte_range"},
            )
        return self


class InspectEvidenceAction(StrictModel):
    """Look up a delivered E reference. Returns its exact observation range. For a historical
    version, restores the original text for audit only. Never grants current citation rights."""

    ref: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")] = Field(
        description="An evidence ID previously delivered to you (e.g. E1). Use read_observation for O IDs.",
    )
