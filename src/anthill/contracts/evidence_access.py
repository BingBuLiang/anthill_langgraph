"""Model proposals and durable provenance for retained raw evidence."""

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.observations import OutputStream
from anthill.contracts.paths import PathGoal

ObservationId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Offset = Annotated[int, Field(strict=True, ge=0)]


class EvidenceAction(StrictModel):
    operation: Literal[
        "list_observations", "search", "read", "retain", "selected", "get_evidence",
        "get_relation", "list_relations", "reconstruct_path",
    ]
    path_goal: PathGoal | None = None
    observation_ids: tuple[ObservationId, ...] = Field(default=(), max_length=4)
    stream: OutputStream | None = None
    query: str | None = Field(default=None, min_length=1, max_length=256)
    byte_range: tuple[Offset, Offset] | None = None
    line: int | None = Field(default=None, ge=1)
    before: int = Field(default=0, ge=0, le=100)
    after: int = Field(default=0, ge=0, le=100)
    device: str | None = Field(default=None, max_length=120)
    capability: str | None = Field(default=None, max_length=120)
    vrf: str | None = Field(default=None, max_length=120)
    afi_safi: str | None = Field(default=None, max_length=120)
    table: str | None = Field(default=None, max_length=120)
    section: str | None = Field(default=None, max_length=120)
    archive_status: str | None = Field(default=None, max_length=30)
    cursor: str | None = Field(default=None, max_length=80)
    receipt_id: str | None = Field(default=None, max_length=80)
    span_id: str | None = Field(default=None, max_length=100)
    relation_type: str | None = Field(default=None, max_length=100)
    relation_ref: str | None = Field(default=None, max_length=400)
    evidence_id: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def check_action(self) -> Self:
        allowed = {
            "list_observations": {
                "device", "capability", "vrf", "afi_safi", "table", "section",
                "archive_status", "stream", "cursor",
            },
            "search": {"observation_ids", "stream", "query", "byte_range", "cursor"},
            "read": {"observation_ids", "stream", "byte_range", "line", "before", "after"},
            "retain": {"receipt_id", "byte_range"},
            "selected": {"span_id"},
            "get_evidence": {"evidence_id"},
            "reconstruct_path": {"path_goal"},
            "get_relation": {"relation_ref", "cursor"},
            "list_relations": {"device", "relation_type", "cursor"},
        }[self.operation]
        active = self.model_dump(exclude_defaults=True, exclude={"operation"}).keys()
        if active - allowed:
            raise ValueError("fields do not match evidence operation")
        if self.operation == "read" and (
            len(self.observation_ids) != 1 or self.stream is None
            or (self.line is None) == (self.byte_range is None)
            or (self.line is None and (self.before or self.after))
        ):
            raise ValueError("read requires one observation, stream and byte range or line")
        if self.operation == "search" and (
            not self.observation_ids or len(set(self.observation_ids)) != len(self.observation_ids)
            or self.stream is None or self.query is None
            or len(self.query.encode("utf-8")) > 256
        ):
            raise ValueError("search needs distinct observations, a stream and bounded UTF-8 query")
        if self.operation == "retain" and not self.receipt_id:
            raise ValueError("retain requires a delivered receipt")
        if self.operation == "selected" and not self.span_id:
            raise ValueError("selected requires span_id")
        if self.operation == "get_relation" and not self.relation_ref:
            raise ValueError("get_relation requires relation_ref")
        if self.operation == "get_evidence" and not self.evidence_id:
            raise ValueError("get_evidence requires evidence_id")
        if self.byte_range is not None and not 0 <= self.byte_range[0] < self.byte_range[1]:
            raise ValueError("provide a nonempty half-open byte range")
        return self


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

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if not 0 < self.end_byte - self.start_byte <= 2048:
            raise ValueError("invalid retained byte range")
        return self
