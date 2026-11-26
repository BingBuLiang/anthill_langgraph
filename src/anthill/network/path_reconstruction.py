"""Organize committed relationship evidence into bounded structural paths."""

from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from time import monotonic

from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.paths import PathGap, PathGoal, PathHop, PathKind, PathResult, StructuralPath
from anthill.contracts.relations import object_fingerprint
from anthill.contracts.scoping import CandidateDisposition, PremiseStatus, RelationApplicability
from anthill.evidence.applicability import (
    EvidenceApplicability,
    JointEvidenceKind,
    assess_bundle_compatibility,
)
from anthill.network.relation_projection import ProjectedRelation, RelationProjection

_TOPOLOGY = {"NEIGHBOR_REPORTED", "PHYSICAL_LINK", "REPORTED_CONNECTIVITY"}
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


def _make_hop(row: ProjectedRelation, *, inverse: bool = False) -> PathHop:
    source = row.source
    original = row.record or source.candidate
    return PathHop(
        start=row.right if inverse else row.left,
        end=row.left if inverse else row.right,
        original_source=original.source_object if original else row.left,
        original_target=original.target_object if original else row.right,
        direction="INVERSE_QUERY" if inverse else "FORWARD",
        record_refs=(source.record_ref,),
        origin=source.origin,
        relation_type=row.key[0],
        evidence_refs=source.evidence_refs,
        span_refs=source.span_refs,
        observation_refs=source.observation_refs,
        alias_refs=source.alias_refs,
        candidate_conditions=source.candidate.conditions if source.candidate else (),
        required_premises=source.required_premises,
        candidate_disposition=(
            source.disposition.value
            if source.disposition
            in (
                CandidateDisposition.UNVERIFIED,
                CandidateDisposition.CONFIRMED,
            )
            and source.disposition is not None
            else None
        ),
    )


