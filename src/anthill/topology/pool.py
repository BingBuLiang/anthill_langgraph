"""Case-local open property graph. Only explicit operations change knowledge."""

import json
from ipaddress import ip_address
from math import isfinite
from typing import Annotated, Any, Literal, Self

from pydantic import Field, SkipValidation, StrictInt, TypeAdapter, field_validator, model_validator

from pydantic.json_schema import SkipJsonSchema

from anthill.contracts.base import StrictModel, ProposalText as Text


def canonical(value):
    """Canonical JSON, including numeric equality without coercing booleans."""
    def normalize(item):
        if item is None or type(item) in (bool, str, int):
            return item
        if type(item) is float and isfinite(item):
            return int(item) if item.is_integer() else item
        if type(item) is list:
            return [normalize(v) for v in item]
        if type(item) is dict and all(type(k) is str for k in item):
            return {k: normalize(v) for k, v in item.items()}
        raise ValueError("Expected finite JSON values and string keys.")

    return json.dumps(normalize(value), sort_keys=True, separators=(",", ":"))


class Support(StrictModel):
    sources: list[Text] = Field(min_length=1)
    basis: Literal["observed", "inferred", "unresolved"]
    note: str | None = None

    @field_validator("note")
    @classmethod
    def empty_note(cls, note):
        return note or None

    @field_validator("sources")
    @classmethod
    def unique(cls, refs):
        return list(dict.fromkeys(refs))


class ValueRecord(Support):
    value: Any

    @field_validator("value")
    @classmethod
    def json_value(cls, value):
        canonical(value)
        return value


class Node(StrictModel):
    id: Text
    type: Text
    properties: dict[str, list[ValueRecord]] = Field(default_factory=dict)
    supports: list[Support] = Field(min_length=1)
    retracted: bool = False
    reason: Text | None = None


class Property(StrictModel):
    value: Any
    supports: list[Support] = Field(min_length=1)

    @field_validator("value")
    @classmethod
    def json_value(cls, value):
        canonical(value)
        return value


class Edge(StrictModel):
    id: str = Field(pattern=r"^e[1-9][0-9]*$")
    source: Text
    relation: Text
    target: Text
    properties: dict[str, Property] = Field(default_factory=dict)
    supports: list[Support] = Field(min_length=1)
    retracted: bool = False
    reason: Text | None = None

    def key(self):
        values = {key: prop.value for key, prop in self.properties.items()}
        return self.source, self.relation, self.target, canonical(values)


class UpsertNode(Support):
    id: Text
    type: Text
    properties: dict[str, Any] = Field(default_factory=dict)


class AddEdge(Support):
    source: Text
    relation: Text
    target: Text
    properties: dict[str, Any] = Field(default_factory=dict)


class ReviseProperty(ValueRecord):
    node_id: Text
    property: str


class ReviseEdge(Support):
    edge_id: Text
    property: str
    value: Any

    @field_validator("value")
    @classmethod
    def json_value(cls, value):
        canonical(value)
        return value


class RetractNode(StrictModel):
    node_id: Text = Field(alias="retract_node")
    property: str | SkipJsonSchema[None] = None
    reason: Text

    @field_validator("property")
    @classmethod
    def explicit_key(cls, key):
        if key is None:
            raise ValueError("Specify a property name or omit property to retract the node")
        return key


class RetractEdge(StrictModel):
    edge_id: Text = Field(alias="retract_edge")
    property: str | SkipJsonSchema[None] = None
    reason: Text

    @field_validator("property")
    @classmethod
    def explicit_key(cls, key):
        if key is None:
            raise ValueError("Specify a property name or omit property to retract the edge")
        return key


type Operation = UpsertNode | AddEdge | ReviseProperty | ReviseEdge | RetractNode | RetractEdge
operation = TypeAdapter(Operation)


class Changes(StrictModel):
    operations: list[SkipValidation[Operation]] = Field(min_length=1)


