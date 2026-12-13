"""从已提交的 Case 材料构造 General Diagnosis 所需的上下文。"""

from __future__ import annotations

import json
from ipaddress import ip_address, ip_network
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Literal

from pydantic import JsonValue

from anthill.host.budget import BudgetLedger
from anthill.entrypoints.intent import derive_network_intents
from anthill.communication.messages import ScopingRequestPayload
from anthill.case.records import CaseRecord, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.evidence.feedback import ReadFeedback
from anthill.knowledge.skill_material import KnowledgeSlice, SkillCatalogEntry, SkillLoadFeedback
from anthill.workbench.views import (
    CapabilitySummary,
    ContextPack,
    ContextPackFocus,
    EpistemicStateSummary,
    EvidenceLineage,
    EvidenceSourceGroup,
    EvidenceSummary,
    ObservationSummary,
    PackCapabilityTransparency,
    PackScope,
    PackTaskConstraints,
    PackTopology,
)
from anthill.evidence.status import EvidenceOrigin
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.excerpts import EvidenceSpan
from anthill.network.reads import READ_CLI
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import (
    RELATION_SPECS, EndpointRef, OpenTopologyObject, RelationOrigin, RouteNextHopRef, object_fingerprint,
)
from anthill.host.scopes import InvestigationScope
from anthill.host.scoping_records import ScopingGoal, ScopingResult
from anthill.topology.details import RelationApplicability, TopologySupport
from anthill.evidence.ledger import source_observation_ids
from anthill.evidence.selection import (
    ContextPackEvidence, _capability_for, _epoch_match, _evidence_matches, _normalized, _select_evidence,
)
from anthill.network.capabilities import CapabilityRegistry, capability_parameters
from anthill.topology.conflicts import _has_relation_conflict
from anthill.topology.pool import TopologyPool
from anthill.topology.query import (
    EdgeQuery,
    TopologySelection,
    select_topology,
    edge_detail,
)
from anthill.network.inventory import AttestedInventory
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

# P0-2 按需明细的条目上限：比默认 `limit` 更宽，但仍是有界投影，绝不整块塞进 Pack。
EVIDENCE_DETAIL_LIMIT = 200
_CONNECTION_RELATIONS = {
    "ROUTE_NEXT_HOP", "PHYSICAL_LINK", "NEIGHBOR_REPORTED", "REFERENCE_BINDING", "REPORTED_CONNECTIVITY",
}


def initial_context(*, lab: str, task: TaskContract, epochs: ContextEpochs) -> dict[str, str]:
    """Render authorized devices and already-bound epochs, never provide authority."""
    context = {"lab": lab, "devices": ",".join(sorted(task.readable_devices))}
    if epochs.config_epoch is not None:
        context["config_epoch"] = epochs.config_epoch
    if epochs.state_epoch is not None:
        context["state_epoch"] = epochs.state_epoch
    return context


