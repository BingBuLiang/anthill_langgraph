"""Agent-facing topology proposals. Bind sources in the Host before applying any item."""

from collections import defaultdict
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import (
    AfterValidator,
    Field,
    SkipValidation,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticCustomError

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel
from anthill.topology.pool import (
    AddEdge,
    Operation,
    RetractEdge,
    RetractNode,
    ReviseEdge,
    ReviseProperty,
    UpsertNode,
    canonical,
)


def _json(value):
    canonical(value)
    return value


Basis = Literal["observed", "inferred", "unresolved"]
Properties = Annotated[dict[str, Any], AfterValidator(_json)]


class Discovery(StrictModel):
    id: Text = Field(description="Stable node ID. Reuse the recorded ID for the same object.")
    type: Text = Field(description="Object type, consistent with any existing node.")
    properties: Properties = Field(
        default_factory=dict, description="JSON properties supported by the cited sources.",
    )


class Relation(StrictModel):
    source: Text = Field(description="Source node ID.")
    relation: Text = Field(description="Directed relationship name.")
    target: Text = Field(description="Target node ID.")
    properties: Properties = Field(
        default_factory=dict, description="JSON properties supported by the cited sources.",
    )


class PropertyTarget(StrictModel):
    node_id: Text = Field(description="Existing node ID.")
    property: str = Field(description="Exact property key.")


class PropertyReplacement(PropertyTarget):
    value: Annotated[Any, AfterValidator(_json)] = Field(description="New JSON value.")


class RelationPropertyTarget(StrictModel):
    relation_id: Text = Field(description="Existing edge ID.")
    property: str = Field(description="Exact property key.")


class RelationReplacement(RelationPropertyTarget):
    value: Annotated[Any, AfterValidator(_json)] = Field(description="New JSON value.")


_SOURCES = (
    "Cite current authorized Evidence IDs for excerpts you have read. "
    "An observation ID is valid only when it resolves to "
    "one current delivered source. For task:question use basis unresolved and explain the gap in note."
)


# Defer only the array elements: one malformed item must not discard its valid siblings.
class RecordTopology(StrictModel):
    """Record discovered network objects and structural relationships using supporting
    observations. Record useful structural discoveries incrementally without waiting for
    a complete topology. Distinguish observed facts from inferred relationships. Existing
    objects and matching relationships are merged automatically. UPDATED or UNCHANGED
    accepts the batch. PARTIAL keeps valid items, so retry only failed items. FAILED
    accepts none. Check changes by path for IDs and outcomes."""

    sources: list[Text] = Field(
        min_length=1,
        description=(
            "Cite authorized Evidence IDs. For observed or inferred facts, "
            "use excerpts you have read. "
            "Raw window: references are invalid. An observation ID (e.g. O3) works only "
            "when it resolves to exactly one current delivered Evidence ID. "
            "For task:question use basis unresolved and explain the gap in note."
        ),
    )
    basis: Basis = Field(
        description="Distinguish direct observations, inferences and unresolved structure.",
    )
    note: str | None = Field(None, description="Explain uncertainty. Required when citing task:question.")
    nodes: list[SkipValidation[Discovery]] = Field(
        default_factory=list, description="Objects to add or merge. Supply nodes or relations.",
    )
    relations: list[SkipValidation[Relation]] = Field(
        default_factory=list, description="Links between visible nodes or nodes in this batch.",
    )

    @model_validator(mode="after")
    def check_batch(self) -> Self:
        if not self.nodes and not self.relations:
            raise PydanticCustomError("topology_empty_record", "Supply a node or relation.")
        return self


class CorrectTopology(StrictModel):
    """Correct existing topology instead of merging discoveries. Replace named node
    properties or named edge properties, or retract items. Check changes by path.
    PARTIAL keeps valid edits. Retry only failed items. FAILED accepts none."""

    sources: list[Text] = Field(
        default_factory=list, description="Required for replacements. " + _SOURCES,
    )
    basis: Basis | None = Field(None, description="Required for replacements.")
    note: str | None = Field(None, description="Explain uncertainty. Required when citing task:question.")
    reason: Text | None = Field(None, description="Required for retractions.")
    replace_properties: list[SkipValidation[PropertyReplacement]] = Field(
        default_factory=list, description="Replace all existing values of each named property."
    )
    replace_relation_properties: list[SkipValidation[RelationReplacement]] = Field(
        default_factory=list, description="Replace each named relation property."
    )
    retract_relation_properties: list[SkipValidation[RelationPropertyTarget]] = Field(
        default_factory=list, description="Relation properties to remove."
    )
    retract_relations: list[SkipValidation[Text]] = Field(
        default_factory=list, description="Edge IDs to retract.",
    )
    retract_properties: list[SkipValidation[PropertyTarget]] = Field(
        default_factory=list, description="Node properties to remove.",
    )
    retract_nodes: list[SkipValidation[Text]] = Field(
        default_factory=list, description="Node IDs to retract after removing active edges.",
    )

    @model_validator(mode="after")
    def check_batch(self) -> Self:
        replace = self.replace_properties or self.replace_relation_properties
        retract = (self.retract_relations or self.retract_properties or self.retract_nodes
                   or self.retract_relation_properties)
        if not replace and not retract:
            raise PydanticCustomError("topology_empty_correction", "Supply an edit or retraction.")
        if replace and not self.sources:
            raise PydanticCustomError("topology_sources_required", "Replacements need sources.")
        if replace and not self.basis:
            raise PydanticCustomError("topology_basis_required", "Supply basis for replacements.")
        if retract and not self.reason:
            raise PydanticCustomError("topology_reason_required", "Supply reason for retractions.")
        return self


class CompiledItem(NamedTuple):
    path: str
    operation: Operation | None
    error: dict[str, str] | None = None


_ref = TypeAdapter(Text)


def _compile(field, entries, model, build):
    for index, raw in enumerate(entries):
        path = f"{field}[{index}]"
        try:
            value = model.model_validate(raw) if model else _ref.validate_python(raw)
        except ValidationError as exc:
            issue = exc.errors(include_input=False, include_url=False)[0]
            extra = issue["type"] == "extra_forbidden"
            key = issue["loc"][0] if issue["loc"] and not extra else None
            if extra:
                detail, hint = "Unexpected field.", "Remove fields not in this item's schema."
            elif key in ("properties", "value"):
                expected = "a JSON object" if key == "properties" else "a JSON value"
                detail, hint = f"Expected {expected}.", f"Supply {expected} with finite numbers."
            elif key or not model:
                detail, hint = "Missing or invalid text.", "Supply a non-empty string."
            else:
                detail, hint = "Expected an object.", "Use the named fields for this item."
            yield CompiledItem(path, None, {
                "path": f"{path}.{key}" if key else path,
                "code": "INVALID_ITEM", "detail": detail, "guidance": hint,
            })
        else:
            yield CompiledItem(path, build(value))


def _targets(op):
    """Only compare explicit, mutually exclusive edits. Discovery values may coexist."""
    if isinstance(op, UpsertNode):
        yield ("node", op.id), op.type
    elif isinstance(op, (ReviseProperty, RetractNode)):
        yield ("node", op.node_id), op.property is None
        if op.property is not None:
            value = canonical(op.value) if isinstance(op, ReviseProperty) else None
            yield ("property", op.node_id, op.property), value
    elif isinstance(op, (ReviseEdge, RetractEdge)):
        yield ("relation", op.edge_id), op.property is None
        if op.property is not None:
            value = canonical(op.value) if isinstance(op, ReviseEdge) else None
            yield ("relation_property", op.edge_id, op.property), value


def _check_conflicts(items: list[CompiledItem]) -> list[CompiledItem]:
    # Check the whole batch before execution so order cannot silently choose a winner.
    targets = defaultdict(set)
    for item in items:
        for target, edit in _targets(item.operation):
            targets[target].add(edit)
    for index, item in enumerate(items):
        if any(len(targets[key]) > 1 for key, _ in _targets(item.operation)):
            discovery = isinstance(item.operation, UpsertNode)
            items[index] = CompiledItem(item.path, None, {
                "path": item.path + ".type" if discovery else item.path,
                "code": "NODE_TYPE_CONFLICT" if discovery else "CONFLICTING_CORRECTIONS",
                "detail": "Conflicting changes to the same target in this batch.",
                "guidance": "Use one type per node ID." if discovery
                else "Submit one consistent correction per target.",
            })
    return items


def compile_record_topology(
    proposal: RecordTopology, *, sources: list[str] | None = None,
) -> list[CompiledItem]:
    support: dict[str, Any] = {
        "sources": proposal.sources if sources is None else sources,
        "basis": proposal.basis, "note": proposal.note,
    }
    return _check_conflicts([
        *_compile("nodes", proposal.nodes, Discovery,
                  lambda node: UpsertNode(**node.model_dump(), **support)),
        *_compile("relations", proposal.relations, Relation,
                  lambda edge: AddEdge(**edge.model_dump(), **support)),
    ])


def compile_correct_topology(
    proposal: CorrectTopology, *, sources: list[str] | None = None,
) -> list[CompiledItem]:
    support: dict[str, Any] = {
        "sources": proposal.sources if sources is None else sources,
        "basis": proposal.basis, "note": proposal.note,
    }
    items = [
        *_compile("replace_properties", proposal.replace_properties, PropertyReplacement,
                  lambda row: ReviseProperty(**row.model_dump(), **support)),
        *_compile("replace_relation_properties", proposal.replace_relation_properties,
                  RelationReplacement, lambda row: ReviseEdge(
                      edge_id=row.relation_id, property=row.property, value=row.value, **support)),
    ]
    if (reason := proposal.reason) is None:
        return _check_conflicts(items)
    return _check_conflicts([
        *items,
        *_compile("retract_relation_properties", proposal.retract_relation_properties,
                  RelationPropertyTarget, lambda row: RetractEdge(
                      retract_edge=row.relation_id, property=row.property, reason=reason)),
        *_compile("retract_relations", proposal.retract_relations, None,
                  lambda ref: RetractEdge(retract_edge=ref, reason=reason)),
        *_compile("retract_properties", proposal.retract_properties, PropertyTarget,
                  lambda row: RetractNode(
                      retract_node=row.node_id, property=row.property, reason=reason)),
        *_compile("retract_nodes", proposal.retract_nodes, None,
                  lambda ref: RetractNode(retract_node=ref, reason=reason)),
    ])
