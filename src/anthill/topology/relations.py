from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from ipaddress import ip_address, ip_network
from json import dumps
from re import fullmatch
from typing import Literal, Self

from pydantic import (
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from anthill.contracts.base import StrictModel
from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType

type ObjectFingerprint = tuple[str, tuple[tuple[str, str], ...]]


type RelationSemanticKey = tuple[str, ObjectFingerprint, ObjectFingerprint]


class NetworkRelationKind(StrEnum):
    """关系属于哪一类网络语义。"""

    PHYSICAL = "PHYSICAL"
    LOGICAL = "LOGICAL"
    CONFIG_DEPENDENCY = "CONFIG_DEPENDENCY"
    CONTROL = "CONTROL"
    UNSPECIFIED = "UNSPECIFIED"


class RelationOrigin(StrEnum):
    """这条关系从哪来；来源、可信性与适用性是三个不同维度。"""

    USER_REPORTED = "USER_REPORTED"
    LAB_DECLARED = "LAB_DECLARED"
    OBSERVATION_DERIVED = "OBSERVATION_DERIVED"
    AGENT_PROPOSED = "AGENT_PROPOSED"

    @property
    def model_proposed(self) -> bool:
        r"""$\omega=\mathrm{AGENT\_PROPOSED}$：这条记录是模型推测，不是观测或声明。"""
        return self is RelationOrigin.AGENT_PROPOSED


class NetworkRelationType(StrEnum):
    """关系类型决定端点约束与方向。"""

    REPORTED_CONNECTIVITY = "REPORTED_CONNECTIVITY"
    PHYSICAL_LINK = "PHYSICAL_LINK"
    NEIGHBOR_REPORTED = "NEIGHBOR_REPORTED"
    VRRP_INSTANCE_ON_INTERFACE = "VRRP_INSTANCE_ON_INTERFACE"
    BGP_PEER_CONFIGURED = "BGP_PEER_CONFIGURED"
    BGP_PEER_ON_DEVICE = "BGP_PEER_ON_DEVICE"
    ROUTE_MAP_BOUND_TO_PEER = "ROUTE_MAP_BOUND_TO_PEER"
    VLAN_CONFIGURED_ON_INTERFACE = "VLAN_CONFIGURED_ON_INTERFACE"
    ROUTE_NEXT_HOP = "ROUTE_NEXT_HOP"
    REFERENCE_BINDING = "REFERENCE_BINDING"


@dataclass(frozen=True, slots=True)
class RelationSpec:
    """一种关系类型的端点与方向约束。"""

    kind: NetworkRelationKind
    directed: bool
    source_types: frozenset[ObjectType]
    target_types: frozenset[ObjectType]
    caveat: str

    def endpoint_signature(self) -> str:
        source = "/".join(sorted(kind.value for kind in self.source_types))
        target = "/".join(sorted(kind.value for kind in self.target_types))
        arrow = "->" if self.directed else "<->"
        return f"{source} {arrow} {target}"


RELATION_SPECS: dict[NetworkRelationType, RelationSpec] = {
    NetworkRelationType.REFERENCE_BINDING: RelationSpec(
        kind=NetworkRelationKind.CONTROL, directed=True,
        source_types=frozenset({ObjectType.DEVICE, ObjectType.INTERFACE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="An independently sourced identity binding; not a topology or forwarding hop.",
    ),
    NetworkRelationType.ROUTE_NEXT_HOP: RelationSpec(
        kind=NetworkRelationKind.CONTROL, directed=True,
        source_types=frozenset({ObjectType.DEVICE, ObjectType.INTERFACE}),
        target_types=frozenset(),
        caveat="A scoped RIB report; not an installed FIB entry or actual forwarding.",
    ),
    NetworkRelationType.REPORTED_CONNECTIVITY: RelationSpec(
        kind=NetworkRelationKind.UNSPECIFIED,
        directed=False,
        source_types=frozenset({ObjectType.DEVICE}),
        target_types=frozenset({ObjectType.DEVICE}),
        caveat=(
            "a reported connection does not prove a direct physical link, its layer, "
            "or that it is currently up"
        ),
    ),
    NetworkRelationType.PHYSICAL_LINK: RelationSpec(
        kind=NetworkRelationKind.PHYSICAL,
        directed=False,
        source_types=frozenset({ObjectType.INTERFACE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="physical adjacency does not prove the link is up or carries any VLAN",
    ),
    NetworkRelationType.NEIGHBOR_REPORTED: RelationSpec(
        kind=NetworkRelationKind.PHYSICAL,
        directed=True,
        source_types=frozenset({ObjectType.INTERFACE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="one local LLDP report; reciprocal reporting and forwarding require other evidence",
    ),
    NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.VRRP_INSTANCE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="binding to an interface does not make the instance master or its peer reachable",
    ),
    NetworkRelationType.BGP_PEER_CONFIGURED: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.BGP_PEER}),
        target_types=frozenset({ObjectType.BGP_PEER}),
        caveat="a configured neighbor does not prove the session reached Established",
    ),
    NetworkRelationType.BGP_PEER_ON_DEVICE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.BGP_PEER}),
        target_types=frozenset({ObjectType.DEVICE}),
        caveat=(
            "a peer listed on a device does not prove the session reached Established, "
            "nor that the remote device is reachable"
        ),
    ),
    NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER: RelationSpec(
        kind=NetworkRelationKind.CONFIG_DEPENDENCY,
        directed=True,
        source_types=frozenset({ObjectType.ROUTING_POLICY}),
        target_types=frozenset({ObjectType.BGP_PEER}),
        caveat=(
            "an explicit binding records a configured reference only; policy definition, "
            "validity, evaluation, runtime processing and causal impact require separate evidence"
        ),
    ),
    NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.VLAN}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat=(
            "a VLAN bound to an interface does not prove the interface is up, that the "
            "link carries that tag, or that any traffic actually flows"
        ),
    ),
}


