"""Verify sources of actual model disclosures without recreating delivery grants."""

from collections.abc import Callable
from functools import partial
from json import JSONDecodeError, loads
from typing import TYPE_CHECKING, Never

from anthill.case.orchestration.report_admission import pending_report_disclosable, report_disclosable
from anthill.communication.delivery import report_disclosures
from anthill.evidence.disclosure import (
    disclosed_records, freeze_disclosed_material, verify_disclosed_material,
)
from anthill.workbench.history_projection import scan_projected_sources
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.permissions import ReadPermissionPolicy
from anthill.topology.versions import topology_version
from anthill.reasoning.versions import canonical_ref
from anthill.communication.messages import CommunicationSourceProof
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.host.native_tools import _remove_json_trailing_commas
from anthill.knowledge.skills import SkillSessionState, evaluate_applicability
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import RawOutputError
from anthill.topology.query import TopologySelection, original_report_proof


if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess


def require_shareable_report_wire(
    session: DiagnosisSession, material: Callable, payload: dict, results: tuple[dict, ...],
) -> None:
    """Recheck only Host-authored REPORT deliveries/indices in the selected payload."""
    refs, pending = report_disclosures(payload, results, session.trace.events)
    if refs:
        known = {report.report_ref: report for report in session.completed_reports.values()}
        if any(
            ref not in known or not (
                pending_report_disclosable(session, known[ref], material) if ref in pending
                else report_disclosable(session, known[ref], material)
            ) for ref in refs
        ):
            raise PermissionDenied("MODEL_WIRE_REPORT_UNAUTHORIZED")