class Query(StrictModel):
    """Find visible nodes and edges by exact ID, relation or IP property.
    Check truncated. Extra endpoints may have only ID and type.
    No match does not establish absence."""

    purpose: Text = Field(
        max_length=1600, description="What should these topology relationships clarify and why?",
    )
    node: Text | SkipJsonSchema[None] = Field(None, description="Exact node ID or relation endpoint.")
    address: Text | SkipJsonSchema[None] = Field(None, description="IP address to match against properties.")
    relation: Text | SkipJsonSchema[None] = Field(None, description="Exact relation name.")
    limit: Annotated[StrictInt, Field(ge=1, le=200)] = Field(
        50, description="Maximum full nodes and edges per group, default 50.",
    )

    @field_validator("node", "address", "relation", mode="before")
    @classmethod
    def omit_optional_filter(cls, value):
        if value is None:
            raise ValueError("Omit optional filters instead of supplying null.")
        return value

    @field_validator("address")
    @classmethod
    def valid_address(cls, value):
        if value is not None:
            ip_address(value)
        return value


def merge(rows, incoming):
    for i, row in enumerate(rows):
        if row.basis != incoming.basis or row.note != incoming.note:
            continue
        if isinstance(row, ValueRecord) and canonical(row.value) != canonical(incoming.value):
            continue
        sources = list(dict.fromkeys(row.sources + incoming.sources))
        return [*rows[:i], row.model_copy(update={"sources": sources}), *rows[i+1:]]
    return [*rows, incoming]


def content(entity):
    data = entity.model_dump(mode="json", exclude_defaults=True)
    if not entity.properties:
        data.pop("properties", None)
    return data


class TargetUnavailable(ValueError):
    """An edit needs a target or property that is absent or not visible."""


