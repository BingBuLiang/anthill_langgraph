"""Organize committed relationship evidence into bounded structural paths."""

from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from time import monotonic

from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.evidence.records import EvidenceRecord
from anthill.topology.paths import (
    PathGap, PathQuery, PathHop, PathKind, PathResult, RelatedRouteSegment, RouteCandidate, StructuralPath,
)
from anthill.topology.relations import (
    RelationOrigin,
    RouteNextHopRef,
    UnresolvedRef,
    object_fingerprint,
)
from anthill.topology.details import RelationApplicability
from anthill.evidence.applicability import (
    EvidenceApplicability,
    JointEvidenceKind,
    assess_bundle_compatibility,
)
from anthill.topology.query import EdgeUse, TopologySelection

_ADJACENCY = frozenset({"NEIGHBOR_REPORTED", "PHYSICAL_LINK"})
_REPORTED = "REPORTED_CONNECTIVITY"
_DECLARED = frozenset({RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED})
_BINDING = "ROUTE_MAP_BOUND_TO_PEER"
_MAX_STATES = 256
_MAX_GAPS = 8


@dataclass(frozen=True)
class _Edge:
    hop: PathHop
    evidence: tuple[EvidenceRecord, ...]
    blocked: bool = False


def _device(ref: ObjectRef) -> str | None:
    if ref.object_type in (ObjectType.DEVICE, ObjectType.INTERFACE):
        return ref.identity.get("device")
    return None


def _node(ref: ObjectRef, topology: bool) -> tuple:
    if topology and (device := _device(ref)) is not None:
        scope = tuple(
            sorted(
                (key, value) for key, value in ref.identity.items() if key not in {"device", "name"}
            )
        )
        return ("device", device, scope)
    return object_fingerprint(ref)


def _matches(query: ObjectRef, actual: ObjectRef, topology: bool) -> bool:
    if topology and query.object_type is ObjectType.DEVICE:
        return _node(query, topology) == _node(actual, topology)
    return object_fingerprint(query) == object_fingerprint(actual)


def _make_hop(row: EdgeUse, *, inverse: bool = False) -> PathHop:
    source = row.source
    return PathHop(
        start=row.right if inverse else row.left,
        end=row.left if inverse else row.right,
        original_source=row.original_source,
        original_target=row.original_target,
        direction="INVERSE_QUERY" if inverse else "FORWARD",
        edge_refs=(source.edge_ref,),
        material_refs=source.material_refs,
        origin=source.origin,
        relation_type=row.key[0],
        evidence_refs=source.evidence_refs,
        observation_refs=source.observation_refs,
        alias_refs=source.alias_refs,
    )