def _index(
    projection: RelationProjection,
    goal: PathGoal,
    lookup: Callable[[str], EvidenceRecord | None],
    deadline: float,
) -> tuple[dict[tuple, list[_Edge]], dict[tuple, list[PathGap]], bool]:
    config = goal.kind is PathKind.CONFIGURATION_DEPENDENCY
    relation_rows: dict[str, ProjectedRelation] = {}
    for group in projection.groups:
        for row in group.rows:
            if monotonic() >= deadline:
                return {}, {}, True
            relation_rows[row.source.record_ref] = row
    edges: dict[tuple, list[_Edge]] = defaultdict(list)
    gaps: dict[tuple, list[PathGap]] = defaultdict(list)
    for group in projection.groups:
        if monotonic() >= deadline:
            return edges, gaps, True
        kind = group.summary.relation_type
        if kind not in ({_BINDING} if config else _TOPOLOGY):
            continue
        choices = sorted(group.rows, key=lambda row: not row.trusted)
        seen: set[tuple] = set()
        for row in choices:
            if monotonic() >= deadline:
                return edges, gaps, True
            if config and goal.policy_stage and row.left.identity.get("stage") != goal.policy_stage:
                continue
            source = row.source
            blocked = (
                bool(group.summary.conflicting_relation_refs)
                or "IDENTITY_CONFLICT" in source.reasons
                or source.disposition
                in (
                    CandidateDisposition.CONTRADICTED,
                    CandidateDisposition.DISPUTED,
                )
                or any(p.status is PremiseStatus.REFUTED for p in source.required_premises)
            )
            config_forward = (
                goal.start.object_type is ObjectType.ROUTING_POLICY
                and goal.target is not None
                and goal.target.object_type is ObjectType.BGP_PEER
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
                                            *hop.record_refs,
                                            *source.authority_refs[:4],
                                            *group.summary.conflicting_relation_refs[:4],
                                        )
                                    )
                                ),
                                evidence_refs=hop.evidence_refs,
                                finding_refs=tuple(
                                    ref for p in source.required_premises for ref in p.finding_refs
                                ),
                                observation_refs=hop.observation_refs,
                            )
                        )
                    continue
                # Stable grouping retains alternatives with distinct evidence time slices.
                signature = (inverse, row.trusted, source.version_anchor, source.observation_refs)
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
                            and source.record_ref in item.supporting_relation_refs
                        ),
                        None,
                    )
                    if reciprocal is not None:
                        references = tuple(
                            dict.fromkeys(
                                (
                                    *hop.record_refs,
                                    *reciprocal.supporting_relation_refs,
                                )
                            )
                        )
                        supporting = tuple(
                            other
                            for ref in references[1:]
                            if (other := relation_rows.get(ref)) is not None and other.trusted
                        )
                        corroborated = not reciprocal.unmet_premises and (
                            len(supporting) + 1 == len(references)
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
                                "record_refs": references if corroborated else hop.record_refs,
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
                edges[key].append(
                    _Edge(hop, materials, not row.trusted and not hop.origin.model_proposed)
                )
            if config and row.trusted and not blocked and goal.target_prefix_list is not None:
                for item in group.summary.compositions:
                    if (
                        item.kind != "BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE"
                        or source.record_ref not in item.supporting_relation_refs
                        or item.prefix_list != goal.target_prefix_list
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
    goal: PathGoal,
    reached: bool,
) -> StructuralPath:
    verdict = _joint(edges, goal.kind is PathKind.CONFIGURATION_DEPENDENCY)
    complete = (
        reached
        and verdict is EvidenceApplicability.APPLICABLE
        and goal.kind is not PathKind.BEHAVIOR_CANDIDATE
        and not any(edge.blocked or edge.hop.origin.model_proposed for edge in edges)
    )
    return StructuralPath(
        hops=tuple(edge.hop for edge in edges),
        reaches_target=reached,
        completeness="COMPLETE" if complete else "PARTIAL",
        joint_applicability=verdict.value,
        root_observation_count=len({ref for edge in edges for ref in edge.hop.observation_refs}),
    )


def reconstruct_path(
    goal: PathGoal,
    projection: RelationProjection,
    lookup: Callable[[str], EvidenceRecord | None],
    *,
    deadline: float | None = None,
) -> PathResult:
    """Bounded typed BFS over the full authorized projection, with open-world gaps."""
    stop = min(monotonic() + 0.25, deadline) if deadline is not None else monotonic() + 0.25
    topology = goal.kind is not PathKind.CONFIGURATION_DEPENDENCY
    adjacency, rejected, timed_out = _index(projection, goal, lookup, stop)
    start = _node(goal.start, topology)
    queue: deque[tuple[ObjectRef, tuple[_Edge, ...], frozenset[tuple]]] = deque(
        [(goal.start, (), frozenset({start}))]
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

    while queue and len(complete) < goal.max_paths and not timed_out:
        frontier, chain, nodes = queue.popleft()
        key = _node(frontier, topology)
        remember(rejected.get(key, ()))
        if len(chain) == goal.max_hops:
            limited |= bool(adjacency.get(key))
            if chain and len(partial) < goal.max_paths:
                partial.append(_path(chain, goal, False))
            continue
        extended = False
        for edge in adjacency.get(key, ()):
            timed_out = monotonic() >= stop
            if timed_out or examined >= _MAX_STATES:
                limited = True
                break
            examined += 1
            hop = edge.hop
            if not chain and not _matches(goal.start, hop.start, topology):
                continue
            if (
                hop.direction == "LOCAL_COMPOSITION"
                and chain
                and not set(hop.record_refs).intersection(chain[-1].hop.record_refs)
            ):
                continue
            end = hop.end
            identity = _node(end, topology) if end is not None else ("prefix_list", hop.prefix_list)
            if identity in nodes:
                if chain and not set(hop.record_refs).intersection(chain[-1].hop.record_refs):
                    remember(
                        (
                            PathGap(
                                reason="RELATION_GAP",
                                frontier=frontier,
                                detail="A cited relation returns to a visited node.",
                                relation_refs=hop.record_refs,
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
                and goal.target_prefix_list == hop.prefix_list
                or end is not None
                and goal.target is not None
                and not unresolved
                and _matches(goal.target, end, topology)
            )
            extended = True
            if reached or unresolved or edge.blocked or end is None:
                result = _path(path, goal, reached)
                signature = tuple(
                    (part.start, part.end, part.prefix_list, part.route_map_sequence)
                    for part in result.hops
                )
                signature = tuple(str(part) for part in signature) + (result.completeness,)
                if signature not in visited_paths:
                    visited_paths.add(signature)
                    if result.completeness == "COMPLETE":
                        complete.append(result)
                    elif len(partial) < goal.max_paths:
                        partial.append(result)
                if result.joint_applicability != "APPLICABLE":
                    remember(
                        (
                            PathGap(
                                reason="APPLICABILITY_GAP",
                                frontier=end or hop.start,
                                detail="No common window or snapshot for all path sources.",
                                relation_refs=tuple(
                                    ref for part in result.hops for ref in part.record_refs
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
                                relation_refs=hop.record_refs,
                                evidence_refs=hop.evidence_refs,
                            ),
                        )
                    )
            else:
                assert end is not None
                queue.append((end, path, nodes | {identity}))
        if not extended and len(partial) < goal.max_paths:
            if chain:
                partial.append(_path(chain, goal, False))
            remember(
                (
                    PathGap(
                        reason="RELATION_GAP",
                        frontier=frontier,
                        detail="Inspect the observations for a connection here.",
                        relation_refs=chain[-1].hop.record_refs if chain else (),
                    ),
                )
            )
        if examined >= _MAX_STATES:
            break
    if goal.kind is PathKind.BEHAVIOR_CANDIDATE:
        remember(
            (
                PathGap(
                    reason="CAPABILITY_GAP",
                    frontier=goal.start,
                    detail="The available structural observations establish no per-flow behavior.",
                ),
            )
        )
    limited |= len(complete) >= goal.max_paths and bool(queue)
    if limited or timed_out:
        gaps.append(
            PathGap(
                reason="DEADLINE_EXCEEDED" if timed_out else "SEARCH_LIMIT_REACHED",
                frontier=goal.start,
                detail="The bounded structural search left states unexplored.",
            )
        )
    paths = tuple((complete + sorted(partial, key=lambda path: -len(path.hops)))[: goal.max_paths])
    return PathResult(
        goal=goal,
        paths=paths,
        gaps=tuple(gaps),
        states_examined=examined,
        completeness="COMPLETE" if complete else "PARTIAL" if paths else "UNKNOWN",
        search_limited=limited or timed_out,
        omitted_gaps=omitted,
    )
