"""Public observation selectors. Authorization, delivery and paging belong to the Host."""

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.evidence.excerpts import ObservationId, Offset
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.network.raw_outputs import MAX_WINDOW_BYTES

# Classify recorded events only. These sets are not tool registrations.
OBSERVATION_READ_ACTIONS = frozenset({"restore_evidence", "read_observation"})
OBSERVATION_SEARCH_ACTIONS = frozenset({"search_evidence", "search_observations"})
CONTEXT_RECALL_ACTIONS = frozenset({"recall", "recall_context"})


class SearchObservations(StrictModel):
    """Locate literal text in archived stdout. Each page covers at most one observation. Follow
    next_cursor for more. Matches locate text for read_observation and cannot serve as
    citations."""

    observations: tuple[ObservationId, ...] = Field(
        min_length=1, max_length=4,
        description="Distinct observation IDs with archived stdout, in search order.",
    )
    query: str = Field(
        min_length=1, max_length=256, description="Literal text, up to 256 UTF-8 bytes."
    )
    cursor: str | None = Field(
        default=None, max_length=80,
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

    model_config = {"json_schema_extra": {
        "not": {"required": ["lines", "byte_range"],
                "properties": {"lines": {"type": "array"}, "byte_range": {"type": "array"}}},
    }}

    observation: ObservationId = Field(
        description="Observation ID for archived stdout, not an evidence or span reference.",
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

    @model_validator(mode="after")
    def one_window(self) -> Self:
        if self.lines is not None and self.byte_range is not None:
            raise PydanticCustomError(
                "evidence_read_window_conflict",
                "Provide either byte_range or lines (not both) when reading an observation.",
                {"field": "byte_range"},
            )
        return self


def compile_search_observations(proposal: SearchObservations) -> SearchEvidenceAction:
    return SearchEvidenceAction(
        observation_ids=proposal.observations, query=proposal.query, cursor=proposal.cursor
    )


def compile_read_observation(proposal: ReadObservation) -> ReadEvidenceAction:
    """Compile one window; the Host reports actual coverage against the original request."""
    if proposal.lines is None:
        return ReadEvidenceAction(
            observation_id=proposal.observation, byte_range=proposal.byte_range
        )
    start, end = proposal.lines
    # Anchor the first requested line. Centering could skip a long leading line when the
    # archive prioritizes its anchor. The existing reader allows at most 100 lines after it.
    return ReadEvidenceAction(
        observation_id=proposal.observation, line=start, after=min(end - start, 100)
    )


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction", "message"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description="Use message for a sent or received message_id (including REQUEST IDs), "
        "interaction for your own turn ID."
    )


class InspectEvidenceAction(StrictModel):
    """Inspect a current Evidence Fact by reference. Observation IDs and raw text spans are
    rejected."""

    ref: Annotated[str, StringConstraints(min_length=1)] = Field(
        description="Evidence Fact reference (E number or ev: ID).",
    )


class RecallEvidenceAction(StrictModel):
    """Recall an authorized message, interaction, symptom, observation metadata, topology or
    judgment. Follow next_cursor for more. Unavailable references grant no access."""

    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description=(
            "Message or request ID, own turn ID, symptom ID, observation ID or exact delivered "
            "version of a claim, hypothesis or topology item."
        ),
    )
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = Field(
        None, description="Use next_cursor from the previous page for the same ref.",
    )