def topology_domain_label(value: str) -> str:
    """Normalize a bounded domain label; the public adapter resolves known aliases first."""
    label = value.strip().lower().replace("-", "_")
    if not fullmatch(r"[a-z][a-z0-9_]{0,63}", label) or label == "open":
        raise ValueError("invalid topology domain label")
    return label


_SCOPE_AUTHORITY = {
    "device", "reporter", "reported_device", "source_device", "target_device", "owner",
}
_TOPOLOGY_LABEL = r"[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,159}"


def _topology_scope(scope: dict[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, value in scope.items():
        name = topology_domain_label(key)
        if name in normalized or name in _SCOPE_AUTHORITY or not fullmatch(_TOPOLOGY_LABEL, value):
            raise ValueError("invalid or duplicate topology scope qualifier")
        normalized[name] = value
    return normalized


class OpenTopologyObject(StrictModel):
    """A real, device-anchored domain object not represented in ObjectType."""

    object_type: Literal["OPEN"]
    domain_type: str
    identity: dict[str, str]
    scope: dict[str, str] = Field(default_factory=dict, max_length=8)

    @model_validator(mode="after")
    def normalize(self) -> Self:
        label = topology_domain_label(self.domain_type)
        if label.upper() in ObjectType.__members__:
            raise ValueError("known object type requires its canonical identity")
        if set(self.identity) != {"device", "local_id"}:
            raise ValueError("open object requires device and local_id")
        device = self.identity["device"].strip().upper()
        local_id = self.identity["local_id"].strip()
        if (
            not fullmatch(_TOPOLOGY_LABEL, device) or not fullmatch(_TOPOLOGY_LABEL, local_id)
            or device in {"UNRESOLVED", "UNKNOWN"} or device.startswith("UNRESOLVED_")
        ):
            raise ValueError("open object requires a real device anchor and bounded local identity")
        try:
            ip_address(device)
        except ValueError:
            pass
        else:
            raise ValueError("an address is not an open object's device identity")
        object.__setattr__(self, "domain_type", label)
        object.__setattr__(self, "identity", {"device": device, "local_id": local_id})
        object.__setattr__(self, "scope", _topology_scope(self.scope))
        return self


type TopologyObjectRef = ObjectRef | OpenTopologyObject


class UnresolvedRef(StrictModel):
    """A source-scoped reported identity, never a canonical topology node."""

    kind: Literal["REPORTED_ENDPOINT"]
    observer: str = Field(pattern=r"^[A-Z0-9][A-Z0-9_.:-]{0,119}$")
    local_interface: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,79}$")
    reported_device: str = Field(pattern=r"^[A-Z0-9][A-Z0-9_.:-]{0,119}$")
    reported_interface: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,79}$")

    @property
    def identity(self) -> dict[str, str]:
        return {
            "reporter": self.observer, "reported_device": self.reported_device,
            "local_interface": self.local_interface, "name": self.reported_interface,
        }

    @property
    def object_type(self) -> None:
        return None