def _index(
    projection: TopologySelection,
    query: PathQuery,
    lookup: Callable[[str], EvidenceRecord | None],
    deadline: float,
) -> tuple[dict[tuple, list[_Edge]], dict[tuple, list[PathGap]], bool]:
    config = query.is_config_dependency
    relation_rows: dict[str, list[EdgeUse]] = defaultdict(list)
    for group in projection.edges:
        for row in group.rows:
            if monotonic() >= deadline:
                return {}, {}, True
            if row.trusted:
                relation_rows[row.source.edge_ref].append(row)
    edges: dict[tuple, list[_Edge]] = defaultdict(list)
    gaps: dict[tuple, list[PathGap]] = defaultdict(list)
    for group in projection.edges:
        if monotonic() >= deadline:
            return edges, gaps, True
        if group.summary.open_semantics is not None:
            continue
        kind = group.summary.relation_type
        if kind not in ({_BINDING} if config else _ADJACENCY | {_REPORTED}):
            continue
        choices = sorted(group.rows, key=lambda row: not row.trusted)
        seen: set[tuple] = set()
        for row in choices:
            if monotonic() >= deadline:
                return edges, gaps, True
            if config and query.policy_stage and row.left.identity.get("stage") != query.policy_stage:
                continue
            source = row.source
            if isinstance(row.right, UnresolvedRef):
                key = _node(row.left, not config)
                if len(gaps[key]) < _MAX_GAPS:
                    gaps[key].append(PathGap(
                        reason="IDENTITY_GAP", frontier=row.left,
                        detail="A reported endpoint is not resolved to an established interface.",
                        relation_refs=(source.edge_ref,),
                        evidence_refs=source.evidence_refs,
                        observation_refs=source.observation_refs,
                    ))
                continue
            if "UNQUALIFIED_IDENTITY_CONFLICT" in source.reasons:
                continue
            # A competing proposal can remain visible, but cannot veto
            # independently supported structure. Canonical shape by itself
            # grants neither a traversable hop nor a forwarding candidate.
            conflicts = tuple(ref for ref in group.summary.conflicting_relation_refs
                              if not row.trusted or relation_rows.get(ref))
            blocked = bool(conflicts) or "IDENTITY_CONFLICT" in source.reasons
            established = row.trusted and (kind == _BINDING if config else kind in _ADJACENCY)
            declared_hint = (
                not config and source.origin in _DECLARED
                and (kind in _ADJACENCY or query.kind is PathKind.STRUCTURAL and kind == _REPORTED)
            )
            config_forward = (
                query.start.object_type is ObjectType.ROUTING_POLICY
                and query.target is not None
                and query.target.object_type is ObjectType.BGP_PEER
            )
            directions = (not config_forward,) if config else (False, True)
            for inverse in directions:
                hop = _make_hop(row, inverse=inverse)
                key = _node(hop.start, not config)
                if blocked or source.applicability is not RelationApplicability.CURRENT:
                    if len(gaps[key]) < _MAX_GAPS:
                        gaps[key].append(
                            PathGap(
                                reason="CONFLICT_GAP" if blocked else "APPLICABILITY_GAP",
                                frontier=hop.start,
                                detail="Review the relationship and its current sources.",
                                relation_refs=tuple(
                                    dict.fromkeys(
                                        (
                                            *hop.edge_refs,
                                            *conflicts[:4],
                                        )
                                    )
                                ),
                                evidence_refs=hop.evidence_refs,
                                observation_refs=hop.observation_refs,
                            )
                        )
                    continue
                if not (established or declared_hint):
                    if len(gaps[key]) < _MAX_GAPS:
                        unresolved = hop.end is not None and "reported_device" in hop.end.identity
                        gaps[key].append(PathGap(
                            reason="IDENTITY_GAP" if unresolved else "EVIDENCE_GAP",
                            frontier=hop.start,
                            detail="This relationship is not supported for the requested path.",
                            relation_refs=hop.edge_refs,
                            evidence_refs=hop.evidence_refs,
                            observation_refs=hop.observation_refs,
                        ))
                    continue
                # Stable grouping retains alternatives with distinct evidence time slices.
                signature = (inverse, row.trusted, row.anchor, source.observation_refs)
                if signature in seen:
                    continue
                seen.add(signature)
                materials = row.evidence
                if not config:
                    reciprocal = next(
                        (
                            item
                            for item in group.summary.compositions
                            if item.kind == "RECIPROCAL_LLDP_REPORTS"
                            and source.edge_ref in item.supporting_relation_refs
                        ),
                        None,
                    )
                    if reciprocal is not None:
                        references = tuple(
                            dict.fromkeys(
                                (
                                    *hop.edge_refs,
                                    *reciprocal.supporting_relation_refs,
                                )
                            )
                        )
                        local, reverse = reciprocal.required_premises
                        supporting = tuple(
                            other for ref in references[1:] for other in relation_rows[ref]
                            if other.source.evidence_refs == reverse.evidence_refs
                        )
                        corroborated = (
                            row.trusted and not reciprocal.unmet_premises
                            and row.source.evidence_refs == local.evidence_refs
                            and len(supporting) == 1
                        )
                        if corroborated:
                            materials += tuple(
                                item for other in supporting for item in other.evidence
                            )
                        else:
                            supporting = ()
                        hop = hop.model_copy(
                            update={
                                "corroborated": corroborated,
                                "edge_refs": references if corroborated else hop.edge_refs,
                                "material_refs": tuple(dict.fromkeys((
                                    *hop.material_refs,
                                    *(ref for other in supporting for ref in other.source.material_refs),
                                ))),
                                "evidence_refs": tuple(
                                    dict.fromkeys(
                                        (
                                            *hop.evidence_refs,
                                            *(item.evidence_id for item in materials),
                                        )
                                    )
                                ),
                                "observation_refs": tuple(
                                    dict.fromkeys(
                                        (
                                            *hop.observation_refs,
                                            *(
                                                ref
                                                for other in supporting
                                                for ref in other.source.observation_refs
                                            ),
                                        )
                                    )
                                ),
                                "alias_refs": tuple(
                                    dict.fromkeys(
                                        (
                                            *hop.alias_refs,
                                            *(
                                                ref
                                                for other in supporting
                                                for ref in other.source.alias_refs
                                            ),
                                        )
                                    )
                                ),
                                "corroboration_premises": reciprocal.required_premises,
                            }
                        )
                # Only established rows extend a chain. An explicit declaration
                # may still point to a frontier without validating that path.
                edges[key].append(_Edge(hop, materials, not established))
            if config and row.trusted and not blocked and query.target_prefix_list is not None:
                for item in group.summary.compositions:
                    if (
                        item.kind != "BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE"
                        or source.edge_ref not in item.supporting_relation_refs
                        or item.prefix_list != query.target_prefix_list
                    ):
                        continue
                    refs = tuple(
                        dict.fromkeys(
                            ref
                            for premise in item.required_premises
                            for ref in premise.evidence_refs
                        )
                    )
                    found = tuple(record for ref in refs if (record := lookup(ref)) is not None)
                    base = _make_hop(row)
                    hop = base.model_copy(
                        update={
                            "start": row.left,
                            "end": None,
                            "prefix_list": item.prefix_list,
                            "route_map_sequence": item.route_map_sequence,
                            "direction": "LOCAL_COMPOSITION",
                            "relation_type": item.kind,
                            "evidence_refs": refs,
                            "required_premises": item.required_premises,
                        }
                    )
                    edges[_node(row.left, False)].append(
                        _Edge(
                            hop,
                            found,
                            bool(item.unmet_premises) or len(found) != len(refs),
                        )
                    )
    return edges, gaps, False


