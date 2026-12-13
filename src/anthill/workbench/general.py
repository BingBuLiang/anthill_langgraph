"""Fit authorized working windows under the existing scope."""

from collections.abc import Callable

from anthill.workbench import working_set
from anthill.workbench.projection import suppress_delivered_fact_duplicates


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