class RouteObservation(StrictModel):
    """The normalized meaning of one observed route, independent of its sources."""

    prefix: str = Field(min_length=1, max_length=64)
    routing_context: str = Field(min_length=1, max_length=160)
    next_hop: str | None = Field(default=None, max_length=160)
    out_interface: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def normalize(self) -> Self:
        if self.next_hop is None and self.out_interface is None:
            raise ValueError("route observation must report a next hop or interface")
        if not fullmatch(_TOPOLOGY_LABEL, self.routing_context) or (
            self.out_interface is not None and not fullmatch(_TOPOLOGY_LABEL, self.out_interface)
        ):
            raise ValueError("invalid route context or interface")
        prefix = ip_network(self.prefix, strict=False)
        object.__setattr__(self, "prefix", str(prefix))
        if self.next_hop is not None:
            address = ip_address(self.next_hop)
            if address.version != prefix.version:
                raise ValueError("route prefix and next hop address families differ")
            object.__setattr__(self, "next_hop", str(address))
        return self


class RouteNextHopRef(RouteObservation):
    """One positively reported RIB route scoped to its observing device."""

    kind: Literal["RIB_NEXT_HOP"]
    observer: str = Field(pattern=r"^[A-Z0-9][A-Z0-9_.:-]{0,119}$")

    @property
    def identity(self) -> dict[str, str]:
        return {
            "reporter": self.observer,
            **{name: value for name, value in self.model_dump(
                exclude={"observer", "kind"}, exclude_none=True,
            ).items()},
        }

    @property
    def object_type(self) -> None:
        return None


class ReferenceAddressMatch(StrictModel):
    """A current address match, not a bound reference or citation."""

    endpoint: ObjectRef
    endpoint_ref: str
    reported_address: str
    endpoint_routing_context: str | None
    scope_status: Literal[
        "UNKNOWN", "LOCAL_LABELS_EQUAL_UNVERIFIED", "LOCAL_LABELS_DIFFER_UNVERIFIED",
        "INCOMPATIBLE_LOCAL_CONTEXT",
    ]
    address_observation_refs: tuple[str, ...] = Field(min_length=1, max_length=4)
    omitted_address_sources: int = Field(ge=0)
    basis: Literal["ADDRESS_EQUALITY"]


class ReferenceAssociations(StrictModel):
    """Transient view of an unresolved route report and independently reported addresses."""

    report_ref: str
    reference: RouteNextHopRef
    report_observation_refs: tuple[str, ...] = Field(min_length=1, max_length=4)
    omitted_report_sources: int = Field(ge=0)
    match_status: Literal["NO_VISIBLE_MATCH", "ONE_ADDRESS_MATCH", "MULTIPLE_ADDRESS_MATCHES"]
    matches: tuple[ReferenceAddressMatch, ...] = Field(max_length=4)
    omitted_matches: int = Field(ge=0)
    resolution: Literal["UNRESOLVED"]


type EndpointRef = TopologyObjectRef | UnresolvedRef | RouteNextHopRef
UnresolvedEndpoint = UnresolvedRef | RouteNextHopRef


type TopologyRelationType = NetworkRelationType | Literal["OPEN"]