def _joint(edges: tuple[_Edge, ...], config: bool) -> EvidenceApplicability:
    if any(not edge.evidence for edge in edges):
        return EvidenceApplicability.UNKNOWN
    evidence = tuple({row.evidence_id: row for edge in edges for row in edge.evidence}.values())
    kind = JointEvidenceKind.CONFIG_SNAPSHOT if config else JointEvidenceKind.CROSS_DEVICE_TRANSIENT
    verdict = assess_bundle_compatibility(evidence, kind=kind)
    if verdict is EvidenceApplicability.APPLICABLE and not config and len(evidence) > 1:
        # The transient bundle checks a common interval and state baseline. The
        # configuration bundle also requires a compatible deployment and semantics.
        verdict = assess_bundle_compatibility(evidence, kind=JointEvidenceKind.CROSS_DEVICE_CONFIG)
    return verdict


def _path(
    edges: tuple[_Edge, ...],
    query: PathQuery,
    reached: bool,
) -> StructuralPath:
    verdict = _joint(edges, query.is_config_dependency)
    complete = (
        reached
        and not any(edge.blocked for edge in edges)
        and verdict is EvidenceApplicability.APPLICABLE
    )
    return StructuralPath(
        hops=tuple(edge.hop for edge in edges),
        reaches_target=reached,
        completeness="COMPLETE" if complete else "PARTIAL",
        joint_applicability=verdict.value,
        root_observation_count=len({ref for edge in edges for ref in edge.hop.observation_refs}),
    )


