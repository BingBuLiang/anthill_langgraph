"""Canonical nodes and edges for the current Case topology."""

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from json import dumps
from typing import Self

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.relations import (
    RELATION_SPECS,
    NetworkRelationType,
    RelationInput,
    TopologyEdge,
    TopologyNode,
    TopologySource,
    object_fingerprint,
    require_relation_endpoints,
)
from anthill.network.objects import validate_object

type MaterialAnchor = Callable[[str], VersionAnchor | None]
type ObservedAttributes = tuple[ObjectRef | RelationInput, dict[str, JsonValue], TopologySource]


def canonical_object(ref: ObjectRef) -> ObjectRef:
    """Normalize the catalog identity, including supported local namespaces."""
    if ref.object_type is ObjectType.INTERFACE and set(ref.identity) == {"reporter", "reported_device", "name"}:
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
    keyed = {
        (item.origin, tuple(sorted(item.refs))): item for item in values
    }
    return tuple(keyed[key] for key in sorted(keyed))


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
            if key != node.id or canonical_object(node.object) != node.object or self.node_id(node.object) != key:
                raise ValueError("topology node identity mismatch")
        for key, edge in self.edges.items():
            if key != edge.id or edge.source not in self.nodes or edge.target not in self.nodes:
                raise ValueError("topology edge identity or endpoint mismatch")
            source, target = self.endpoints(edge)
            require_relation_endpoints(edge.relation_type, source, target)
            if self.edge_id(edge.relation_type, edge.source, edge.target) != key:
                raise ValueError("topology edge key mismatch")
        for entity in (*self.nodes.values(), *self.edges.values()):
            if (
                not entity.sources or not entity.attributes.keys() <= entity.attribute_sources.keys()
                or any(not name.strip() or not sources for name, sources in entity.attribute_sources.items())
            ):
                raise ValueError("topology attributes require source references")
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
                fields = set(entity.attribute_sources)
                if old is not None:
                    fields.update(old.attribute_sources)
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
        if not RELATION_SPECS[edge.relation_type].directed:
            endpoints = tuple(sorted(endpoints))
        return edge.relation_type.value, *endpoints

    def node_id(self, ref: ObjectRef) -> str:
        return topology_id("node", self.case_id, object_fingerprint(ref))

    def edge_id(self, kind: NetworkRelationType, source: str, target: str) -> str:
        endpoints = (source, target) if RELATION_SPECS[kind].directed else sorted((source, target))
        return topology_id("edge", self.case_id, kind, *endpoints)

    def endpoints(self, edge: TopologyEdge) -> tuple[ObjectRef, ObjectRef]:
        return self.nodes[edge.source].object, self.nodes[edge.target].object

    def put_node(
        self, ref: ObjectRef, material: TopologySource,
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
        self, kind: NetworkRelationType, source: str, target: str, material: TopologySource,
    ) -> TopologyEdge:
        if source not in self.nodes or target not in self.nodes:
            raise ContractViolation("TOPOLOGY_ENDPOINT_UNAVAILABLE")
        require_relation_endpoints(kind, self.nodes[source].object, self.nodes[target].object)
        if not RELATION_SPECS[kind].directed:
            source, target = sorted((source, target))
        identity = self.edge_id(kind, source, target)
        edge = self.edges.get(identity)
        sources = _sources(*edge.sources, material) if edge else (material,)
        updated = (
            edge.model_copy(update={"sources": sources}) if edge
            else TopologyEdge(
                id=identity, source=source, target=target, relation_type=kind, sources=sources,
            )
        )
        self.edges[identity] = updated
        return updated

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
        for target, values, source in attributes:
            if isinstance(target, RelationInput):
                left = updated.node_id(canonical_object(target.source_object))
                right = updated.node_id(canonical_object(target.target_object))
                entity = updated.edges[updated.edge_id(target.relation_type, left, right)]
                table = updated.edges
            else:
                entity = updated.put_node(target, source)
                table = updated.nodes
            if values:
                if locate is None:
                    raise ContractViolation("TOPOLOGY_MATERIAL_ANCHOR_REQUIRED")
                merged, bases, _ = update_attributes(
                    entity, {name: (value, source) for name, value in values.items()}, locate,
                )
                table[entity.id] = entity.model_copy(update={"attributes": merged, "attribute_sources": bases})
        return updated
