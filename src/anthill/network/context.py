"""Canonical nodes and edges for the current Case topology."""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from json import dumps
from typing import Self, overload

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.relations import (
    RELATION_SPECS,
    ROUTE_HINT_PREFIX,
    NetworkRelationType,
    OpenTopologyObject,
    OpenTopologyRelation,
    RelationInput,
    RelationOrigin,
    RouteHintItem,
    TopologyEdge,
    TopologyNode,
    TopologyObjectRef,
    TopologyRelationType,
    TopologySource,
    object_fingerprint,
    require_relation_endpoints,
)
from anthill.network.objects import validate_object

type MaterialAnchor = Callable[[str], VersionAnchor | None]
type ObservedAttributes = tuple[ObjectRef | RelationInput, dict[str, JsonValue], TopologySource]


@overload
def canonical_object(ref: ObjectRef) -> ObjectRef: ...


@overload
def canonical_object(ref: OpenTopologyObject) -> OpenTopologyObject: ...


def canonical_object(ref: TopologyObjectRef) -> TopologyObjectRef:
    """Normalize catalog identity; do not route OPEN through the global object catalog."""
    if isinstance(ref, OpenTopologyObject):
        return OpenTopologyObject.model_validate(ref.model_dump())
    if ref.object_type is ObjectType.INTERFACE and set(ref.identity) == {
        "reporter", "reported_device", "name",
    }:
        reporter = ref.identity["reporter"].strip().upper()
        reported = ref.identity["reported_device"].strip().upper()
        name = ref.identity["name"].strip()
        if not all((reporter, reported, name)):
            raise ContractViolation("TOPOLOGY_IDENTITY_BLANK")
        return ObjectRef(
            object_type=ref.object_type,
            identity={"reporter": reporter, "reported_device": reported, "name": name},
        )
    qualifiers = {
        ObjectType.VLAN: ("bridge_domain",),
        ObjectType.VRRP_INSTANCE: ("vrf",),
        ObjectType.BGP_PEER: ("instance",),
    }.get(ref.object_type, ())
    identity = {key: value for key, value in ref.identity.items() if key not in qualifiers}
    validated = validate_object(ObjectRef(object_type=ref.object_type, identity=identity))
    values = {
        key: str(value) for key, value in validated.model_dump(mode="json").items()
        if key in identity and value is not None
    }
    if "device" in values:
        values["device"] = values["device"].upper()
    values.update({key: ref.identity[key].strip() for key in qualifiers if key in ref.identity})
    if any(not value for value in values.values()):
        raise ContractViolation("TOPOLOGY_IDENTITY_BLANK")
    return ObjectRef(object_type=ref.object_type, identity=values)