class OpenTopologyRelation(StrictModel):
    """An ordered domain association with no implied algorithmic meaning."""

    label: str
    scope: dict[str, str] = Field(default_factory=dict, max_length=8)

    @model_validator(mode="after")
    def normalize(self) -> Self:
        label = topology_domain_label(self.label)
        if label.upper() in NetworkRelationType.__members__:
            raise ValueError("known relation type requires its canonical endpoint contract")
        object.__setattr__(self, "label", label)
        object.__setattr__(self, "scope", _topology_scope(self.scope))
        return self

    @property
    def semantic_key(self) -> str:
        return f"open:{self.label}:" + dumps(self.scope, sort_keys=True, separators=(",", ":"))


def object_fingerprint(ref: EndpointRef) -> ObjectFingerprint:
    """Use exact identity; never equate a reported endpoint with a canonical object."""
    if isinstance(ref, UnresolvedEndpoint):
        return ("unresolved:" + ref.kind, tuple(sorted(ref.identity.items())))
    if isinstance(ref, OpenTopologyObject):
        return ("open:" + ref.domain_type, tuple(sorted((
            *ref.identity.items(), *((f"$scope.{key}", value) for key, value in ref.scope.items()),
        ))))
    return (ref.object_type.value, tuple(sorted(ref.identity.items())))


class TopologyProducer(StrictModel):
    """Stable reference to the actual private assertion record, not the model's narrative."""

    actor: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    delegation_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    invocation: str = Field(min_length=1, max_length=240, pattern=r"^\S+$")
    tool_call_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    index: int = Field(ge=0, le=3)