class TopologyPool(StrictModel):
    case_id: Text
    nodes: dict[str, Node] = Field(default_factory=dict)
    edges: dict[str, Edge] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        keys = set()
        for name, node in self.nodes.items():
            if node.id != name:
                raise ValueError("Node ID mismatch")
        for name, edge in self.edges.items():
            if edge.id != name or any(ref not in self.nodes for ref in (edge.source, edge.target)):
                raise ValueError("Invalid edge identity or endpoint")
            key = edge.key()
            if not edge.retracted:
                if key in keys or self.nodes[edge.source].retracted or self.nodes[edge.target].retracted:
                    raise ValueError("Duplicate edge or withdrawn endpoint")
                keys.add(key)
        return self

    def apply(self, item: Operation, *, visible=None):
        """Validate before the single dictionary assignment for each operation."""
        active = {e.key(): e.id for e in self.edges.values() if not e.retracted}
        old = None
        if isinstance(item, Support):
            support = Support(sources=item.sources, basis=item.basis, note=item.note)
        if isinstance(item, UpsertNode):
            canonical(item.properties)
            node = self.nodes.get(item.id)
            if node and visible and item.id not in visible.nodes and (
                not node.retracted or node.type != item.type
            ):
                raise TargetUnavailable("Node unavailable")
            if node and node.type != item.type:
                return {
                    "ok": False, "code": "NODE_TYPE_CONFLICT", "id": node.id,
                    "existing_type": node.type,
                    "detail": "Reuse the existing type for this ID. Describe a role in properties, "
                              "or use a distinct ID for a different entity.",
                }
            if node is None or node.retracted:
                node = Node(id=item.id, type=item.type, supports=[support])
            props = node.properties.copy()
            for key, value in item.properties.items():
                record = ValueRecord(value=value, **support.model_dump())
                props[key] = merge(props.get(key, []), record)
            entity = node.model_copy(update={"properties": props, "supports": merge(node.supports, support)})
        elif isinstance(item, AddEdge):
            missing = [key for key in dict.fromkeys((item.source, item.target))
                       if key not in (visible or self).nodes or self.nodes[key].retracted]
            if missing:
                return {"ok": False, "code": "MISSING_ENDPOINT", "missing": missing}
            key = item.source, item.relation, item.target, canonical(item.properties)
            if ref := active.get(key):
                edge = self.edges[ref]
                if visible and ref not in visible.edges:
                    raise TargetUnavailable("Edge unavailable")
                properties = {k: prop.model_copy(update={"supports": merge(prop.supports, support)})
                              for k, prop in edge.properties.items()}
                entity = edge.model_copy(update={"supports": merge(edge.supports, support),
                                                 "properties": properties})
            else:
                number = max((int(k[1:]) for k in self.edges), default=0) + 1
                properties = {k: Property(value=value, supports=[support])
                              for k, value in item.properties.items()}
                entity = Edge(id=f"e{number}", source=item.source, relation=item.relation,
                              target=item.target, properties=properties, supports=[support])
        else:
            is_edge = isinstance(item, (ReviseEdge, RetractEdge))
            retract = isinstance(item, (RetractNode, RetractEdge))
            key = item.edge_id if is_edge else item.node_id
            current = (self.edges if is_edge else self.nodes).get(key)
            if not current:
                raise TargetUnavailable(f"Unknown target: {key}")
            if current.retracted:
                if retract and item.property is None:
                    return {"ok": True, "id": key, "changed": False}
                raise TargetUnavailable(f"Retracted target: {key}")
            shown = (visible.edges if is_edge else visible.nodes).get(key) if visible else current
            if not shown:
                raise TargetUnavailable("Target unavailable")
            if is_edge and item.property is not None:
                prop = item.property
                if (prop not in current.properties or prop not in shown.properties
                        or current.properties[prop] != shown.properties[prop]):
                    raise TargetUnavailable(f"Unknown or unavailable property: {prop}")
                props = current.properties.copy()
                old = props.pop(prop).model_dump(exclude_none=False)
                if not retract:
                    props[prop] = Property(value=item.value, supports=[support])
                entity = current.model_copy(update={"properties": props})
                if (other := active.get(entity.key())) and other != key:
                    if visible and other not in visible.edges:
                        raise TargetUnavailable("Edge unavailable")
                    return {"ok": False, "code": "DUPLICATE_EDGE", "existing_id": other}
            elif not is_edge and item.property is not None:
                prop = item.property
                if prop not in current.properties or current.properties[prop] != shown.properties.get(prop):
                    raise TargetUnavailable(f"Unknown or unavailable property: {prop}")
                props = current.properties.copy()
                old = [v.model_dump(exclude_none=False) for v in props.pop(prop)]
                if not retract:
                    props[prop] = [ValueRecord(value=item.value, **support.model_dump())]
                entity = current.model_copy(update={"properties": props})
            else:
                if current != shown:
                    raise TargetUnavailable("Target has unavailable sources")
                old = content(current)
                if retract:
                    if not is_edge:
                        links = sorted((e.id for e in self.edges.values() if not e.retracted
                                        and key in (e.source, e.target)), key=lambda x: int(x[1:]))
                        if links:
                            return {"ok": False, "code": "ACTIVE_EDGES",
                                    "edges": [i for i in links if not visible or i in visible.edges]}
                    entity = current.model_copy(update={"retracted": True, "reason": item.reason})
                else:
                    raise ValueError("Unsupported topology operation")
        table = self.edges if isinstance(entity, Edge) else self.nodes
        changed = canonical(content(entity)) != canonical(content(table[entity.id])) if entity.id in table else True
        if changed:
            table[entity.id] = entity
        return {"ok": True, "id": entity.id, "changed": changed, **({"old": old} if old is not None else {})}

    def citation_basis(self):
        from anthill.topology.versions import entity_ref
        return {entity_ref(kind, key): content(row)
                for kind, rows in (("node", self.nodes), ("edge", self.edges))
                for key, row in rows.items() if not row.retracted}
