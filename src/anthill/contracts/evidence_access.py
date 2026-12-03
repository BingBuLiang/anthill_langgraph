"""Model proposals and durable provenance for retained raw evidence."""

from typing import Annotated, Literal, Self

from pydantic import Field, RootModel, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.observations import OutputStream
from anthill.contracts.paths import PathGoal

ObservationId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Offset = Annotated[int, Field(strict=True, ge=0)]


def _validate_byte_range(byte_range: tuple[int, int] | None) -> None:
    if byte_range is not None and not 0 <= byte_range[0] < byte_range[1]:
        raise PydanticCustomError(
            "evidence_invalid_byte_range",
            "Provide a non-empty half-open byte_range [start, end) with 0 <= start < end.",
            {"field": "byte_range"},
        )


class ListObservationsAction(StrictModel):
    operation: Literal["list_observations"] = "list_observations"
    device: str | None = Field(default=None, max_length=120)
    capability: str | None = Field(default=None, max_length=120)
    vrf: str | None = Field(default=None, max_length=120)
    afi_safi: str | None = Field(default=None, max_length=120)
    table: str | None = Field(default=None, max_length=120)
    section: str | None = Field(default=None, max_length=120)
    archive_status: str | None = Field(default=None, max_length=30)
    stream: OutputStream | None = None
    cursor: str | None = Field(default=None, max_length=80)


class SearchEvidenceAction(StrictModel):
    """Find matching bounded windows in the Evidence Pool without reading a device."""

    operation: Literal["search"] = "search"
    observation_ids: tuple[ObservationId, ...] = Field(min_length=1, max_length=4)
    stream: OutputStream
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
    """Read a known archive location. Supply exactly one of line and byte_range."""

    model_config = {"json_schema_extra": {
        "oneOf": [
            {"required": ["line"], "properties": {"line": {"type": "integer"}, "byte_range": {"type": "null"}}},
            {"required": ["byte_range"], "properties": {"byte_range": {"type": "array"}, "line": {"type": "null"}}},
        ],
    }}

    operation: Literal["read"] = "read"
    observation_ids: tuple[ObservationId, ...] = Field(min_length=1, max_length=1)
    stream: OutputStream
    byte_range: tuple[Offset, Offset] | None = Field(default=None, description="Nonempty half-open byte interval. Omit when using line.")
    line: int | None = Field(default=None, ge=1, description="One-based location. Omit when using byte_range.")
    force_reproject: bool = False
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
        if self.byte_range is None and self.line is None:
            raise PydanticCustomError(
                "evidence_read_window_missing",
                "Provide either byte_range ([start, end)) or line (>= 1) for read.",
                {"field": "byte_range"},
            )
        if self.line is None and (self.before or self.after):
            raise PydanticCustomError(
                "evidence_read_context_requires_line",
                "before/after context lines are only allowed with line, not byte_range.",
                {"field": "before" if self.before else "after"},
            )
        return self


class SelectStructureAction(StrictModel):
    """Select the configuration block or JSON object containing a byte offset."""

    operation: Literal["select_structure"] = "select_structure"
    observation_ids: tuple[ObservationId, ...] = Field(min_length=1, max_length=1)
    stream: OutputStream
    kind: Literal["config_block", "json_object"]
    anchor_byte: Offset
    cursor: str | None = Field(default=None, max_length=80)


class RetainEvidenceAction(StrictModel):
    operation: Literal["retain"] = "retain"
    receipt_id: str = Field(min_length=1, max_length=80)
    byte_range: tuple[Offset, Offset] | None = None

    @model_validator(mode="after")
    def check_retain(self) -> Self:
        _validate_byte_range(self.byte_range)
        return self


class InspectMaterialAction(StrictModel):
    """View a Case reference. For raw material optionally select a stream or byte range."""

    operation: Literal["inspect"] = "inspect"
    ref: str = Field(min_length=1, max_length=400, description="Evidence, Observation, Span or Assessment reference.")
    stream: OutputStream | None = None
    byte_range: tuple[Offset, Offset] | None = None

    @model_validator(mode="after")
    def check_range(self) -> Self:
        _validate_byte_range(self.byte_range)
        return self


class QueryTopologyAction(StrictModel):
    """Look up committed or reported structural knowledge within the current scope."""
    operation: Literal["query_topology"] = "query_topology"
    mode: Literal[
        "LIST_DEVICES", "GET_RELATIONS", "GET_NEIGHBORS", "GET_DEPENDENCIES",
        "FIND_PATH", "GET_RELATION_DETAIL",
    ]
    device: str | None = Field(default=None, max_length=120)
    relation_type: str | None = Field(default=None, max_length=100)
    relation_ref: str | None = Field(default=None, max_length=400)
    path_goal: PathGoal | None = None
    cursor: str | None = Field(default=None, max_length=80)
    include_historical: bool = False

    @model_validator(mode="after")
    def validate_query(self) -> "QueryTopologyAction":
        if (self.mode == "GET_RELATION_DETAIL") != bool(self.relation_ref):
            raise PydanticCustomError(
                "evidence_topology_relation_selector",
                "Supply relation_ref for GET_RELATION_DETAIL. Omit it for other modes.",
                {"field": "relation_ref"},
            )
        if (self.mode == "FIND_PATH") != (self.path_goal is not None):
            raise PydanticCustomError(
                "evidence_topology_path_selector",
                "Supply path_goal for FIND_PATH. Omit it for other modes.",
                {"field": "path_goal"},
            )
        if self.mode == "GET_NEIGHBORS" and not self.device:
            raise PydanticCustomError(
                "evidence_topology_neighbor_selector",
                "Supply device for GET_NEIGHBORS.",
                {"field": "device"},
            )
        if self.mode in {"FIND_PATH", "GET_RELATION_DETAIL"} and (self.device or self.relation_type):
            raise PydanticCustomError(
                "evidence_topology_exclusive_selector",
                "For FIND_PATH or GET_RELATION_DETAIL, use its selector and omit extra filters.",
                {"field": "mode"},
            )
        if self.mode == "FIND_PATH" and (self.cursor or self.include_historical):
            raise PydanticCustomError(
                "evidence_topology_path_scope",
                "FIND_PATH searches current structural relationships. Omit cursor and include_historical.",
                {"field": "mode"},
            )
        if self.mode == "LIST_DEVICES" and (self.relation_type or self.include_historical):
            raise PydanticCustomError(
                "evidence_topology_inventory_filter",
                "For LIST_DEVICES, omit other filters or choose GET_RELATIONS.",
                {"field": "mode"},
            )
        return self


class GetReasoningGraphAction(StrictModel):
    operation: Literal["get_reasoning_graph"] = "get_reasoning_graph"
    refs: tuple[ObservationId, ...] = Field(
        min_length=1, max_length=4,
        description="Select committed hypothesis, goal, or assessment refs in the current case.",
    )


EvidenceActionUnion = Annotated[
    GetReasoningGraphAction
    | ListObservationsAction
    | SearchEvidenceAction
    | ReadEvidenceAction
    | SelectStructureAction
    | RetainEvidenceAction
    | InspectMaterialAction
    | QueryTopologyAction,
    Field(discriminator="operation"),
]


class EvidenceAction(RootModel[EvidenceActionUnion]):
    """Discriminated union of bounded EvidenceAccess operations."""

    @property
    def operation(self) -> str:
        return self.root.operation


class EvidenceSpan(StrictModel):
    """A retained raw slice. Semantic evidence continues to use EvidenceRecord."""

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
        if not 0 < self.end_byte - self.start_byte <= 2048:
            raise ValueError("invalid retained byte range")
        return self