def _route_rank(item: RouteCandidate) -> tuple[int, str]:
    # Ordering is for a bounded display, not a longest-prefix FIB lookup.
    return -ip_network(item.report.prefix).prefixlen, item.report_ref


def _related_route_segments(
    query: PathQuery,
    page: list[RouteCandidate],
    by_observer: dict[str, list[RouteCandidate]],
    verified_bindings: dict[tuple[str, tuple], set[str]],
    deadline: float | None,
) -> tuple[tuple[RelatedRouteSegment, ...], bool]:
    """Only disclose independent positive RIB segments after an identity proof.

    There is no general ingress-to-route-lookup contract in the current graph.
    A bound neighbor is an observer worth displaying, not a forwarding step.
    In particular, a matching routing instance name is not transition evidence.
    """
    stop = min(monotonic() + 0.25, deadline) if deadline is not None else monotonic() + 0.25
    queue = deque((item, 1, frozenset({item.report.observer})) for item in page)
    segments: list[RelatedRouteSegment] = []
    seen: set[tuple[str, str]] = set()
    limited = False
    while queue:
        if monotonic() >= stop:
            return tuple(segments), True
        before, depth, visited = queue.popleft()
        endpoint = before.resolved_endpoint
        if before.resolution != "RESOLVED" or endpoint is None:
            continue
        remote = endpoint.identity.get("device")
        if not remote or remote in visited:
            continue
        supports = verified_bindings.get((before.report_ref, object_fingerprint(endpoint)), ())
        refs = tuple(ref for ref in before.binding_refs if ref in supports)
        if not refs:
            continue
        downstream = by_observer.get(remote, ())
        if depth >= query.max_hops:
            limited |= bool(downstream)
            continue
        for candidate in downstream:
            if monotonic() >= stop:
                return tuple(segments), True
            if candidate.report.routing_context.casefold() in {"unknown", "unspecified"}:
                continue
            key = before.report_ref, candidate.report_ref
            if key in seen:
                continue
            if len(segments) >= query.max_paths:
                return tuple(segments), True
            seen.add(key)
            segments.append(RelatedRouteSegment(
                after_report_ref=before.report_ref, ingress_endpoint=endpoint,
                ingress_binding_refs=refs, continuity="LOOKUP_CONTEXT_UNVERIFIED",
                candidate=candidate,
            ))
            queue.append((candidate, depth + 1, visited | {remote}))
    return tuple(segments), limited