def bind_disclosed_sources(
    session: DiagnosisSession,
    payload: dict,
    results: tuple[dict, ...],
    *,
    permitted: Callable[[ObservationRecord], bool],
    relations: Callable[[], TopologySelection],
    access: "EvidenceAccess | None",
    skills: SkillSessionState,
    report_material: Callable | None = None,
    archive_proofs: dict[tuple[str, str, str], tuple[int, ...]] | None = None,
    on_archive_error: Callable[[str, OutputStream, str, RawOutputError], None] | None = None,
) -> Callable[..., None]:
    """Bind Host-authored source identities from one actual request, not its receipts.

    The caller binds a response to this proof and the proof of every old batch
    actually sent with the request. This also covers prose and parameters that
    paraphrase previously disclosed material without including source IDs.
    """
    task, epochs, case_id = session.case.task, session.epochs, session.case.case_id
    raw_policy = session.allow_model_raw_output, access is not None and access.allow_text
    policy = ReadPermissionPolicy.for_task(task)
    observation_ids: set[str] = set()
    evidence_ids: set[str] = set()
    archive_ids: set[tuple[str, OutputStream, str, int | None]] = set()
    topology: dict[str, set[str]] = {}
    topology_sources: set[str] = set()
    spans: set[str] = set()
    receipts: set[str] = set()
    sent_windows: set[str] = set()
    reports: set[str] = set()
    communications: set[str] = set()
    skill_slices: set[tuple[str, str, str, str]] = set()
    known_reports = {
        item.report_ref: item for item in session.completed_reports.values() if item.report_ref
    }

    def source(ref: str, *, graph_provenance: bool = False) -> bool:
        if locator := source_locator(ref):
            obs, _, _, _ = locator
            observation_ids.add(obs)
            topology_sources.add(ref)
        elif ref.startswith("obs:"):
            observation_ids.add(ref)
        elif ref.startswith("observation:"):
            observation_ids.add(ref.removeprefix("observation:"))
        elif ref.startswith("ev:"):
            evidence_ids.add(ref)
        elif ref.startswith("span:"):
            spans.add(ref)
        elif ref.startswith("receipt:"):
            if graph_provenance:
                # A Host-projected graph reference points to the producer's
                # confirmed source. Apply the same verified locator contract
                # as topology support; do not grant the recipient that Receipt.
                topology_sources.add(ref)
            else:
                receipts.add(ref.removeprefix("receipt:"))
        elif ref.startswith("REPORT:"):
            reports.add(ref)
        elif ref.startswith("communication:"):
            communications.add(ref)
        elif ref.startswith(("topology:node:", "topology:edge:")):
            key = canonical_ref(ref)
            versions = topology.setdefault(key, set())
            if key != ref:
                versions.add(ref.rsplit("@", 1)[1])
        else:
            return False
        return True

    scan = partial(
        scan_projected_sources, known_reports=known_reports, source=source,
        observation_ids=observation_ids, archive_ids=archive_ids,
        sent_windows=sent_windows, skill_slices=skill_slices,
    )
    proposal = payload.get("history_assistant")
    scan((payload, *results), host=True)
    host_reports = reports.copy()
    proposal_uncertain = False

    def argument_pairs(pairs: list[tuple[str, object]]) -> dict:
        # Check all duplicate values before JSON's last-value projection.
        for key, value in pairs:
            scan({key: value})
        return dict(pairs)

    if isinstance(proposal, dict):
        for call in proposal.get("tool_calls", ()):
            raw = call.get("function", {}).get("arguments")
            if isinstance(raw, str):
                try:
                    loads(_remove_json_trailing_commas(raw), object_pairs_hook=argument_pairs)
                except (JSONDecodeError, RecursionError):
                    proposal_uncertain = True
    # Read actual source pins hidden by the compact topology Workbench, rather
    # than treating an unchanged node ID as proof for a historical attribute.
    basis = relations().citation_basis() if topology else {}
    pinned_exact = {}
    report_only = set()
    unbound = set()
    inventory_bound = False
    for key, versions in tuple(topology.items()):
        row = basis.get(key)
        if row is None or (versions and versions != {topology_version(row)}):
            unbound.add(key)
            continue
        supports = (
            *row.get("sources", ()),
            *(support for group in row.get("attribute_sources", {}).values() for support in group),

        )
        known = True
        for support in supports:
            refs = (
                *support.get("refs", ()),
                *support.get("material_refs", ()),
                *((support.get("validation") or {}).get("locators", ())),
            )
            if not refs:
                known = False
            for ref in refs:
                if ref == session.inventory.source_ref:
                    inventory_bound = True
                elif ref.startswith(("receipt:", "span:")):
                    # A producer's receipt can support already-authorized
                    # topology without becoming the receiver's raw delivery.
                    # Direct references collected from Wire stay independent.
                    topology_sources.add(ref)
                elif not source(ref):
                    known = False
        if row.get("resolution") == "UNRESOLVED":
            report_only.add(key)
            pinned_exact[key] = original_report_proof(row)
        elif row.get("binding_refs") or not supports or not known:
            pinned_exact[key] = row

    def denied() -> Never:
        raise PermissionDenied("MODEL_WIRE_HISTORY_SOURCE_UNAUTHORIZED")

    def records(tx):
        return disclosed_records(
            tx, case_id, ledger=session.ledger, observations=observations,
            observation_ids=observation_ids, evidence_ids=evidence_ids, archive_ids=archive_ids,
        )

    def snapshot():
        if session.store is None:
            return records(None)
        with session.store.transaction(write=False) as tx:
            if tx.get(case_id).task != task:
                denied()
            return records(tx)

    observations = (
        {row.observation_id: row for row in session.committed_observations}
        if session.store is None
        else {}
    )
    try:
        original = snapshot()
    except (PermissionDenied, ContractViolation, UnsupportedCapability):
        original = None
    inventory = session.inventory
    # A model-origin literal naming a nonexistent report is not disclosure
    # of a real report. Retain the actual failed proposal and correction, but
    # never allow that literal to become a bypass for a later known report.
    unknown_proposals = reports - host_reports - known_reports.keys()
    reports.difference_update(unknown_proposals)
    report_snapshots = {
        item.report_ref: item
        for item in session.completed_reports.values()
        if item.report_ref in reports
    }
    archive_stamps = {} if archive_proofs is None else archive_proofs

    def verify(recipient: Callable[[ObservationRecord], bool] | None = None) -> None:
        if (
            original is None
            or session.case.case_id != case_id
            or session.case.task != task
            or session.epochs != epochs
            or raw_policy
            != (
                session.allow_model_raw_output,
                access is not None and access.allow_text,
            )
            or unbound
            or proposal_uncertain
        ):
            denied()
        if access is not None:
            access.require_command_disclosures((payload, *results))
        if snapshot() != original:
            denied()
        for row in original[0].values():
            if (
                row is None
                or row.request is None
                or not row.matches_request(row.request)
                or not permitted(row)
                or (recipient is not None and not recipient(row))
            ):
                denied()
            policy.check(task, row.request)
        if not all(original[1].values()):
            denied()
        if topology:
            live = relations().citation_basis()
            if (
                not topology.keys() <= live.keys()
                or any(
                    row != (original_report_proof(live[key]) if key in report_only else live[key])
                    for key, row in pinned_exact.items()
                )
                or (inventory_bound and inventory != session.inventory)
            ):
                denied()
        verify_disclosed_material(
            access, session.committed_observations, archive_ids=archive_ids, spans=spans,
            receipts=receipts - sent_windows, topology_sources=topology_sources,
            archive_stamps=archive_stamps, recipient=recipient, on_archive_error=on_archive_error,
        )
        for skill, section, version, digest in skill_slices:
            doc = skills.registry.get(skill)
            if doc is None or doc.metadata.version != version:
                denied()
            current = (
                doc.metadata.content_digest
                if section == "SKILL"
                else doc.reference_bodies.get(section, ("", "", ""))[1]
            )
            applicability, _ = evaluate_applicability(
                doc.metadata,
                platforms=skills.platforms,
                platform_versions=skills.platform_versions,
                protocol_domains=skills.protocol_domains,
            )
            if current != digest or applicability in {
                "PLATFORM_MISMATCH",
                "PLATFORM_MATCH_VERSION_MISMATCH",
                "PROTOCOL_UNSCOPED",
            }:
                denied()
        if unknown_proposals & {item.report_ref for item in session.completed_reports.values()}:
            denied()
        if reports:
            if recipient is not None:
                denied()  # No delegated REPORT-prose authority in C1.
            if report_material is None or report_snapshots != {
                item.report_ref: item
                for item in session.completed_reports.values()
                if item.report_ref in reports
            }:
                denied()
            require_shareable_report_wire(
                session,
                report_material,
                {"context": {"verification_reports": [{"report_ref": ref} for ref in reports]}},
                (),
            )

    def freeze() -> CommunicationSourceProof:
        # Resolve while the actual input is acknowledged, before any window can
        # be evicted. Later consumers use only these pins and durable authority.
        verify()
        if original is None:
            denied()
        observation_pins, evidence_pins, archives = freeze_disclosed_material(
            access, original, archive_ids=archive_ids, spans=spans,
            receipts=receipts - sent_windows, topology_sources=topology_sources,
        )
        return CommunicationSourceProof(
            observations=observation_pins, evidence=evidence_pins, archives=archives,
            topology=tuple(sorted((key, topology_version(row), key in report_only)
                                  for key, row in pinned_exact.items())),
            skills=tuple(sorted(skill_slices)),
            communications=tuple(sorted(communications | reports)),
            inventory=inventory.source_ref if inventory_bound else None,
        )

    verify.freeze = freeze
    return verify