def build_context_pack(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    network_view: TopologyPool,
    ledger: ContextPackEvidence,
    capabilities: CapabilityRegistry,
    budget: BudgetLedger,
    budget_stage: Literal["INITIALIZATION", "VERIFICATION"],
    epochs: ContextEpochs | None = None,
    focus: ContextPackFocus | None = None,
    read_feedback: ReadFeedback | None = None,
    observations: Sequence[ObservationRecord] = (),
    relation_projection: TopologySelection | None = None,
    research_topology: bool = False,
    focus_handoff: bool = False,
    show_reference_associations: bool = False,
    prioritize_connection_ports: bool = False,
    acquired_topology: Collection[str] = (),
    skill_catalog: tuple[SkillCatalogEntry, ...] = (),
    omitted_skills: int = 0,
    knowledge_slices: tuple[KnowledgeSlice, ...] = (),
    omitted_knowledge_slices: int = 0,
    skill_feedback: SkillLoadFeedback | None = None,
    retained_spans: Sequence[EvidenceSpan] = (),
    scoped_operations: frozenset[str] | None = None,
    permitted_context_material: Callable[[str], bool] | None = None,
) -> ContextPack:
    """只读投影同一个 Case 的已提交状态，并用对象线索和条目上限控制材料范围。

    默认沿用活动范围和报告对象线索。调用方可指定确切对象线索来提取
    更窄的视图。已有版本、来源和覆盖声明原样保留；Epoch 匹配只用于提示时效。


    **协议无关**：证据事实里哪些字段可见、列表怎么裁剪、哪些标识可用于相关性
    匹配，全部由产出该事实的能力（`ReadCapability.summarize_fact`）决定。
    本模块只按 `EvidenceRecord.capability` 分派，新增协议不需要改这里；
    找不到能力时退化为不依赖协议的安全摘要。
    """
    if not scope.case_id == network_view.case_id == case.case_id:
        raise ContractViolation("CASE_MISMATCH: context pack inputs belong to different cases")
    if scope.task_contract_revision != case.task.revision:
        raise ContractViolation("TASK_REVISION_MISMATCH: context pack scope has a different task")
    if read_feedback is not None and read_feedback.request.case_id != case.case_id:
        raise ContractViolation("READ_FEEDBACK_CASE_MISMATCH")
    target = epochs or ContextEpochs()
    selection = focus or ContextPackFocus()
    limit = selection.max_items
    symptom_hints = _normalized(tuple(
        hint for symptom in case.task.goal.symptoms for hint in symptom.object_hints
    ))
    hints = (
        _normalized(selection.object_hints) if selection.object_hints
        else _normalized(tuple(scope.observation_targets)) | symptom_hints
    )

    active = {record.evidence_id: record for record in ledger.active_for_case(case.case_id)}
    detail_ids = {ref for ref in selection.evidence_detail_ids if ref in active}
    unknown_detail = set(selection.evidence_detail_ids) - detail_ids
    if unknown_detail:
        # P0-2 按需明细只针对**已入库**证据：引用未知/未提交的 evidence_id 是
        # 宿主侧错误，显式拒绝而不是悄悄忽略（明细不应触发任何网络读取）。
        raise ContractViolation(
            "UNKNOWN_EVIDENCE_DETAIL: " + ", ".join(sorted(unknown_detail))
        )
    requested_relations = set(selection.topology_refs)
    recent_read_refs = {read_feedback.observation_id, *read_feedback.evidence_refs} if read_feedback else set()
    projection = relation_projection or select_topology(
        topology=network_view,
        observations=observations, ledger=ledger, capabilities=capabilities, epochs=target,
        invalidations=getattr(ledger, "invalidations", None),
    )
    specific_topology_hints = (hints | symptom_hints) - _normalized(tuple(case.task.readable_devices))
    selected_groups = _select_relation_groups(
        projection, hints, requested_relations, recent_read_refs, specific_topology_hints,
        acquired=set(acquired_topology), task_hints=symptom_hints, research=research_topology,
        observers=_normalized(tuple(scope.observation_targets)),
        route_scopes={(item.device.casefold(), item.vrf, item.interface) for item in scope.targets},
    )
    observation_by_ref = {row.observation_id: row for row in observations}

    def source_order(source: TopologySupport) -> tuple:
        return (
            source.origin.value,
            tuple(sorted(_observation_key(observation_by_ref[ref])
                         for ref in source.observation_refs if ref in observation_by_ref)),
            source.declared_source_refs,
            source.reasons,
        )

    visible_groups = selected_groups if research_topology else selected_groups[:limit]
    # A device match alone can fan out to every local port. Narrow the
    # handoff only when an authorized object matches a more specific task hint.
    # Keep the full exploration view and the underlying Pool intact.
    node_candidates = projection.nodes
    if focus_handoff and research_topology and specific_topology_hints:
        focused_objects = {
            object_fingerprint(node.object) for node in projection.nodes
            if specific_topology_hints & _selection_tokens(node.object)
        }
        if focused_objects:
            visible_groups = [
                group for group in visible_groups
                if group.summary.id in requested_relations
                or group.summary.relation_type in _CONNECTION_RELATIONS
                or _has_relation_conflict(group)
                or any(object_fingerprint(obj) in focused_objects
                       for obj in (group.summary.source_object, group.summary.target_object))
            ]
            focused_objects.update(
                object_fingerprint(obj) for group in visible_groups
                for obj in (group.summary.source_object, group.summary.target_object)
            )
            node_candidates = tuple(
                node for node in projection.nodes
                if node.id in requested_relations or object_fingerprint(node.object) in focused_objects
                or (node.object.object_type == "DEVICE" and hints & _selection_tokens(node.object))
            )
    relations = tuple(
        edge_detail(
            sorted(
                (row for row in group.rows if row.source.applicability is RelationApplicability.CURRENT),
                key=lambda row: source_order(row.source),
            ),
            tuple(sorted(group.summary.conflicting_relation_refs, key=network_view.semantic_key)),
            group.summary.compositions,
        )
        for group in visible_groups
    )
    associations = []
    if show_reference_associations and relations:
        matches = projection.reference_association_view()
        associations = [
            item for row in relations
            if (item := matches.reference_associations(row.id, limit=2)) is not None and item.matches
        ]
    connection_ports = set()
    if prioritize_connection_ports:
        # Keep the ports for a few already-ranked, task-relevant relations ahead
        # of a large flat inventory. Do not promote all ports on a focused device.
        connection_ports.update(
            object_fingerprint(endpoint)
            for row in relations[:4]
            if row.relation_type in _CONNECTION_RELATIONS
            for endpoint in (row.source_object, row.target_object)
            if getattr(endpoint, "object_type", None) == "INTERFACE"
        )
        connection_ports.update(
            object_fingerprint(match.endpoint) for item in associations[:4] for match in item.matches
        )
    nodes = sorted(
        node_candidates,
        key=lambda row: (
            row.id not in requested_relations,
            object_fingerprint(row.object) not in connection_ports,
            not bool(specific_topology_hints & _selection_tokens(row.object)),
            not bool(hints & _selection_tokens(row.object)),
            object_fingerprint(row.object),
        ),
    )
    source_refs = {ref for item in relations for source in item.sources for ref in source.evidence_refs}
    read_refs = set(read_feedback.evidence_refs) & active.keys() if read_feedback else set()
    # A graph citation is metadata. Deliver bounded, complete fact rows separately
    # when they support already-visible Scoping knowledge.
    shown_sources = set(source_refs)
    for node in nodes[:limit]:
        shown_sources.update(
            ref for key in node.attributes for source in node.attribute_sources.get(key, ())
            if source.origin is RelationOrigin.OBSERVATION_DERIVED for ref in source.refs
        )
    scoped_facts = {
        ref for ref in shown_sources if scoped_operations is not None
        and (record := active.get(ref)) is not None and record.fact.get("kind") == VRP_TOPOLOGY_FACT
        and permitted_context_material is not None and permitted_context_material(ref)
        and _epoch_match(record.version, target) is EpochMatch.MATCH
    }
    def evidence_key(record: EvidenceRecord) -> tuple:
        source = observation_by_ref.get(record.observation_id)
        # Raw fact metadata embeds capture identities. Its source gives the stable command and bytes.
        return (
            record.capability or "",
            record.subject_key if record.fact.get("kind") not in {"raw_cli", VRP_TOPOLOGY_FACT} else "",
            record.origin.value,
            _observation_key(source) if source else (),
            json.dumps(record.fact, sort_keys=True, ensure_ascii=False)
            if record.fact.get("kind") != "raw_cli" else "",
            record.version.observed_at.isoformat() if record.version.observed_at else "",
        )

    def fact_rank(ref: str) -> tuple:
        row = active[ref]
        obj = ObjectRef.model_validate(row.fact["object"])
        specific = bool(specific_topology_hints & _selection_tokens(obj))
        return (not specific, obj.object_type != "INTERFACE", row.origin is not EvidenceOrigin.EXPLICIT_CONFIG,
                -len(row.fact.get("attributes", {})), object_fingerprint(obj), evidence_key(row))

    priority_facts = {ref: index for index, ref in enumerate(sorted(scoped_facts, key=fact_rank)[:max(1, limit // 2)])}
    source_refs.update(scoped_facts)
    # Give the new read a bounded window in the same evidence projection. Within
    # that window prefer subject matches and the capability's related fact tokens.
    relevant_read_refs = {
        ref for ref in read_refs if _evidence_matches(active[ref], hints, capabilities)
    }
    recent_detail = set(sorted(
        read_refs, key=lambda ref: (ref not in relevant_read_refs, evidence_key(active[ref])),
    )[:max(1, limit // 2)])
    detail_ids.update(recent_detail)
    evidence = _select_evidence(
        case.case_id, ledger, active, hints, source_refs, capabilities, detail_ids=detail_ids
    )
    evidence.sort(
        key=lambda record: (
            priority_facts.get(record.evidence_id, limit),
            record.evidence_id not in recent_detail,
            record.evidence_id not in detail_ids,
            record.evidence_id not in relevant_read_refs,
            record.evidence_id not in source_refs,
            record.evidence_id not in read_refs,
            record.evidence_id not in active,
            _epoch_match(record.version, target) is not EpochMatch.MATCH,
            not _evidence_matches(record, hints, capabilities),
            -(observation_by_ref[record.observation_id].collected_at.timestamp()
              if record.observation_id in observation_by_ref and observation_by_ref[record.observation_id].collected_at
              else 0),
            evidence_key(record),
        )
    )
    # P2-1 谱系去重：对**当前 Case 的全部活跃证据**（而非被 limit 裁切的可见子集）
    # 计算 Lineage。同源派生多条证据必须按源去重计权（INV-10），但不得因此删除
    # 任何语义不同的事实；不同源观测也不等于统计独立（见 `EvidenceLineage`）。
    lineage = _evidence_lineage(tuple(active.values())) if scoped_operations is None else EvidenceLineage()
    shared_source_counts = _shared_source_counts(tuple(active.values()))
    visible_evidence = tuple(
        _summarize_evidence(
            record,
            capabilities=capabilities,
            active=record.evidence_id in active,
            target=target,
            hints=hints,
            limit=limit,
            shared_source_count=shared_source_counts.get(record.observation_id, 1),
            extended_fact=record.evidence_id in detail_ids,
            include_scoping_fact=record.evidence_id in scoped_facts,
        )
        for record in evidence[: selection.evidence_max_items or limit]
    )

    if read_feedback:
        refs = tuple(row.evidence_id for row in visible_evidence if row.evidence_id in read_refs)
        read_feedback = read_feedback.model_copy(update={
            "evidence_refs": refs,
            "omitted_evidence_refs": len(read_feedback.evidence_refs) - len(refs),
        })

    task = case.task
    allowed_operations = (
        task.allowed_operations & capabilities.operations
    ) - task.denied_operations
    if scoped_operations is not None:
        allowed_operations &= scoped_operations
    # P0-3 能力透明：模型可表达 / 适配器可读 / 策略允许 / 案例已观察到 四面对齐。
    # 模型能表达 VRRP 关系 ≠ 适配器能采集 VRRP（注册表无该操作）；被拒绝或未注册
    # 的操作在读取授权层以 PermissionDenied / UnsupportedCapability 显式拒绝，
    # 不会回落成本例观测里的“空”。
    capability_transparency = PackCapabilityTransparency() if scoped_operations is not None else PackCapabilityTransparency(
        model_expressible_relation_types=tuple(
            relation_type.value for relation_type in sorted(RELATION_SPECS, key=lambda t: t.value)
        ),
        adapter_can_read_operations=tuple(sorted(capabilities.operations)),
        policy_allowed_operations=tuple(sorted(allowed_operations)),
        observed_relation_types=tuple(
            sorted(
                {
                    group.summary.relation_label for group in projection.edges for row in group.rows
                    if row.source.origin is RelationOrigin.OBSERVATION_DERIVED
                }
            )
        ),
        observed_evidence_operations=tuple(
            sorted({record.capability for record in active.values() if record.capability})
        ),
    )
    visible_observations = tuple(
        row
        for row in observations
        if row.case_id == case.case_id and task.can_read(row.device)
        and row.operation in task.allowed_operations - task.denied_operations
    )
    focused_observations = set(selection.observation_refs)
    if read_feedback is not None:
        focused_observations.add(read_feedback.observation_id)
    ordered_observations = sorted(visible_observations, key=lambda row: (
        row.observation_id not in focused_observations,
        not bool(_normalized((row.device,)) & hints),
        -(row.collected_at.timestamp() if row.collected_at else 0),
        _observation_key(row),
    ))
    summaries = tuple(
        ObservationSummary(
            observation_id=row.observation_id,
            device=row.device,
            operation=row.operation,
            status=row.status,
            collected_at=row.collected_at,
            command=_observed_command(row),
            error_code=row.error_code,
            raw_archive_status=row.raw_archive_status,
            raw_archive_error=row.raw_archive_error,
            raw_output_refs=row.raw_output_refs,
            normalization_status=row.normalization_status,
            normalization_error=row.normalization_error,
            truncated=row.truncated,
            epochs=ContextEpochs(
                config_epoch=row.payload.get("config_epoch"),
                state_epoch=row.payload.get("state_epoch"),
            ),
        )
        for index, row in enumerate(ordered_observations)
        if index < limit or row.observation_id in focused_observations
    )
    deduped_spans: list[EvidenceSpan] = []
    seen_span_ids: set[str] = set()
    for span in retained_spans:
        if span.span_id not in seen_span_ids:
            seen_span_ids.add(span.span_id)
            deduped_spans.append(span)
    visible_retained_spans = tuple(deduped_spans[:limit])
    omitted_retained_spans = len(deduped_spans) - len(visible_retained_spans)
    pack = ContextPack(
        case_id=case.case_id,
        diagnosis_goal=task.goal,
        task_constraints=PackTaskConstraints(
            revision=task.revision,
            readable_devices=tuple(sorted(task.readable_devices)),
            denied_read_devices=tuple(sorted(task.denied_read_devices)),
            excluded_fault_targets=tuple(sorted(task.excluded_fault_targets)),
            allowed_operations=tuple(sorted(task.allowed_operations)),
            denied_operations=tuple(sorted(task.denied_operations)),
            allowed_config_sections=tuple(sorted(task.allowed_config_sections)),
            denied_config_sections=tuple(sorted(task.denied_config_sections)),
        ),
        investigation_scope=PackScope(
            scope_id=scope.scope_id,
            revision=scope.revision,
            readiness=scope.readiness,
            readiness_detail=scope.readiness_detail,
            observation_targets=tuple(sorted(scope.observation_targets)),
            fault_search_targets=tuple(sorted(scope.fault_search_targets)),
            frontier_targets=tuple(sorted(scope.frontier_targets)),
            protocol_domains=tuple(sorted(scope.protocol_domains)),
        ),
        target_epochs=target,
        topology=PackTopology(
            nodes=tuple(nodes[:limit]),
            edges=relations,
            reference_associations=tuple(associations[:4]),
            omitted_reference_associations=max(0, len(associations) - 4),
            omitted_nodes=len(projection.nodes) - min(len(nodes), limit),
            omitted_edges=(sum(any(row.source.applicability is RelationApplicability.CURRENT
                                   for row in group.rows) for group in projection.edges) - len(relations)
                           if research_topology else len(selected_groups) - len(relations)),
        ),
        network_intents=derive_network_intents(task) if scoped_operations is None else (),
        evidence_summary=visible_evidence,
        evidence_lineage=lineage,
        omitted_evidence=len(evidence) - len(visible_evidence),
        available_capabilities=tuple(
            CapabilitySummary(
                operation=capability.operation,
                required_parameters=capability.required_parameters,
                parameters=capability_parameters(capability),
            )
            for capability in (capabilities.get(name) for name in sorted(allowed_operations))
        ),
        capability_transparency=capability_transparency,
        budget_stage=budget_stage,
        remaining_budget={
            resource: budget.remaining(resource) for resource in sorted(budget.limits)
        } if scoped_operations is None else {},
        read_feedback=read_feedback,
        observation_summary=summaries,
        omitted_observations=len(visible_observations) - len(summaries),
        skill_catalog=skill_catalog,
        omitted_skills=omitted_skills,
        knowledge_slices=knowledge_slices,
        omitted_knowledge_slices=omitted_knowledge_slices,
        skill_feedback=skill_feedback,
        retained_spans=visible_retained_spans,
        omitted_retained_spans=omitted_retained_spans,
    )
    return pack.model_copy(deep=True)


def _selection_tokens(endpoint: EndpointRef) -> set[str]:
    tokens = tuple(
        value for key, value in endpoint.identity.items()
        if key not in {"observation", "vrf", "afi_safi", "stage"}
    )
    if isinstance(endpoint, OpenTopologyObject):
        tokens += (endpoint.domain_type, *endpoint.scope.values())
    return _normalized(tokens)


def _select_relation_groups(
    projection: TopologySelection, hints: set[str], requested: set[str],
    recent: set[str], specific_hints: set[str], *, acquired: set[str] | None = None,
    task_hints: set[str] | None = None, research: bool = False,
    observers: set[str] | None = None,
    route_scopes: set[tuple[str, str | None, str | None]] | None = None,
) -> list[EdgeQuery]:
    """Rank already authorized positive reports; selection is never route computation."""
    acquired = acquired or set()
    task_hints = task_hints or set()
    addresses = set()
    for value in task_hints | specific_hints:
        try:
            addresses.add(ip_address(value))
        except ValueError:
            pass
    current = [g for g in projection.edges if any(
        row.source.applicability is RelationApplicability.CURRENT for row in g.rows
    )]
    # Scope continuity is observer-local. An identical VRF name on another
    # device (or the same address in another VRF) does not join two reports.
    coverage, via, bindings, locality = set(), {}, set(), {}
    observers = (observers or set()) | hints | task_hints
    route_scopes = route_scopes or set()
    for group in current:
        detail = group.summary
        report = detail.reported_target or detail.target_object
        if detail.relation_type == "ROUTE_NEXT_HOP" and isinstance(report, RouteNextHopRef):
            matching_observer = report.observer.casefold() in observers
            matching_scope = any(device == report.observer.casefold() and vrf is not None
                                 and vrf == report.routing_context and (iface is None or iface == report.out_interface)
                                 for device, vrf, iface in route_scopes)
            recent_source = any(recent.intersection((*row.source.evidence_refs, *row.source.observation_refs))
                                for row in group.rows)
            locality[detail.id] = (0 if matching_scope else 1 if matching_observer else
                                   2 if detail.id in acquired or recent_source else 3)
            if (not research or locality[detail.id] < 3) and any(
                address in ip_network(report.prefix) for address in addresses
            ):
                coverage.add(detail.id)
                bindings.update(detail.binding_refs)
                if report.next_hop:
                    via.setdefault((report.observer, report.routing_context), set()).add(ip_address(report.next_hop))

    ranked = {}
    neighborhood = set()
    for group in current:
        detail = group.summary
        tokens = _selection_tokens(detail.source_object) | _selection_tokens(detail.target_object)
        report = detail.reported_target or detail.target_object
        explicit = detail.id in requested
        corrected = _has_relation_conflict(group)
        acquired_here = detail.id in acquired or any(recent.intersection((*row.source.evidence_refs, *row.source.observation_refs))
                                                     for row in group.rows)
        transit = isinstance(report, RouteNextHopRef) and any(
            addr in ip_network(report.prefix) for addr in via.get((report.observer, report.routing_context), ())
        )
        specific = bool(specific_hints & tokens)
        direct = bool(hints & tokens)
        rib = isinstance(report, RouteNextHopRef)
        # Outside research the existing item limit still applies. Inside it,
        # unmatched bulk RIB rows remain queryable rather than consuming the
        # whole wire merely because their capture just arrived.
        if explicit: rank = 0
        elif corrected: rank = 1
        elif detail.id in coverage or detail.id in bindings: rank = 2
        elif specific or transit: rank = 3
        elif not rib and (direct or acquired_here): rank = 4
        elif not research and (direct or acquired_here): rank = 5
        else: continue
        ranked[detail.id] = rank
        neighborhood.update(group.rows[0].key[1:])
    for group in current:
        detail = group.summary
        if detail.id in ranked or not neighborhood.intersection(group.rows[0].key[1:]):
            continue
        if research and isinstance(detail.reported_target or detail.target_object, RouteNextHopRef):
            continue
        ranked[detail.id] = 6
    return sorted((group for group in current if group.summary.id in ranked), key=lambda group: (
        ranked[group.summary.id],
        locality.get(group.summary.id, 1),
        not any(composition.unmet_premises for composition in group.summary.compositions),
        not any(recent.intersection((*row.source.evidence_refs, *row.source.observation_refs)) for row in group.rows),
        group.rows[0].key,
        tuple(sorted(map(object_fingerprint, (
            group.rows[0].original_source, group.rows[0].original_target,
        )))),
    ))


def _observed_command(row: ObservationRecord) -> str | None:
    command = row.payload.get("executed_command") or row.payload.get("command")
    if not isinstance(command, str) and row.request is not None:
        command = row.request.args.get("command")
    return command if isinstance(command, str) else None


def _observation_key(row: ObservationRecord) -> tuple:
    request = row.request
    return (
        row.device.casefold(), row.operation, _observed_command(row) or "",
        json.dumps((request.args, request.scope.model_dump(mode="json")), sort_keys=True)
        if request else "",
        row.status.value, row.error_code or "",
        tuple(sorted((stream.stream, stream.digest) for stream in row.raw_output_refs)),
    )


def _summarize_evidence(
    record: EvidenceRecord,
    *,
    capabilities: CapabilityRegistry,
    active: bool,
    target: ContextEpochs,
    hints: set[str],
    limit: int,
    shared_source_count: int = 1,
    extended_fact: bool = False,
    include_scoping_fact: bool = False,
) -> EvidenceSummary:
    """由产出该事实的能力决定显示哪些字段，并按条目上限裁剪。

    没有能力指纹（旧记录）或能力已不在注册表里时，退化为**不依赖协议**的安全摘要：
    保留类型、主体、来源、覆盖、版本与引用，不展示任何 `fact` 字段，
    但把未展示的条目数如实记进 `omitted_fact_items`。
    原始回显由调用方在授权和预算允许时单独投影，不在此处读取归档。

    `extended_fact` 只调整已提交结构化事实的条目上限，用于呈现完整的配置事实。
    原始回显的确认交付及当前范围由接收方的 Workbench 在发送时投影。

    `shared_source_count` 是 P2-1 谱系去重视图：本 Case 里与该证据共享同一
    源观测的证据条数（`>=1`），由 `_shared_source_counts` 在全量活跃证据上算好
    传入，不随可见子集的裁剪变化。
    """
    capability = _capability_for(record, capabilities)
    fact: dict[str, JsonValue] = {}
    omitted = len(record.fact)
    if include_scoping_fact and record.fact.get("kind") == VRP_TOPOLOGY_FACT:
        fact = dict(record.fact)
        omitted = 0
    elif capability is not None:
        effective_limit = EVIDENCE_DETAIL_LIMIT if extended_fact else limit
        summary = capability.summarize_fact(
            record.fact, limit=effective_limit, relevant=hints
        )
        fact = dict(summary.fields)
        omitted = summary.omitted
    elif record.fact.get("kind") == "raw_cli":
        fact = {key: value for key, value in record.fact.items() if key != "raw_output_refs"}
        omitted -= len(fact)
    return EvidenceSummary(
        evidence_id=record.evidence_id,
        observation_id=record.observation_id,
        subject_key=record.subject_key,
        origin=record.origin,
        coverage=record.coverage,
        version=record.version,
        epoch_match=_epoch_match(record.version, target),
        active=active,
        parser_version=record.parser_version,
        semantic_model_version=record.semantic_model_version,
        fact=fact,
        omitted_fact_items=omitted,
        shared_source_evidence_count=max(1, shared_source_count),
    )


def _shared_source_counts(records: Sequence[EvidenceRecord]) -> dict[str, int]:
    """统计每个源观测在给定证据集内派生了几条证据（P2-1 谱系）。

    返回 `observation_id -> 证据条数`；只表达“共享次数”，不改变任何记录。
    消费方据此把同一源派生的多条证据按源去重计权（INV-10）。
    """
    counts: dict[str, int] = {}
    for record in records:
        counts[record.observation_id] = counts.get(record.observation_id, 0) + 1
    return counts


def _evidence_lineage(records: Sequence[EvidenceRecord]) -> EvidenceLineage:
    r"""从证据记录集合构造谱系去重视图（P2-1，消费 `source_observation_ids`）。

    - 只把派生 >=2 条证据的源观测记为 `known_shared_sources`（已知非独立）；
    - 独享源观测的证据是“一次物理采样对应一条事实”的正向前提；
    - 只要存在多于一个源观测，`independence_unknown=True`：不同 `observation_id`
      不等于统计独立（同设备重复采集、版本相关性等因素无法从 Lineage 确认）。
    """
    counts = _shared_source_counts(records)
    source_count = len(source_observation_ids(records))
    shared = {
        observation_id: [
            record.evidence_id
            for record in records
            if record.observation_id == observation_id
        ]
        for observation_id, count in counts.items()
        if count >= 2
    }
    groups = tuple(
        EvidenceSourceGroup(
            observation_id=observation_id,
            evidence_count=len(ids),
            evidence_ids=tuple(sorted(ids)),
        )
        for observation_id, ids in sorted(shared.items())
    )
    shared_evidence = sum(count for count in counts.values() if count >= 2)
    unique_evidence = sum(1 for count in counts.values() if count == 1)
    if shared_evidence:
        note = (
            f"shared sources: {shared_evidence} evidence derive from "
            f"{len(shared)} observations; deduplicate by source before independent "
            f"weighting; different observation IDs do not imply statistical independence."
        )
    else:
        note = (
            "no known shared-source evidence; each evidence maps to a distinct "
            "observation, yet different observation IDs still do not imply statistical "
            "independence."
        )
    return EvidenceLineage(
        evidence_count=len(records),
        source_observation_count=source_count,
        shared_source_evidence_count=shared_evidence,
        unique_source_evidence_count=unique_evidence,
        known_shared_sources=groups,
        independence_unknown=source_count > 1,
        deduplication_note=note,
    )


def diagnosis_focus(
    case: CaseRecord, scope: InvestigationScope, state: EpistemicStateSummary, *,
    goal: ScopingGoal | ScopingRequestPayload | None, handoff: ScopingResult | None,
    relation_refs: tuple[str, ...], evidence_refs: tuple[str, ...],
    active_ids: set[str], ledger: ContextPackEvidence,
) -> ContextPackFocus:
    """Retain existing object and evidence hints without granting access to their sources."""
    directed = isinstance(goal, ScopingRequestPayload)
    devices = goal.focus_devices if directed else goal.boundary_devices if goal else ()
    cues = goal.context_cues if directed else ()
    scoping_evidence = (
        (*(ref for ref in cues if ref.startswith("ev:")), *evidence_refs)
        if goal
        else (handoff.evidence_refs if handoff else ())
    )
    if goal is None and handoff is not None:
        relation_refs = (*relation_refs, *handoff.topology_refs)
    goal_hints = (
        tuple(
            dict.fromkeys(
                (
                    *(value for obj in (() if directed else goal.known_objects) for value in obj.identity.values()),
                    *devices,
                )
            )
        )
        if goal
        else tuple(sorted({
            *scope.observation_targets,
            *(hint for symptom in case.task.goal.symptoms for hint in symptom.object_hints),
            *(device for hypothesis in state.hypotheses
              if hypothesis.evidence_assessment != "REFUTED" for device in hypothesis.fault_targets),
        }))
    )
    return ContextPackFocus(
        object_hints=goal_hints,
        evidence_max_items=24 if goal is None else None,
        topology_refs=relation_refs,
        observation_refs=tuple(ref for ref in cues if ref.startswith("obs:"))
        if goal
        else (handoff.observation_refs if handoff else ()),
        evidence_detail_ids=tuple(dict.fromkeys(
            ref for ref in scoping_evidence if ref in active_ids and ledger.get(ref) is not None
        )),
    )


def with_investigation_view(
    result: ContextPack, *, task: TaskContract, scope: InvestigationScope, limit: int,
    readable: frozenset[str], inventory: AttestedInventory, per_device_platform: Mapping[str, str],
    supported: frozenset[str] | None, network_views: list[dict[str, JsonValue]],
    boundary: Collection[str] | None, devices: Collection[str],
    scoped_read_operations: dict[str, list[str]] | None,
) -> ContextPack:
    """Present the supplied role scope. A missing boundary denotes General Diagnosis."""
    focused_devices = scope.observation_targets
    visible_devices = (
        sorted(boundary) if boundary is not None else sorted(
            readable, key=lambda name: (name not in focused_devices, name),
        )[:limit]
    )
    if boundary is None and supported is not None:
        allowed = supported & (task.allowed_operations - task.denied_operations)
        summaries = tuple(row for row in result.available_capabilities if row.operation in allowed)
        if READ_CLI in allowed:
            summaries += (CapabilitySummary(operation=READ_CLI,
                                            required_parameters=("command",)),)
        result = result.model_copy(update={
            "available_capabilities": summaries,
            "capability_transparency": result.capability_transparency.model_copy(update={
                "adapter_can_read_operations": tuple(sorted(supported)),
                "policy_allowed_operations": tuple(sorted(allowed)),
            }),
        })
    return result.model_copy(
        update={
            "question": task.question,
            "inventory_devices": tuple(visible_devices) if boundary is None else (),
            "omitted_inventory_devices": len(readable) - len(visible_devices) if boundary is None else 0,
            "device_platforms": {
                name: per_device_platform[name]
                for name in visible_devices
                if task.can_read(name) and name in per_device_platform
            },
            "device_capabilities": {
                name: {
                    op: status.value
                    for op, status in ops.items()
                    if op in task.allowed_operations - task.denied_operations
                }
                for name, ops in inventory.device_capabilities.items()
                if name in visible_devices and task.can_read(name)
            },
            "authorized_investigation": {
                "network_view_capabilities": network_views,
                "readable_devices": sorted(
                    task.readable_devices - task.denied_read_devices
                ),
                "fault_attribution_exclusions": sorted(
                    task.excluded_fault_targets
                ),
                "comparison_only_devices": sorted(
                    (task.readable_devices - task.denied_read_devices)
                    & task.excluded_fault_targets
                ),
                "investigation_focus_devices": sorted(scope.observation_targets & readable),
                "attribution_candidate_devices": sorted(
                    device for device in readable
                    if task.allows_fault_target(device)
                ),
                "allowed_operations": sorted(
                    task.allowed_operations - task.denied_operations
                ),
            }
            if boundary is None else {
                "network_read_operations_by_device": scoped_read_operations or {},
                "seeds": sorted({item.upper() for item in devices} & boundary),
                "footprint": sorted(scope.observation_targets & boundary),
                "network_view_capabilities": network_views,
            },
        }
    )
