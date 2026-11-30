"""Bounded, read-only projection of a committed diagnosis and its archived evidence."""

from dataclasses import dataclass, field
from json import dumps
from typing import cast

from pydantic import JsonValue

from anthill.case.diagnosis_graph_export import load_snapshot
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus, ObservationStatus
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.observations import ObservationRecord
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputWindow
from anthill.repair.contracts import EvidenceQuery

INITIAL_EVIDENCE_LIMIT = 8
EVIDENCE_INDEX_LIMIT = 32


@dataclass
class DiagnosisHandoff:
    case: CaseRecord
    result: DiagnosisResult
    context: dict[str, JsonValue]
    materials: dict[str, tuple[EvidenceRecord, ObservationRecord]]
    store: SQLiteDomainStore
    allow_raw_output: bool
    delivered_refs: set[str] = field(default_factory=set)
    windows: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    inspected: dict[tuple[str, int | None], dict[str, JsonValue]] = field(default_factory=dict)

    def inspect(self, query: EvidenceQuery) -> tuple[dict[str, JsonValue], bool]:
        row = self.materials.get(query.evidence_ref)
        if row is None:
            return {"evidence_ref": query.evidence_ref, "gap": "EVIDENCE_NOT_AVAILABLE"}, False
        evidence, observation = row
        key = (query.evidence_ref, query.byte_offset)
        if key in self.inspected:
            return self.inspected[key], False
        material = _source(evidence, observation)
        if evidence.fact.get("kind") != "raw_cli":
            if len(dumps(evidence.fact, ensure_ascii=False).encode()) <= MAX_WINDOW_BYTES:
                material["fact"] = evidence.fact
            else:
                material["fact_omitted"] = True
        window, gap = self._read_window(evidence, observation, query.byte_offset)
        new_window = False
        if window is not None:
            assert window.ref is not None
            material["raw_window"] = {
                "stream": "stdout",
                "digest": window.ref.digest,
                "start_byte": window.start_byte,
                "end_byte": window.end_byte,
                "start_line": window.start_line,
                "text": window.text,
            }
            covered = self.windows.setdefault(observation.observation_id, [])
            cursor = window.start_byte
            for low, high in sorted(covered):
                if low > cursor:
                    break
                cursor = max(cursor, high)
            new_window = cursor < window.end_byte
            if new_window:
                covered.append((window.start_byte, window.end_byte))
        else:
            material["raw_gap"] = gap
        usable = "fact" in material or window is not None
        first_delivery = usable and evidence.evidence_id not in self.delivered_refs
        if usable:
            self.delivered_refs.add(evidence.evidence_id)
        if window is not None or ("fact" in material and query.byte_offset is None):
            self.inspected[key] = material
        return material, first_delivery or new_window

    def _read_window(
        self, evidence: EvidenceRecord, observation: ObservationRecord, byte_offset: int | None,
    ) -> tuple[RawOutputWindow | None, str | None]:
        if not self.allow_raw_output:
            return None, "RAW_OUTPUT_DISABLED"
        stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
        if stdout is None or not stdout.captured_bytes:
            return None, "ARCHIVED_STDOUT_UNAVAILABLE"
        offset = byte_offset or 0
        if offset >= stdout.captured_bytes:
            return None, "OFFSET_OUT_OF_RANGE"
        try:
            if byte_offset is None and (span := evidence.source_span) is not None:
                window = self.store.read_raw_output(
                    self.case, observation.observation_id, "stdout", line=span.raw_line_start,
                    after=min(20, span.raw_line_end - span.raw_line_start),
                )
            else:
                window = self.store.read_raw_output(
                    self.case, observation.observation_id, "stdout",
                    byte_range=(offset, min(offset + MAX_WINDOW_BYTES, stdout.captured_bytes)),
                )
        except (DomainError, OSError):
            return None, "ARCHIVED_STDOUT_UNAVAILABLE"
        if not window.text.strip():
            return None, "ARCHIVED_STDOUT_WINDOW_EMPTY"
        return window, None


def _source(evidence: EvidenceRecord, observation: ObservationRecord) -> dict[str, JsonValue]:
    request = observation.request
    assert request is not None  # The handoff only indexes authorized, committed requests.
    stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
    return {
        "evidence_ref": evidence.evidence_id,
        "subject_key": evidence.subject_key,
        "kind": evidence.fact.get("kind"),
        "device": request.device,
        "operation": request.operation,
        "command": evidence.fact.get("command", request.args.get("command")),
        "source_command": observation.payload.get("source_command"),
        "capture_projection": observation.payload.get("capture_projection"),
        "observation_id": observation.observation_id,
        "source_config_digest": evidence.source_config_digest,
        "collected_at": observation.collected_at.isoformat(),
        "version": evidence.version.model_dump(mode="json"),
        "configuration_source": (
            evidence.source_span.model_dump(mode="json") if evidence.source_span else None
        ),
        "stdout_bytes": stdout.captured_bytes if stdout else None,
        "capture_complete": stdout.capture_complete if stdout else None,
    }


