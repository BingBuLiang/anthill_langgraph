"""Render General Diagnosis inputs from current, receiver-authorized facts."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from itertools import islice

from anthill.communication.delivery import report_wire
from anthill.communication.messages import HandoffEnvelope, VerificationReport
from anthill.case.records import OutputSpec
from anthill.workbench.views import ContextPack
from anthill.evidence.status import ObservationStatus
from anthill.evidence.observation_records import ObservationRecord
from anthill.host.scoping_records import ScopingResult
from anthill.evidence.citations import merge_ranges
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.topology.versions import present_topology_versions
from anthill.workbench import working_set
from anthill.workbench.projection import suppress_delivered_fact_duplicates


def general_view(
    context: ContextPack, *, directed: list[dict], envelope: HandoffEnvelope | None,
    handoff_status: str | None, topology_basis: dict, output: OutputSpec | None,
    delivered_versions: Mapping[str, set[int | str]],
) -> dict:
    view = context.model_dump(mode="json", exclude_defaults=True, include={
        "question": True, "diagnosis_goal": True, "task_constraints": True,
        "investigation_scope": True,
        "inventory_devices": True, "omitted_inventory_devices": True,
        "device_platforms": True, "device_capabilities": True,
        "authorized_investigation": {"network_view_capabilities", "comparison_only_devices"},
        "topology": True, "scoping_result": {
            "outcome": True, "return_trigger": True,
            "delegation_id": True, "topology_refs": True, "observation_refs": True,
            "evidence_refs": True, "span_refs": True, "scoping_raw_coverage": True, "stop_reason": True,
            "goal": {"mode", "objective"},
        },
        "observation_summary": True, "omitted_observations": True,
        "evidence_summary": True, "omitted_evidence": True, "retained_spans": True,
        "omitted_retained_spans": True, "cognition_graph": True,
        "epistemic_state": {"hypotheses": {"__all__": {
            "ref", "mechanism", "rationale", "fault_targets", "evidence_assessment",
            "mechanism_version", "snapshot_version",
        }}},
        "available_capabilities": True, "evidence_access_options": True,
        "read_feedback": True, "evidence_access_feedback": True,
        "skill_catalog": True, "omitted_skills": True, "knowledge_slices": True,
        "omitted_knowledge_slices": True, "skill_feedback": True,
    })
    if directed:
        view["directed_scoping_reports"] = directed
    if envelope is not None:
        view["initial_handoff"] = envelope.model_dump(mode="json", exclude_none=True)
        if handoff_status == "PARTIAL_ADMISSION":
            view["initial_handoff_status"] = "PARTIAL_ADMISSION"
            view["initial_handoff_guidance"] = (
                "Some submitted entries were not accepted. Treat the delivered statements as "
                "a subset; sender readiness is not an assessment of this subset or proof of forwarding."
            )
    elif handoff_status is not None:
        view["initial_handoff_status"] = handoff_status
        view["initial_handoff_guidance"] = (
            "No Initial Scoping handoff is available to you. Use only the evidence and topology "
            "independently visible in this Workbench, with their recorded resolution and scope. "
            "Unresolved or unexamined dependencies remain unknown; do not assume path completeness "
            "or actual forwarding."
        )
    for key, fields in (
        ("task_constraints", ("revision",)),
        ("investigation_scope", ("scope_id", "revision")),
    ):
        for name in fields:
            view.get(key, {}).pop(name, None)
    view["evidence_summary"] = [
        row for row in view.get("evidence_summary", ())
        if row["fact"].get("kind") not in ROUTE_PROJECTION_KINDS
    ]
    present_topology_versions(view.get("topology", {}), topology_basis)
    hypotheses = view.get("epistemic_state", {}).get("hypotheses", ())
    if any(row.get("evidence_assessment") != "REFUTED" for row in hypotheses):
        dormant = {
            row["ref"] for row in hypotheses
            if row.get("evidence_assessment") == "REFUTED"
            and row.get("snapshot_version", 1) in delivered_versions.get(
                row["ref"], (),
            )
        }
        for row in (*hypotheses, *(view.get("cognition_graph") or {}).get("nodes", ())):
            if row["ref"] in dormant:
                row.pop("mechanism", None)
                row.pop("rationale", None)
                row["visibility"] = "FOLDED"
    if output is not None:
        view["output_spec"] = output.model_dump(mode="json", exclude_defaults=True)
        if output.fault_reasons_by_locator:
            view["output_spec"]["complete_requires"] = (
                "Each selected anchor needs an exact listed fault_reason and its associated "
                "destination (IP address) or fault_port. Partial and abstain require no scoring line."
            )
    return view


def project_verification_reports(
    view: dict, *, hypotheses: Collection[str], delivered: set[str],
    report_refs: tuple[str, ...], pending_reports: Iterable[VerificationReport],
    disclose: Callable[[str], VerificationReport | None],
    assess: Callable[[str, dict[str, str], list[str]], tuple[set[str], set[str], bool]],
) -> None:
    """Fold already-delivered reports; pending ones expose an index and never a conclusion."""
    view["conclusion_readiness"] = {}
    explicit_reports = set()
    for hypothesis_ref in hypotheses:
        current: list[str] = []
        failures: dict[str, str] = {}
        refs, refutations, blocked_private = assess(hypothesis_ref, failures, current)
        explicit_reports.update(refutations & delivered)
        latest = next((ref for ref in reversed(current) if ref in delivered), None)
        if latest:
            explicit_reports.add(latest)
        newest_support = next((ref for ref in reversed(current) if ref in refs), None)
        if newest_support:
            explicit_reports.add(newest_support)
        limitations = sorted(set(failures.values()) - {"TARGET_MISMATCH", "PREMISE_ONLY"})
        view["conclusion_readiness"][hypothesis_ref] = {
            "eligible_hva_report_refs": sorted(refs),
            **({"report_limitations": limitations} if not refs and limitations else {}),
            **({"authority_unavailable": True} if blocked_private else {}),
            "full_mechanism_refutation_refs": sorted(refutations & delivered),
            **({"independent_full_mechanism": "NO_APPLICABLE_REPORT_DELIVERED"}
               if latest is None else {}),
            "e_gate": (
                "SATISFIED" if refs else "CONTESTED" if refutations
                else "REQUIRES_INDEPENDENT_HVA_REPORT"
            ),
        }
    pending = list(islice(pending_reports, 12))
    remaining = 12 - len(pending)
    recent_refs = explicit_reports | set(report_refs[-remaining:] if remaining else ())
    view["verification_reports"] = [
        {
            "report_ref": report.report_ref, "target_ref": report.target_ref,
            "target_version": report.target_version, "coverage": report.coverage,
            "indexed": True, "delivery_status": "UNCONFIRMED",
        }
        for report in reversed(pending)
    ] + [
        report_wire(report) if report.report_ref in explicit_reports else {
            "report_ref": report.report_ref, "target_ref": report.target_ref,
            "target_version": report.target_version, "coverage": report.coverage,
            "status": report.conclusion, "indexed": True,
        }
        for ref in report_refs if ref in recent_refs and (report := disclose(ref)) is not None
    ]


def project_general_windows(
    payload: dict, *, access, feedback: dict | None, batch_feedback: list[dict],
    all_feedback: list[dict], fits: Callable[[dict], bool], wide_initial_topology: bool,
    allow_terminal_restore: bool,
) -> list[dict]:
    """Fit authorized windows into the existing scope, preserving the formal Handoff."""
    terminal = payload.get("final_turn") is True
    wire = payload["context_pack"]
    wire = suppress_delivered_fact_duplicates(wire, feedback, *batch_feedback)
    restored_reports = {
        report["report_ref"]
        for item in (feedback, *batch_feedback)
        if isinstance(item, dict)
        for report in item.get("verification_reports", ())
        if report.get("report_ref") and report.get("rationale")
    }
    if restored_reports and "verification_reports" in wire:
        wire["verification_reports"] = [
            report for report in wire["verification_reports"]
            if report["report_ref"] not in restored_reports
        ]
    payload["context_pack"] = wire
    # A wide Handoff is a source of authorized references, not an
    # instruction to serialize the entire graph into a single SDK request.
    # Keep its formal record unchanged; only the current ranked view may shrink.
    topology = wire.get("topology", {})
    handoff = wire.get("scoping_result") or {}
    bounded_handoff_view = (
        not terminal and (handoff.get("goal") or {}).get("mode") == "INITIAL_SCOPE"
        and wide_initial_topology
    )
    edges = tuple(topology.get("edges", ()))
    nodes = tuple(topology.get("nodes", ()))
    associations = tuple(topology.get("reference_associations", ()))
    omitted = {k: topology.get("omitted_" + k, 0)
               for k in ("edges", "nodes", "reference_associations")}

    def graph_view(edge_count: int, node_count: int) -> None:
        shown = edges[:edge_count]
        anchors = {row["id"] for row in shown}
        for key, whole, chosen in (
            ("edges", edges, shown), ("nodes", nodes, nodes[:node_count]),
            ("reference_associations", associations,
             tuple(row for row in associations if row["report_ref"] in anchors)),
        ):
            if chosen:
                topology[key] = list(chosen)
            else:
                topology.pop(key, None)
            if count := omitted[key] + len(whole) - len(chosen):
                topology["omitted_" + key] = count
            else:
                topology.pop("omitted_" + key, None)

    def fits_windows(windows: list[dict]) -> bool:
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        if not bounded_handoff_view or not edges and not nodes:
            return fits(payload)
        graph_view(len(edges), len(nodes))
        if fits(payload):
            return True
        # Preserve the highest-ranked whole relationship (with its own
        # typed endpoints / sources) when trying a raw window. No budget
        # increase or bypass if even the minimal authorized projection fails.
        floor = min(1, len(edges))
        graph_view(floor, 0)
        if not fits(payload):
            graph_view(len(edges), len(nodes))
            return False
        low, high = floor, len(edges)
        while low < high:
            mid = (low + high + 1) // 2
            graph_view(mid, 0)
            if fits(payload):
                low = mid
            else:
                high = mid - 1
        kept = low
        low, high = 0, len(nodes)
        while low < high:
            mid = (low + high + 1) // 2
            graph_view(kept, mid)
            if fits(payload):
                low = mid
            else:
                high = mid - 1
        graph_view(kept, low)
        return True

    counters = [
        report for report in wire.get("verification_reports", ())
        if report.get("applicable") and report.get("delivered")
    ]
    if isinstance(current := payload.get("feedback"), dict) and current.get("report_ref"):
        counters.append(current)
    decisions, associated = working_set.projection_basis(wire, confirmed_counter_reports=counters)
    windows = working_set.select_working_set(
        access, all_feedback, fits=fits_windows, confirmed_only=terminal, retain_unconfirmed=True,
        terminal=terminal, decision_refs=decisions, associated_refs=associated,
    )
    if bounded_handoff_view:
        fits_windows(windows)
    if windows:
        payload["evidence_working_set"] = windows
    else:
        payload.pop("evidence_working_set", None)
    if allow_terminal_restore:
        options = working_set.settlement_restore_options(access, windows)
        if options:
            payload["settlement_restore_available"] = True
            payload["settlement"]["restore_options"] = options
            # Never sacrifice existing selected material to display optional actions.
            if not fits(payload):
                payload.pop("settlement_restore_available", None)
                payload["settlement"].pop("restore_options")
    if terminal and payload.get("settlement"):
        payload["settlement"]["may_restore_missing_range"] = bool(payload.get("settlement_restore_available"))
    return windows


def general_handoffs(
    access, invocation: str, *, observe_pins: Sequence[str],
    verification_windows: Collection[tuple[str, int, int | None]],
    observations: Sequence[ObservationRecord], raw_observations: set[str],
    excluded: Collection[str], handoff: ScopingResult | None,
) -> tuple[list[dict], dict[str, dict]]:
    """Prepare only receiver-owned materials under the existing window and archive limits."""
    pending = access.unconfirmed_dispatch_windows()
    locators: dict[tuple[str, int, int | None], str] = {
        (ref, 0, None): "TOOL_RESULT" for ref in observe_pins
    }
    for key in verification_windows:
        locators.setdefault(key, "HANDOFF")
    sources = {row.observation_id: row for row in observations}
    observe_preparation = {}
    scoping_preview_bytes = {}
    scoping_sizes = {}
    if access.raw_turn_capacity() and handoff is not None:
        for row in observations:
            if (
                row.observation_id in raw_observations
                and row.status is ObservationStatus.SUCCEEDED
                and (
                    row.observation_id in handoff.observation_refs
                    or row.device in excluded
                )
                and (hint := access.archived_stdout_hint(row.observation_id))
            ):
                scoping_sizes[row.observation_id] = hint["captured_bytes"]
        scoping_order = list(scoping_sizes)
        if sum(scoping_sizes.values()) > access.raw_turn_capacity():
            scoping_order.sort(key=scoping_sizes.__getitem__)
            scoping_preview_bytes = {
                ref: min(MAX_WINDOW_BYTES, size) for ref, size in scoping_sizes.items()
            }
        for observation_id in scoping_order:
            locators.setdefault((observation_id, 0, None), "HANDOFF")
    feedbacks = []
    for index, locator in enumerate(locators):
        observation_id, start, end = locator
        source = locators[locator]
        row = sources.get(observation_id)
        if row is None:
            continue
        if (hint := access.archived_stdout_hint(
            observation_id, include_incomplete=True, current_only=source == "TOOL_RESULT",
        )) is None:
            continue
        requested_end = end if end is not None else hint["captured_bytes"]
        if not isinstance(requested_end, int):
            continue
        raw_capacity = scoping_preview_bytes.get(observation_id) if (
            source == "HANDOFF" and locator not in verification_windows
        ) else None
        request_end = end
        if source == "HANDOFF" and locator not in verification_windows:
            coverage = access.stdout_coverage(observation_id)
            if coverage is None:
                continue
            limit = requested_end if raw_capacity is None else min(requested_end, raw_capacity)
            gap = next(((left, right) for left, right in coverage["unread_ranges"] if left < limit), None)
            if gap is None:
                continue
            start, right = gap
            if start or right < requested_end:
                request_end = min(right, limit)
        if source == "TOOL_RESULT":
            stdout = next(ref for ref in row.raw_output_refs if ref.stream == "stdout")
            ranges = merge_ranges(pending.get((observation_id, "stdout", stdout.digest), ()))
            if ranges:
                # Do not re-read a fully unresolved capture. For a partial
                # unknown use the next lawful interval, within look limits.
                request_end = requested_end
                for left, right in ranges:
                    if start < left:
                        request_end = min(request_end, left)
                        break
                    start = max(start, right)
                if start >= request_end:
                    continue
                request_end = min(request_end, start + MAX_WINDOW_BYTES)
            elif not hint["capture_complete"]:
                request_end = min(requested_end, start + MAX_WINDOW_BYTES)
        state = access.prepare_handoff(observation_id, request_end, start=start, raw_capacity=raw_capacity)
        if state is not None:
            feedback = {
                **access.revalidate_detached(
                    state, f"{invocation}:handoff:{index}", current_only=source == "TOOL_RESULT",
                )[0],
                "_projection_source": source,
            }
            feedbacks.append(feedback)
            if source == "TOOL_RESULT":
                observe_preparation[observation_id] = feedback
    return feedbacks, observe_preparation
