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


_SOURCES = (
    "Cite current authorized Evidence IDs for excerpts you have read. "
    "An observation ID is valid only when it resolves to "
    "one current delivered source. For task:question use basis unresolved and explain the gap in note."
)


# Defer only the array elements: one malformed item must not discard its valid siblings.
class RecordTopology(StrictModel):
    """Record network objects and directed relationships as you discover them.
    Supply at least one node or relation. All items share sources, basis and note;
    submit direct observations and inferences separately. Reuse existing node IDs.
    Matching records merge automatically. Use correct_topology to fix errors.
    Check changes by path for IDs and outcomes. UPDATED or UNCHANGED accepts the
    batch. PARTIAL keeps valid items; retry only failed items. FAILED accepts none.

    Observed device and interface:
    {"sources":["E1"],"basis":"observed","nodes":[{"id":"R1","type":"device"},{"id":"R1:GE0/0/1","type":"interface","properties":{"name":"GE0/0/1"}}],"relations":[{"source":"R1","relation":"has_interface","target":"R1:GE0/0/1"}]}
    Inferred link between visible nodes:
    {"sources":["E2","E3"],"basis":"inferred","note":"Both interfaces use the same /31 subnet.","relations":[{"source":"R1:GE0/0/1","relation":"peer_of","target":"R2:GE0/0/2"}]}
    Unconfirmed device mentioned in the task:
    {"sources":["task:question"],"basis":"unresolved","note":"R3 is named in the question but has not been observed.","nodes":[{"id":"R3","type":"device"}]}
    """

    sources: list[Text] = Field(
        min_length=1,
        description=(
            "Cite authorized Evidence IDs (e.g. E1) for excerpts you have read. "
            "Use an observation ID (e.g. O3) only if it identifies exactly one current "
            "Evidence excerpt delivered to you. Do not cite raw window references. "
            "For task:question use basis unresolved and explain the gap in note."
        ),
    )
    basis: Basis = Field(
        description="Use observed for explicit facts, inferred for deductions, or unresolved for unconfirmed structure.",
    )
    note: str | None = Field(None, description="Explain the inference or uncertainty. A nonblank gap description is required for task:question.")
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


class CorrectionTarget(StrictModel):
    node_id: Text | None = Field(None, description="Target node ID; mutually exclusive with relation_id.")
    relation_id: Text | None = Field(None, description="Target relation ID; mutually exclusive with node_id.")

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if (len(self.model_fields_set & {"node_id", "relation_id"}) != 1
                or (self.node_id is None and self.relation_id is None)):
            raise PydanticCustomError("correction_target", "Supply exactly one of node_id or relation_id.")
        return self


class ReplaceProperty(CorrectionTarget):
    action: Literal["replace_property"] = Field(description="Replace one property, keeping the node or relation.")
    property: str = Field(description="Exact name of the property to correct.")
    value: Annotated[Any, AfterValidator(_json)] = Field(description="Corrected JSON value for this property only.")
    sources: list[Text] = Field(min_length=1, description=_SOURCES)
    basis: Basis = Field(description="Use observed for direct evidence, inferred for a deduction, unresolved for uncertainty.")
    note: str | None = Field(None, description="Optional explanation of the inference or remaining uncertainty.")


class RetractProperty(CorrectionTarget):
    action: Literal["retract_property"] = Field(description="Withdraw one property without withdrawing its node or relation.")
    property: str = Field(description="Exact name of the property to withdraw.")
    reason: Text = Field(description="Explain why this property is no longer reliable.")


class Retract(CorrectionTarget):
    action: Literal["retract"] = Field(description="Withdraw the entire node or relation, not just one property.")
    reason: Text = Field(description="Explain why the whole node or relation is invalid.")


Correction = Annotated[ReplaceProperty | RetractProperty | Retract, Field(discriminator="action")]
_correction = TypeAdapter(Correction)


class CorrectTopology(StrictModel):
    """Correct existing topology in order. Each item has its own evidence or reason.
    PARTIAL keeps successful edits; retry only failed items."""

    corrections: list[SkipValidation[Correction]] = Field(
        min_length=1, description="Corrections applied in order, each with its own target and evidence or reason.",
    )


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


def compile_correct_topology(proposal: CorrectTopology) -> list[CompiledItem]:
    """Compile in input order; replacement operations retain their own unbound sources.

    The execution layer must bind each replacement's sources independently before
    applying it, and report binding errors at the corresponding item path.
    """
    items = []
    for index, raw in enumerate(proposal.corrections):
        path = f"corrections[{index}]"
        try:
            row = _correction.validate_python(raw)
        except ValidationError as exc:
            issue = exc.errors(include_input=False, include_url=False)[0]
            loc = list(issue["loc"])
            if loc and loc[0] in ("replace_property", "retract_property", "retract"):
                loc.pop(0)
            suffix = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc)
            items.append(CompiledItem(path, None, {
                "path": path + suffix, "code": "INVALID_ITEM",
                "detail": issue["msg"], "guidance": "Correct this item using the documented fields.",
            }))
            continue
        if isinstance(row, ReplaceProperty):
            support = {"sources": row.sources, "basis": row.basis, "note": row.note}
            if row.node_id is not None:
                op = ReviseProperty(node_id=row.node_id, property=row.property, value=row.value, **support)
            else:
                op = ReviseEdge(edge_id=row.relation_id, property=row.property, value=row.value, **support)
        else:
            target = {"property": row.property} if isinstance(row, RetractProperty) else {}
            if row.node_id is not None:
                op = RetractNode(retract_node=row.node_id, reason=row.reason, **target)
            else:
                op = RetractEdge(retract_edge=row.relation_id, reason=row.reason, **target)
        items.append(CompiledItem(path, op))
    # A node withdrawal depends on requested relation withdrawals in the batch.
    # Execution order may differ, but diagnostics retain the Agent's input order.
    items = sorted(items, key=lambda item: 0 if isinstance(item.operation, RetractEdge)
                    and item.operation.property is None else 1)
    return items