class TopologyValidation(StrictModel):
    """Bounded scope of a rule actually exercised by the Host."""

    rule: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_:.-]*$")
    fields: tuple[str, ...] = Field(min_length=1, max_length=12)
    locators: tuple[str, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def bounded_ranges(self) -> Self:
        if len(set(self.fields)) != len(self.fields) or any(
            not fullmatch(r"[a-z][a-z0-9_:.]{0,63}", field) for field in self.fields
        ):
            raise ValueError("invalid topology validation fields")
        if len(set(self.locators)) != len(self.locators):
            raise ValueError("duplicate validation locators")
        for locator in self.locators:
            match = fullmatch(
                r"cli-topology-v1:obs:[^:\s]+:[a-f0-9]{64}:(\d{1,8}):(\d{1,8})", locator,
            )
            if match is None or int(match[1]) >= int(match[2]):
                raise ValueError("topology validation requires exact source ranges")
        return self


class TopologySource(StrictModel):
    """Actual origin/material plus independent optional Host validation."""

    origin: RelationOrigin
    refs: tuple[str, ...] = Field(min_length=1)
    producer: TopologyProducer | None = None
    validation: TopologyValidation | None = None

    @model_validator(mode="after")
    def distinct_refs(self) -> Self:
        if len(set(self.refs)) != len(self.refs) or any(not ref.strip() for ref in self.refs):
            raise ValueError("topology source references must be unique and non-blank")
        if self.producer is not None and self.origin is not RelationOrigin.AGENT_PROPOSED:
            raise ValueError("assertion producer must preserve Agent origin")
        if self.validation is not None and self.producer is None:
            raise ValueError("scoped validation requires an actual assertion producer")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_details(self, serialize: SerializerFunctionWrapHandler) -> dict[str, object]:
        result = serialize(self)
        if self.producer is None:
            result.pop("producer", None)
        if self.validation is None:
            result.pop("validation", None)
        return result


class SourcedRouteObservation(StrictModel):
    """One row and the independent, alternative supports of that row."""

    value: RouteObservation
    sources: tuple[TopologySource, ...] = Field(min_length=1)


class TopologyNode(StrictModel):
    id: str
    object: TopologyObjectRef
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    sources: tuple[TopologySource, ...] = Field(min_length=1)
    attribute_sources: dict[str, tuple[TopologySource, ...]] = Field(default_factory=dict)


class TopologyEdge(StrictModel):
    id: str
    source: str
    target: str | UnresolvedEndpoint
    relation_type: TopologyRelationType
    open_semantics: OpenTopologyRelation | None = None
    resolves: str | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    sources: tuple[TopologySource, ...] = Field(min_length=1)
    attribute_sources: dict[str, tuple[TopologySource, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def tagged_semantics(self) -> Self:
        if (self.relation_type == "OPEN") != (self.open_semantics is not None):
            raise ValueError("only OPEN relationships require an open semantics descriptor")
        if (self.relation_type is NetworkRelationType.REFERENCE_BINDING) != bool(self.resolves):
            raise ValueError("binding requires a specific reported relation")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_details(self, serialize: SerializerFunctionWrapHandler) -> dict[str, object]:
        result = serialize(self)
        if self.open_semantics is None:
            result.pop("open_semantics", None)
        if self.resolves is None:
            result.pop("resolves", None)
        return result

    @property
    def node_refs(self) -> tuple[str, ...]:
        return (self.source, self.target) if isinstance(self.target, str) else (self.source,)

    @property
    def directed(self) -> bool:
        return self.relation_type == "OPEN" or RELATION_SPECS[self.relation_type].directed

    @property
    def semantic_relation(self) -> str:
        if self.open_semantics is not None:
            return self.open_semantics.semantic_key
        assert isinstance(self.relation_type, NetworkRelationType)
        return self.relation_type.value

    @property
    def relation_label(self) -> str:
        if self.open_semantics is not None:
            return f"open:{self.open_semantics.label}"
        assert isinstance(self.relation_type, NetworkRelationType)
        return self.relation_type.value


def require_relation_endpoints(
    relation_type: NetworkRelationType, source: ObjectRef, target: ObjectRef | UnresolvedEndpoint,
) -> None:
    if isinstance(target, RouteNextHopRef):
        if (
            relation_type is not NetworkRelationType.ROUTE_NEXT_HOP
            or source.identity.get("device", "").upper() != target.observer
            or source.object_type is not (
                ObjectType.INTERFACE if target.out_interface else ObjectType.DEVICE
            )
            or (target.out_interface and source.identity.get("name") != target.out_interface)
        ):
            raise ValueError("a RIB report requires its actual observer and egress context")
        return
    if relation_type is NetworkRelationType.ROUTE_NEXT_HOP:
        raise ValueError("a RIB report must keep its original scoped next hop reference")
    if isinstance(target, UnresolvedRef):
        if (
            relation_type is not NetworkRelationType.NEIGHBOR_REPORTED
            or source.object_type is not ObjectType.INTERFACE
            or source.identity.get("device", "").upper() != target.observer
            or source.identity.get("name", "").casefold() != target.local_interface.casefold()
        ):
            raise ValueError("unresolved endpoint requires its reporting interface and NEIGHBOR_REPORTED")
        return
    spec = RELATION_SPECS[relation_type]
    if source.object_type not in spec.source_types or target.object_type not in spec.target_types:
        raise ValueError(f"{relation_type.value} requires {spec.endpoint_signature()}")
    if "reported_device" in source.identity or "reported_device" in target.identity:
        raise ValueError("reported endpoint is not a canonical object")
    if object_fingerprint(source) == object_fingerprint(target):
        raise ValueError("a topology edge requires distinct endpoints")
    if any(not value.strip() for obj in (source, target) for value in obj.identity.values()):
        raise ValueError("topology endpoint identities must be non-blank")


class RelationInput(StrictModel):
    """A deterministic producer's update before the Host assigns graph identities."""

    case_id: str
    relation_type: NetworkRelationType
    source_object: ObjectRef
    target_object: ObjectRef | UnresolvedEndpoint
    material: TopologySource

    @model_validator(mode="after")
    def valid_endpoints(self) -> Self:
        require_relation_endpoints(self.relation_type, self.source_object, self.target_object)
        return self


class PremiseStatus(StrEnum):
    SATISFIED = "SATISFIED"
    REFUTED = "REFUTED"
    UNKNOWN = "UNKNOWN"


class RelationPremise(StrictModel):
    requirement: str
    status: PremiseStatus
    reason: str | None = None
    observation_refs: tuple[str, ...] = ()
    relation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