def topology_id(kind: str, case_id: str, *identity: object) -> str:
    wire = dumps((case_id, identity), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"topology:{kind}:{sha256(wire.encode()).hexdigest()[:32]}"


def _sources(*values: TopologySource) -> tuple[TopologySource, ...]:
    keyed: dict[tuple[str, tuple[str, ...], str], TopologySource] = {}
    for item in values:
        guarantee = item.validation
        key = (
            item.origin.value, tuple(sorted(item.refs)),
            dumps(guarantee.model_dump(mode="json"), sort_keys=True)
            if guarantee is not None else "",
        )
        # The same material/guarantee does not gain another independent source
        # because a later tool call named it again.
        keyed.setdefault(key, item)
    return tuple(keyed[key] for key in sorted(keyed))


def _route_value(item: RouteHintItem) -> str:
    return item.value.model_dump_json(exclude_none=True)


def _route_items(value: JsonValue) -> tuple[RouteHintItem, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("route hints require a non-empty list of sourced records")
    rows = tuple(RouteHintItem.model_validate(item) for item in value)
    if len({_route_value(row) for row in rows}) != len(rows):
        raise ValueError("duplicate route record")
    return rows


def semantic_attributes(entity: TopologyNode | TopologyEdge) -> dict[str, JsonValue]:
    """Compare values, not inline supporting material, for investigation progress."""
    return semantic_attribute_values(entity.attributes)


def semantic_attribute_values(attributes: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Apply the same value-only comparison to an authorized query projection."""
    return {
        name: [row["value"] for row in value]
        if name.startswith(ROUTE_HINT_PREFIX) else value
        for name, value in attributes.items()
    }


def _check_route_target(node: TopologyNode, name: str, item: RouteHintItem) -> None:
    if (
        not name.startswith(ROUTE_HINT_PREFIX)
        or name.removeprefix(ROUTE_HINT_PREFIX) != item.value.routing_context
    ):
        raise ContractViolation("TOPOLOGY_ROUTE_CONTEXT_MISMATCH")
    if (
        node.object.object_type != (
            ObjectType.DEVICE if item.value.out_interface is None else ObjectType.INTERFACE
        )
        or (item.value.out_interface is not None
            and node.object.identity.get("name") != item.value.out_interface)
    ):
        raise ContractViolation("TOPOLOGY_ROUTE_INTERFACE_MISMATCH")


def _route_support_key(source: TopologySource) -> tuple[str, ...]:
    if source.validation is not None and source.validation.rule == "cli_route_record:v1":
        return tuple(sorted(source.validation.locators))
    if source.origin is RelationOrigin.OBSERVATION_DERIVED:
        return tuple(sorted(source.refs))
    return (source.origin.value, *sorted(source.refs))


def _route_supports(*values: TopologySource) -> tuple[TopologySource, ...]:
    by_record: dict[tuple[str, ...], TopologySource] = {}
    for value in values:
        by_record.setdefault(_route_support_key(value), value)
    return tuple(by_record.values())


def _edge_identity(
    kind: TopologyRelationType, open_semantics: OpenTopologyRelation | None,
) -> tuple[str, bool]:
    if kind == "OPEN" and open_semantics is not None:
        return open_semantics.semantic_key, True
    if isinstance(kind, NetworkRelationType) and open_semantics is None:
        return kind.value, RELATION_SPECS[kind].directed
    raise ValueError("only OPEN relationships require an open semantics descriptor")


def _check_endpoints(
    kind: TopologyRelationType, source: TopologyObjectRef, target: TopologyObjectRef,
) -> None:
    if kind == "OPEN":
        if object_fingerprint(source) == object_fingerprint(target):
            raise ValueError("a topology edge requires distinct endpoints")
        if any("reporter" in item.identity for item in (source, target)):
            raise ValueError("a report-local endpoint requires its canonical reporting relation")
        return
    if not isinstance(source, ObjectRef) or not isinstance(target, ObjectRef):
        raise ValueError("canonical relationships require canonical endpoints")
    require_relation_endpoints(kind, source, target)


def compare_sources(
    existing: Sequence[TopologySource], incoming: TopologySource, locate: MaterialAnchor,
) -> int:
    """Return the direction of a definite chronological update within one scope."""
    old = [locate(ref) for source in existing for ref in source.refs]
    new = [locate(ref) for ref in incoming.refs]
    if not old or any(anchor is None for anchor in (*old, *new)):
        return 0
    anchors = [anchor for anchor in (*old, *new) if anchor is not None]
    scopes = {
        (anchor.config_epoch, anchor.state_epoch, anchor.version_scope) for anchor in anchors
    }
    if len(scopes) != 1 or any(not value for value in next(iter(scopes))[:2]):
        return 0
    old_anchors, new_anchors = anchors[:len(old)], anchors[len(old):]
    if max(item.collection_ended_at or item.observed_at for item in old_anchors) < min(
        item.collection_started_at or item.observed_at for item in new_anchors
    ):
        return 1
    if max(item.collection_ended_at or item.observed_at for item in new_anchors) < min(
        item.collection_started_at or item.observed_at for item in old_anchors
    ):
        return -1
    return 0


def update_attributes(
    entity: TopologyNode | TopologyEdge, values: Mapping[str, tuple[JsonValue, TopologySource]],
    locate: MaterialAnchor,
) -> tuple[dict[str, JsonValue], dict[str, tuple[TopologySource, ...]], tuple[str, ...]]:
    attributes = dict(entity.attributes)
    bases = dict(entity.attribute_sources)
    conflicts = []
    for name, (value, source) in values.items():
        if name.startswith(ROUTE_HINT_PREFIX):
            raise ContractViolation("TOPOLOGY_ROUTE_HINT_REQUIRES_RECORD")
        old_sources = bases.get(name, ())
        if not old_sources:
            attributes[name], bases[name] = value, (source,)
        elif name in attributes and attributes[name] == value:
            newest = compare_sources(old_sources, source, locate)
            if newest == 1:
                bases[name] = (source,)
            elif newest == 0:
                bases[name] = _sources(*old_sources, source)
        else:
            newest = compare_sources(old_sources, source, locate)
            if newest == 1:
                attributes[name], bases[name] = value, (source,)
            elif newest == 0:
                attributes.pop(name, None)
                bases[name] = _sources(*old_sources, source)
                conflicts.append(name)
    return attributes, bases, tuple(conflicts)


class TopologyPool(StrictModel):
    """The Case's current structure, keyed by stable canonical identities."""

    case_id: str = Field(min_length=1)
    nodes: dict[str, TopologyNode] = Field(default_factory=dict)
    edges: dict[str, TopologyEdge] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        for key, node in self.nodes.items():
            if (
                key != node.id or canonical_object(node.object) != node.object
                or self.node_id(node.object) != key
            ):
                raise ValueError("topology node identity mismatch")
        for key, edge in self.edges.items():
            if key != edge.id or edge.source not in self.nodes or edge.target not in self.nodes:
                raise ValueError("topology edge identity or endpoint mismatch")
            source, target = self.endpoints(edge)
            _check_endpoints(edge.relation_type, source, target)
            if edge.open_semantics is not None and (
                OpenTopologyRelation.model_validate(edge.open_semantics.model_dump())
                != edge.open_semantics
            ):
                raise ValueError("noncanonical open relationship")
            if self.edge_id(
                edge.relation_type, edge.source, edge.target, open_semantics=edge.open_semantics,
            ) != key:
                raise ValueError("topology edge key mismatch")
        for entity in (*self.nodes.values(), *self.edges.values()):
            route_keys = {name for name in entity.attributes if name.startswith(ROUTE_HINT_PREFIX)}
            if (
                not entity.sources
                or not (entity.attributes.keys() - route_keys) <= entity.attribute_sources.keys()
                or any(
                    not name.strip() or not sources or name.startswith(ROUTE_HINT_PREFIX)
                    for name, sources in entity.attribute_sources.items()
                )
            ):
                raise ValueError("topology attributes require source references")
            if route_keys and not isinstance(entity, TopologyNode):
                raise ValueError("only local objects can report route hints")
            if isinstance(entity, TopologyNode):
                for name in route_keys:
                    try:
                        for item in _route_items(entity.attributes[name]):
                            _check_route_target(entity, name, item)
                    except ContractViolation as exc:
                        raise ValueError(str(exc)) from exc
        return self

    def fingerprints(self) -> dict[str, str]:
        """Compare current entities across a pass without retaining previous graph data."""
        return {
            row.id: sha256(dumps(
                row.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            for row in (*self.nodes.values(), *self.edges.values())
        }

    def changed_attributes(self, previous: Self) -> dict[str, list[str]]:
        changes = {}
        for table, old_table in ((self.nodes, previous.nodes), (self.edges, previous.edges)):
            for ref, entity in table.items():
                old = old_table.get(ref)
                fields = set(entity.attribute_sources) | entity.attributes.keys()
                if old is not None:
                    fields.update(old.attribute_sources.keys() | old.attributes.keys())
                    fields = {
                        name for name in fields
                        if entity.attribute_sources.get(name) != old.attribute_sources.get(name)
                        or entity.attributes.get(name) != old.attributes.get(name)
                        or (name in entity.attributes) != (name in old.attributes)
                    }
                if fields:
                    changes[ref] = sorted(fields)
        return changes

    def semantic_key(self, ref: str) -> tuple:
        """Order known graph objects without depending on Case-bound identities."""
        if ref in self.nodes:
            return "", object_fingerprint(self.nodes[ref].object)
        edge = self.edges[ref]
        endpoints = tuple(map(object_fingerprint, self.endpoints(edge)))
        if not edge.directed:
            endpoints = tuple(sorted(endpoints))
        return edge.semantic_relation, *endpoints

    def node_id(self, ref: TopologyObjectRef) -> str:
        return topology_id("node", self.case_id, object_fingerprint(ref))

    def edge_id(
        self, kind: TopologyRelationType, source: str, target: str, *,
        open_semantics: OpenTopologyRelation | None = None,
    ) -> str:
        meaning, directed = _edge_identity(kind, open_semantics)
        endpoints = (source, target) if directed else sorted((source, target))
        return topology_id("edge", self.case_id, meaning, *endpoints)

    def endpoints(self, edge: TopologyEdge) -> tuple[TopologyObjectRef, TopologyObjectRef]:
        return self.nodes[edge.source].object, self.nodes[edge.target].object

    def put_node(
        self, ref: TopologyObjectRef, material: TopologySource,
    ) -> TopologyNode:
        ref = canonical_object(ref)
        identity = self.node_id(ref)
        node = self.nodes.get(identity)
        sources = _sources(*node.sources, material) if node else (material,)
        updated = (
            node.model_copy(update={"sources": sources}) if node
            else TopologyNode(id=identity, object=ref, sources=sources)
        )
        self.nodes[identity] = updated
        return updated

    def put_edge(
        self, kind: TopologyRelationType, source: str, target: str, material: TopologySource, *,
        open_semantics: OpenTopologyRelation | None = None,
    ) -> TopologyEdge:
        if source not in self.nodes or target not in self.nodes:
            raise ContractViolation("TOPOLOGY_ENDPOINT_UNAVAILABLE")
        _check_endpoints(kind, self.nodes[source].object, self.nodes[target].object)
        _, directed = _edge_identity(kind, open_semantics)
        if not directed:
            source, target = sorted((source, target))
        identity = self.edge_id(kind, source, target, open_semantics=open_semantics)
        edge = self.edges.get(identity)
        sources = _sources(*edge.sources, material) if edge else (material,)
        updated = (
            edge.model_copy(update={"sources": sources}) if edge
            else TopologyEdge(
                id=identity, source=source, target=target, relation_type=kind,
                open_semantics=open_semantics, sources=sources,
            )
        )
        self.edges[identity] = updated
        return updated

    def put_route_hint(
        self, node_id: str, key: str, item: RouteHintItem,
    ) -> TopologyNode:
        """Merge one independently supported record without rewriting sibling supports."""
        current = self.nodes[node_id]
        _check_route_target(current, key, item)
        rows = list(_route_items(current.attributes[key])) if key in current.attributes else []
        identity = _route_value(item)
        for index, existing in enumerate(rows):
            if _route_value(existing) != identity:
                continue
            # A second wrapper for the same archive lines is not independent support.
            merged = _route_supports(*existing.sources, *item.sources)
            if merged == existing.sources:
                return current
            rows[index] = existing.model_copy(update={"sources": merged})
            break
        else:
            rows.append(item)
        updated = current.model_copy(update={
            "attributes": {
                **current.attributes,
                key: [row.model_dump(mode="json", exclude_none=True) for row in rows],
            },
        })
        self.nodes[node_id] = updated
        return updated

    def _ingest_route_snapshot(
        self, node_id: str, key: str, incoming: Sequence[RouteHintItem], locate: MaterialAnchor,
    ) -> None:
        """Apply a newer bounded Parser snapshot only within its own route context."""
        node = self.nodes[node_id]
        if key in node.attributes:
            existing = _route_items(node.attributes[key])
            old_sources = tuple(source for item in existing for source in item.sources)
            # The normal read Parser supplies one bounded list from one capture.
            # Honor its prior temporal replacement behavior only when the lists are
            # comparable. Direct Agent repair is never an entire-list update.
            chronological = {
                compare_sources(old_sources, source, locate)
                for item in incoming for source in item.sources
            }
            if chronological == {-1}:
                return
            if chronological == {1}:
                present = {_route_value(item) for item in incoming}
                kept: list[JsonValue] = [
                    item.model_dump(mode="json", exclude_none=True) for item in existing
                    if _route_value(item) in present
                ]
                attrs = dict(node.attributes)
                if kept:
                    attrs[key] = kept
                else:
                    attrs.pop(key)
                self.nodes[node_id] = node.model_copy(update={"attributes": attrs})
        for item in incoming:
            self.put_route_hint(node_id, key, item)

    def ingest(
        self, relations: Sequence[RelationInput], *,
        attributes: Sequence[ObservedAttributes] = (), locate: MaterialAnchor | None = None,
    ) -> Self:
        if not (relations or attributes):
            return self
        updated = self.model_copy(deep=True)
        for relation in relations:
            if self.case_id != relation.case_id:
                raise ContractViolation("TOPOLOGY_CASE_MISMATCH")
            updated.put_edge(
                relation.relation_type,
                updated.put_node(relation.source_object, relation.material).id,
                updated.put_node(relation.target_object, relation.material).id,
                relation.material,
            )
        pending_routes: dict[tuple[str, str], list[RouteHintItem]] = defaultdict(list)
        for target, values, source in attributes:
            if isinstance(target, RelationInput):
                left = updated.node_id(canonical_object(target.source_object))
                right = updated.node_id(canonical_object(target.target_object))
                entity = updated.edges[updated.edge_id(target.relation_type, left, right)]
            else:
                entity = updated.put_node(target, source)
            if values:
                if locate is None:
                    raise ContractViolation("TOPOLOGY_MATERIAL_ANCHOR_REQUIRED")
                ordinary = {}
                for name, value in values.items():
                    if name.startswith(ROUTE_HINT_PREFIX):
                        if not isinstance(entity, TopologyNode):
                            raise ContractViolation("TOPOLOGY_ROUTE_INTERFACE_MISMATCH")
                        pending_routes[entity.id, name].extend(_route_items(value))
                    else:
                        ordinary[name] = (value, source)
                if ordinary:
                    merged, bases, _ = update_attributes(entity, ordinary, locate)
                    replacement = {"attributes": merged, "attribute_sources": bases}
                    if isinstance(entity, TopologyNode):
                        updated.nodes[entity.id] = entity.model_copy(update=replacement)
                    else:
                        updated.edges[entity.id] = entity.model_copy(update=replacement)
        if locate is not None:
            for (node_id, name), items in pending_routes.items():
                updated._ingest_route_snapshot(node_id, name, items, locate)
        return updated