def _route_candidates(
    query: PathQuery, projection: TopologySelection, deadline: float | None,
) -> PathResult:
    """Positive matches in an explicit local scope, never a FIB lookup."""
    destination = ip_address(query.destination)
    candidates: list[RouteCandidate] = []
    by_observer: dict[str, list[RouteCandidate]] = defaultdict(list)
    verified_bindings: dict[tuple[str, tuple], set[str]] = defaultdict(set)
    for group in projection.edges:
        detail = group.summary
        if detail.relation_type == "REFERENCE_BINDING" and detail.resolves is not None:
            endpoint = detail.target_object
            if isinstance(endpoint, ObjectRef) and any(
                row.right == endpoint and row.resolves == detail.resolves
                and row.source.origin is RelationOrigin.OBSERVATION_DERIVED
                and row.source.applicability is RelationApplicability.CURRENT
                and row.source.material_refs and row.source.observation_refs
                for row in group.rows
            ):
                verified_bindings[(detail.resolves, object_fingerprint(endpoint))].add(detail.id)
            continue
        ref = detail.reported_target or detail.target_object
        current = tuple(
            row for row in group.rows
            if row.source.applicability is RelationApplicability.CURRENT
        )
        if (
            detail.relation_type != "ROUTE_NEXT_HOP" or not isinstance(ref, RouteNextHopRef)
            or destination not in ip_network(ref.prefix) or not current
        ):
            continue
        candidate = RouteCandidate(
            report_ref=detail.id, report=ref, resolution=detail.resolution or "UNRESOLVED",
            resolved_endpoint=detail.target_object if isinstance(detail.target_object, ObjectRef) else None,
            binding_refs=detail.binding_refs,
            observation_refs=tuple(dict.fromkeys(obs for row in current for obs in row.source.observation_refs)),
        )
        if any(row.source.origin is RelationOrigin.OBSERVATION_DERIVED
               and row.source.observation_refs for row in current):
            by_observer[ref.observer].append(candidate)
        if (
            ref.observer == query.start.identity.get("device", "").upper()
            and ref.routing_context == query.routing_context
            and (query.start.object_type is ObjectType.DEVICE
                 or query.start.identity.get("name") == ref.out_interface)
        ):
            candidates.append(candidate)
    candidates.sort(key=_route_rank)
    page = candidates[:query.max_paths]
    for local in by_observer.values():
        local.sort(key=_route_rank)
    related, limited = _related_route_segments(query, page, by_observer, verified_bindings, deadline)
    gaps = [PathGap(
        reason="EVIDENCE_GAP", frontier=query.start,
        detail=(
            "Only positive reports in a sparse RIB view: coverage, selected FIB route, "
            "downstream table context and actual forwarding are not established."
        ),
    )]
    if not candidates:
        gaps.append(PathGap(
            reason="RELATION_GAP", frontier=query.start,
            detail="MISSING_KNOWLEDGE: there is no visible matching report, not a table no-match.",
        ))
    elif any(item.resolution != "RESOLVED" for item in page):
        gaps.append(PathGap(
            reason="IDENTITY_GAP", frontier=query.start,
            detail="Some reported next hops are unresolved or ambiguous; do not select a branch.",
            relation_refs=tuple(item.report_ref for item in page if item.resolution != "RESOLVED"),
        ))
    return PathResult(
        query=query, route_candidates=tuple(page), related_route_segments=related, gaps=tuple(gaps),
        completeness="PARTIAL" if candidates else "UNKNOWN",
        search_limited=limited or len(candidates) > len(page),
    )