def evidence_record(material: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Keep audit provenance without duplicating raw stdout or normalized facts."""
    recorded = {key: value for key, value in material.items() if key != "fact"}
    if isinstance(window := recorded.get("raw_window"), dict):
        recorded["raw_window"] = {key: value for key, value in window.items() if key != "text"}
    return recorded


def _graph_projection(
    store: SQLiteDomainStore,
    result: DiagnosisResult,
    materials: dict[str, tuple[EvidenceRecord, ObservationRecord]],
    evidence_refs: tuple[str, ...],
    gaps: list[JsonValue],
) -> dict[str, JsonValue] | None:
    try:
        snapshot = load_snapshot(store.path, result.case_id)
        if snapshot.result != result:
            raise ContractViolation("REPAIR_TERMINAL_RESULT_MISMATCH")
    except (ValueError, DomainError):
        gaps.append({
            "code": "TERMINAL_GRAPH_UNAVAILABLE",
            "detail": "The terminal diagnosis graph is unavailable or mismatched.",
        })
        return None

    fault_view = snapshot.view("fault_causal")
    gaps.extend(cast(list[JsonValue], fault_view["limitations"][:12]))
    selected = {("hypothesis", ref) for ref in result.proposal.selected_hypotheses}
    selected.update(("evidence", ref) for ref in evidence_refs if ref in materials)
    observations = {observation.observation_id for _, observation in materials.values()}
    edges = [
        edge for edge in snapshot.graph.edges
        if (
            (edge.source_kind, edge.source) in selected
            or (edge.target_kind, edge.target) in selected
        )
        and (edge.source_kind != "evidence" or edge.source in materials)
        and (edge.target_kind != "evidence" or edge.target in materials)
        and (edge.source_kind != "observation" or edge.source in observations)
        and (edge.target_kind != "observation" or edge.target in observations)
    ][:24]
    selected.update((edge.source_kind, edge.source) for edge in edges)
    selected.update((edge.target_kind, edge.target) for edge in edges)
    return cast(dict[str, JsonValue], {
        "terminal_sequence": snapshot.terminal_sequence,
        "evidence_version": snapshot.graph.evidence_version,
        "nodes": [
            {
                "id": node.id, "kind": node.kind, "label": node.label[:240],
                "status": node.status,
            }
            for node in snapshot.graph.nodes if (node.kind, node.id) in selected
        ][:32],
        "edges": [edge.model_dump(mode="json") for edge in edges],
    })


def load_handoff(
    store: SQLiteDomainStore, case_id: str, *, allow_raw_output: bool,
) -> DiagnosisHandoff:
    with store.transaction(write=False) as tx:
        try:
            case = tx.get(case_id)
        except KeyError as exc:
            raise ContractViolation("REPAIR_CASE_NOT_FOUND") from exc
        result = case.diagnosis_result
        if (
            case.status is not CaseStatus.COMPLETED or result is None
            or result.case_id != case_id or result.case_revision != case.revision
        ):
            raise ContractViolation("REPAIR_REQUIRES_COMPLETED_DIAGNOSIS")
        try:
            scope = tx.scope(case_id, result.proposal.scope_revision)
        except KeyError as exc:
            raise ContractViolation("REPAIR_DIAGNOSIS_SCOPE_NOT_FOUND") from exc
        observations = {row.observation_id: row for row in tx.observations(case_id)}
        evidence = {row.evidence_id: row for row in tx.evidence(case_id)}

    anchor_refs = tuple(anchor.evidence_ref for anchor in result.proposal.anchors)
    rca_refs = tuple(dict.fromkeys((*anchor_refs, *result.evidence_ids, *result.evidence_versions)))
    ordered_refs = dict.fromkeys((*rca_refs, *evidence))
    permissions = ReadPermissionPolicy(
        set(case.task.allowed_operations), set(case.task.denied_operations),
    )
    materials = {}
    for ref in ordered_refs:
        row = evidence.get(ref)
        if (
            row is None or result.config_epoch is None
            or row.version.config_epoch != result.config_epoch
        ):
            continue
        if ref in result.evidence_versions and row.version != result.evidence_versions[ref]:
            continue
        origin = observations.get(row.observation_id)
        if (
            origin is None or origin.status is not ObservationStatus.SUCCEEDED
            or origin.request is None
            or (origin.request.task_ref or "").startswith("repair:")
        ):
            continue
        if not origin.matches_request(origin.request):
            continue
        try:
            permissions.check(case.task, origin.request)
        except DomainError:
            continue
        materials[ref] = (row, origin)
        if len(materials) >= EVIDENCE_INDEX_LIMIT:
            break

    gaps: list[JsonValue] = []
    if missing := sorted(set(rca_refs) - materials.keys()):
        gaps.append({"code": "RCA_EVIDENCE_UNAVAILABLE", "evidence_refs": list[JsonValue](missing)})
    if not any(anchor.kind == "CONFIGURATION" for anchor in result.proposal.anchors):
        gaps.append({"code": "CONFIGURATION_ANCHOR_UNAVAILABLE"})
    graph = _graph_projection(store, result, materials, rca_refs, gaps)
    context = cast(dict[str, JsonValue], {
        "diagnosis": {
            "conclusion": result.localization,
            "configuration_anchors": [
                anchor.model_dump(mode="json") for anchor in result.proposal.anchors
                if anchor.kind == "CONFIGURATION"
            ],
            "other_anchors": [
                anchor.model_dump(mode="json") for anchor in result.proposal.anchors
                if anchor.kind != "CONFIGURATION"
            ],
            "mechanisms": result.mechanisms,
            "causal_adequacy": (
                result.proposal.causal_adequacy.model_dump(mode="json")
                if result.proposal.causal_adequacy else None
            ),
        },
        "baseline": {
            "case_id": case_id,
            "case_revision": result.case_revision,
            "rca_ref": f"diagnosis-result:{case_id}",
            "scope_revision": scope.revision,
            "evidence_version": result.proposal.evidence_version,
            "config_epoch": result.config_epoch,
            "freshness": "HISTORICAL_ONLY",
            "limitation": "The archived baseline has no live freshness or drift check.",
        },
        "diagnosis_task": {
            "question": case.task.question,
            "goal": case.task.goal.model_dump(mode="json"),
            "protocol_domains": sorted(scope.protocol_domains),
            "observation_targets": sorted(scope.observation_targets),
            "fault_search_targets": sorted(scope.fault_search_targets),
        },
        "explanation_graph": graph,
        "evidence_index": [_source(*material) for material in materials.values()],
        "knowledge_gaps": gaps,
    })
    handoff = DiagnosisHandoff(case, result, context, materials, store, allow_raw_output)
    initial_refs = [ref for ref in rca_refs if ref in materials][:INITIAL_EVIDENCE_LIMIT]
    initial = [
        handoff.inspect(EvidenceQuery(evidence_ref=ref))[0] for ref in initial_refs
    ]
    context["relevant_evidence"] = list[JsonValue](initial)
    delivered_config = {}
    for anchor in result.proposal.anchors:
        if anchor.kind != "CONFIGURATION":
            continue
        locator = (anchor.fault_port or anchor.subject_key).casefold()
        for item in initial:
            projection = item.get("capture_projection")
            window = item.get("raw_window")
            if (
                str(item["device"]).casefold() == anchor.device.casefold()
                and isinstance(projection, dict)
                and str(projection.get("interface", "")).casefold() == locator
                and isinstance(projection.get("start_line"), int)
                and isinstance(projection.get("end_line"), int)
                and isinstance(window, dict) and window["start_byte"] == 0
                and window["end_byte"] == item["stdout_bytes"] and item["capture_complete"] is True
            ):
                delivered_config.setdefault(anchor.hypothesis_ref, []).append(item["evidence_ref"])
    unlocated = [
        anchor.hypothesis_ref for anchor in result.proposal.anchors
        if anchor.kind == "CONFIGURATION"
        and anchor.hypothesis_ref not in result.configuration_sources
        and anchor.hypothesis_ref not in delivered_config
    ]
    if unlocated:
        gaps.append({
            "code": "CONFIGURATION_LINE_RANGE_UNAVAILABLE",
            "hypotheses": list[JsonValue](unlocated),
        })
    # Historical prose can mix a request to inspect the block with real intent questions.
    # Keep the text and point to the newly available basis without assuming semantic resolution.
    historical: list[JsonValue] = []
    for gap in gaps.copy():
        if not isinstance(gap, dict) or gap.get("kind") != "unresolved_precondition":
            continue
        refs = gap.get("refs")
        if not isinstance(refs, list):
            continue
        hypotheses = {
            str(ref["id"]) for ref in refs
            if isinstance(ref, dict) and ref.get("kind") == "hypothesis" and "id" in ref
        }
        if hypotheses and hypotheses <= delivered_config.keys():
            basis_refs = {str(ref) for hyp in hypotheses for ref in delivered_config[hyp]}
            historical.append({
                **gap, "status": "REASSESS_WITH_DELIVERED_CONFIGURATION",
                "evidence_refs": list[JsonValue](sorted(basis_refs)),
            })
            gaps.remove(gap)
    if historical:
        context["diagnosis_recorded_preconditions"] = historical
    for item in initial:
        if "raw_gap" in item:
            gaps.append({
                "code": item["raw_gap"], "evidence_ref": item["evidence_ref"],
            })
    return handoff
