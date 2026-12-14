"""从已提交的 Case 材料构造 General Diagnosis 所需的上下文。"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Literal

from anthill.host.budget import BudgetLedger
from anthill.case.records import CaseRecord, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.workbench.views import (
    CapabilitySummary,
    ContextPack,
    ContextPackFocus,
    EvidenceSummary,
    ObservationSummary,
    PackCapabilityTransparency,
    PackTopology,
    PackScope,
    PackTaskConstraints,
)
from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.evidence.status import EvidenceOrigin
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord
from anthill.host.scopes import InvestigationScope
from anthill.evidence.selection import (
    ContextPackEvidence, _epoch_match, _evidence_matches, _normalized, _select_evidence,
)
from anthill.network.capabilities import CapabilityRegistry
from anthill.topology.pool import TopologyPool, content
from anthill.topology.versions import entity_ref
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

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
    observations: Sequence[ObservationRecord] = (),
    relation_projection: TopologyPool | None = None,
    retained_spans: Sequence[EvidenceSpan] = (),
    scoped_operations: frozenset[str] | None = None,
    permitted_context_material: Callable[[str], bool] | None = None,
) -> ContextPack:
    """只读投影同一个 Case 的已提交状态，并用对象线索和条目上限控制材料范围。

    默认沿用活动范围和报告对象线索。调用方可指定确切对象线索来提取
    更窄的视图。已有版本、来源和覆盖声明原样保留；Epoch 匹配只用于提示时效。

    **只投影定位与身份**：证据行给出 `evidence_id`、主体键、来源、覆盖、版本与
    时效，不搬运事实内容。事实原文由已授权的证据访问工具按需读取。
    """
    if not scope.case_id == network_view.case_id == case.case_id:
        raise ContractViolation("CASE_MISMATCH: context pack inputs belong to different cases")
    if scope.task_contract_revision != case.task.revision:
        raise ContractViolation("TASK_REVISION_MISMATCH: context pack scope has a different task")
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
    projection = relation_projection or TopologyPool(case_id=case.case_id)
    if projection.case_id != case.case_id:
        raise ContractViolation("CASE_MISMATCH: topology projection belongs to another case")
    specific_topology_hints = (hints | symptom_hints) - _normalized(tuple(case.task.readable_devices))
    observation_by_ref = {row.observation_id: row for row in observations}
    def tokens(node):
        return _normalized((node.id, node.type, *node.id.split("/")))

    def priority(node):
        return (entity_ref("node", node.id) not in requested_relations,
                not bool(specific_topology_hints & tokens(node)), not bool(hints & tokens(node)), node.id)

    nodes = sorted(projection.nodes.values(), key=priority)
    edges = sorted(projection.edges.values(), key=lambda e: (
        entity_ref("edge", e.id) not in requested_relations,
        min(priority(projection.nodes[k])[:-1] for k in (e.source, e.target)),
        int(e.id[1:]),
    ))
    relations = edges[:limit]
    source_refs = {ref for item in relations for group in item.supports for ref in group.sources}
    # A graph citation is metadata. Deliver bounded, complete fact rows separately
    # when they support already-visible Scoping knowledge.
    shown_sources = set(source_refs)
    for node in nodes[:limit]:
        shown_sources.update(ref for values in node.properties.values() for value in values for ref in value.sources)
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
        specific = bool(specific_topology_hints & _normalized(tuple(obj.identity.values())))
        return (not specific, obj.object_type != "INTERFACE", row.origin is not EvidenceOrigin.EXPLICIT_CONFIG,
                -len(row.fact.get("attributes", {})), sorted(obj.identity.items()), evidence_key(row))

    priority_facts = {ref: index for index, ref in enumerate(sorted(scoped_facts, key=fact_rank)[:max(1, limit // 2)])}
    source_refs.update(scoped_facts)
    evidence = _select_evidence(
        case.case_id, ledger, active, hints, source_refs, detail_ids=detail_ids
    )
    evidence.sort(
        key=lambda record: (
            priority_facts.get(record.evidence_id, limit),
            record.evidence_id not in detail_ids,
            record.evidence_id not in source_refs,
            record.evidence_id not in active,
            _epoch_match(record.version, target) is not EpochMatch.MATCH,
            not _evidence_matches(record, hints),
            -(observation_by_ref[record.observation_id].collected_at.timestamp()
              if record.observation_id in observation_by_ref and observation_by_ref[record.observation_id].collected_at
              else 0),
            evidence_key(record),
        )
    )
    shared_source_counts = _shared_source_counts(tuple(active.values()))
    visible_evidence = tuple(
        _evidence_summary(
            record,
            active=record.evidence_id in active,
            target=target,
            shared_source_count=shared_source_counts.get(record.observation_id, 1),
        )
        for record in evidence[: selection.evidence_max_items or limit]
    )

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
        adapter_can_read_operations=tuple(sorted(capabilities.operations)),
        policy_allowed_operations=tuple(sorted(allowed_operations)),
        observed_relation_types=tuple(sorted({edge.relation for edge in projection.edges.values()
                                              if any(g.basis == "observed" for g in edge.supports)})),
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
            nodes=tuple(content(n) for n in nodes[:limit]),
            edges=tuple(content(e) for e in relations),
            omitted_nodes=max(0, len(nodes) - limit),
            omitted_edges=len(edges) - len(relations),
        ),
        evidence_summary=visible_evidence,
        omitted_evidence=len(evidence) - len(visible_evidence),
        available_capabilities=tuple(
            CapabilitySummary(
                operation=capability.operation,
                required_parameters=capability.required_parameters,
            )
            for capability in (capabilities.get(name) for name in sorted(allowed_operations))
        ),
        capability_transparency=capability_transparency,
        budget_stage=budget_stage,
        remaining_budget={
            resource: budget.remaining(resource) for resource in sorted(budget.limits)
        } if scoped_operations is None else {},
        observation_summary=summaries,
        omitted_observations=len(visible_observations) - len(summaries),
        retained_spans=visible_retained_spans,
        omitted_retained_spans=omitted_retained_spans,
    )
    return pack.model_copy(deep=True)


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


def _evidence_summary(
    record: EvidenceRecord,
    *,
    active: bool,
    target: ContextEpochs,
    shared_source_count: int = 1,
) -> EvidenceSummary:
    """投影证据身份、来源、覆盖、版本与时效，不搬运事实内容本身。

    事实原文属于权威 `EvidenceRecord`，需要明细时由已授权的证据访问工具读取；
    此处只给出定位与可审计身份。`shared_source_count` 是 P2-1 谱系去重视图：
    本 Case 里与该证据共享同一源观测的证据条数（`>=1`），由
    `_shared_source_counts` 在全量活跃证据上算好传入，不随可见子集的裁剪变化。
    """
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