def reconstruct_path(
    query: PathQuery,
    projection: TopologySelection,
    lookup: Callable[[str], EvidenceRecord | None],
    *,
    deadline: float | None = None,
) -> PathResult:
    """Bounded structural search or explicitly scoped positive RIB candidates."""
    if query.kind is PathKind.ROUTE_CANDIDATE:
        return _route_candidates(query, projection, deadline)
    if query.kind is not PathKind.STRUCTURAL:
        return PathResult(query=query, gaps=(PathGap(
            reason="CAPABILITY_GAP", frontier=query.start,
            detail=f"{query.kind.value} unavailable: no audited data-plane composition.",
        ),))
    stop = min(monotonic() + 0.25, deadline) if deadline is not None else monotonic() + 0.25
    topology = not query.is_config_dependency
    adjacency, rejected, timed_out = _index(projection, query, lookup, stop)
    start = _node(query.start, topology)
    queue: deque[tuple[ObjectRef, tuple[_Edge, ...], frozenset[tuple]]] = deque(
        [(query.start, (), frozenset({start}))]
    )
    complete: list[StructuralPath] = []
    partial: list[StructuralPath] = []
    gaps: list[PathGap] = []
    omitted = examined = 0
    limited = timed_out
    visited_paths: set[tuple] = set()

    def remember(items: Iterable[PathGap]) -> None:
        nonlocal omitted
        for gap in items:
            if gap in gaps:
                continue
            if len(gaps) < _MAX_GAPS - 1:
                gaps.append(gap)
                continue
            if gap.reason in {"CONFLICT_GAP", "APPLICABILITY_GAP"}:
                generic = next(
                    (i for i, earlier in enumerate(gaps) if earlier.reason == "RELATION_GAP"), None
                )
                if generic is not None:
                    gaps[generic] = gap
            omitted += 1

    while queue and len(complete) < query.max_paths and not timed_out:
        frontier, chain, nodes = queue.popleft()
        key = _node(frontier, topology)
        remember(rejected.get(key, ()))
        if len(chain) == query.max_hops:
            limited |= bool(adjacency.get(key))
            if chain and len(partial) < query.max_paths:
                partial.append(_path(chain, query, False))
            continue
        extended = False
        for edge in adjacency.get(key, ()):
            timed_out = monotonic() >= stop
            if timed_out or examined >= _MAX_STATES:
                limited = True
                break
            examined += 1
            hop = edge.hop
            if not chain and not _matches(query.start, hop.start, topology):
                continue
            if (
                hop.direction == "LOCAL_COMPOSITION"
                and chain
                and not set(hop.edge_refs).intersection(chain[-1].hop.edge_refs)
            ):
                continue
            end = hop.end
            identity = _node(end, topology) if end is not None else ("prefix_list", hop.prefix_list)
            if identity in nodes:
                if chain and not set(hop.edge_refs).intersection(chain[-1].hop.edge_refs):
                    remember(
                        (
                            PathGap(
                                reason="RELATION_GAP",
                                frontier=frontier,
                                detail="A cited relation returns to a visited node.",
                                relation_refs=hop.edge_refs,
                            ),
                        )
                    )
                continue
            path = (*chain, edge)
            unresolved = (
                topology
                and end is not None
                and ("reported_device" in end.identity or _device(end) is None)
            )
            reached = (
                end is None
                and query.target_prefix_list == hop.prefix_list
                or end is not None
                and query.target is not None
                and not unresolved
                and _matches(query.target, end, topology)
            )
            extended = True
            if reached or unresolved or edge.blocked or end is None:
                result = _path(path, query, reached)
                signature = tuple(
                    (part.start, part.end, part.prefix_list, part.route_map_sequence)
                    for part in result.hops
                )
                signature = tuple(str(part) for part in signature) + (result.completeness,)
                if signature not in visited_paths:
                    visited_paths.add(signature)
                    if result.completeness == "COMPLETE":
                        complete.append(result)
                    elif len(partial) < query.max_paths:
                        partial.append(result)
                if result.joint_applicability != "APPLICABLE":
                    remember(
                        (
                            PathGap(
                                reason="APPLICABILITY_GAP",
                                frontier=end or hop.start,
                                detail="No common window or snapshot for all path sources.",
                                relation_refs=tuple(
                                    ref for part in result.hops for ref in part.edge_refs
                                ),
                            ),
                        )
                    )
                if unresolved or edge.blocked:
                    remember(
                        (
                            PathGap(
                                reason="IDENTITY_GAP" if unresolved else "EVIDENCE_GAP",
                                frontier=end or hop.start,
                                detail="Resolve the endpoint or check the missing premise.",
                                relation_refs=hop.edge_refs,
                                evidence_refs=hop.evidence_refs,
                            ),
                        )
                    )
            else:
                assert end is not None
                queue.append((end, path, nodes | {identity}))
        if not extended and len(partial) < query.max_paths:
            if chain:
                partial.append(_path(chain, query, False))
            remember(
                (
                    PathGap(
                        reason="RELATION_GAP",
                        frontier=frontier,
                        detail="Inspect the observations for a connection here.",
                        relation_refs=chain[-1].hop.edge_refs if chain else (),
                    ),
                )
            )
        if examined >= _MAX_STATES:
            break
    limited |= len(complete) >= query.max_paths and bool(queue)
    if limited or timed_out:
        gaps.append(PathGap(
            reason="DEADLINE_EXCEEDED" if timed_out else "SEARCH_LIMIT_REACHED",
            frontier=query.start, detail="The bounded structural search left states unexplored.",
        ))
    paths = tuple((complete + sorted(partial, key=lambda path: -len(path.hops)))[:query.max_paths])
    return PathResult(
        query=query,
        paths=paths,
        gaps=tuple(gaps),
        states_examined=examined,
        completeness="COMPLETE" if complete else "PARTIAL" if paths else "UNKNOWN",
        search_limited=limited or timed_out,
        omitted_gaps=omitted,
    )
