"""Render General Diagnosis inputs from current, receiver-authorized facts."""

from collections.abc import Callable, Collection, Iterable, Mapping
from itertools import islice

from anthill.communication.delivery import report_wire
from anthill.communication.messages import HandoffEnvelope, VerificationReport
from anthill.contracts.case import OutputSpec
from anthill.contracts.context_pack import ContextPack
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.topology.versions import present_topology_versions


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
