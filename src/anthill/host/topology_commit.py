"""Commit graph changes under the exact model and read authority of the active role."""

from collections.abc import Callable, Collection
from copy import deepcopy
from typing import TYPE_CHECKING

from pydantic import JsonValue

from anthill.contracts.enums import CaseStatus, ObservationStatus
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RouteObservation, TopologyProducer
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.topology_update import DirectedRemovals, StructuralAssertion
from anthill.evidence.topology_sources import (
    assertion_basis, recheck_assertion_basis, recheck_removal_basis, removal_basis, require_removal_sources,
)
from anthill.topology.removals import stage_topology_removals
from anthill.topology.structural_assertions import locate_assertion_subjects, stage_structural_assertion

if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess
    from anthill.host.diagnosis_session import DiagnosisSession
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction


def commit_structural_assertion(
    session: "DiagnosisSession", item: StructuralAssertion, *,
    access: "EvidenceAccess | None", delivered_evidence: Collection[str],
    visible_refs: Collection[str], devices: frozenset[str],
    permits: Callable[[ObservationRecord], bool], delegation_id: str,
    invocation: str, tool_call_id: str, item_index: int, material_cache: dict,
    advance_footprint: Callable[[tuple[ObservationRecord, ...]], InvestigationScope] | None = None,
    bind_visible_version: Callable[[str], str] | None = None,
    component: str | None = None,
    interface_owner: str | None = None,
) -> dict[str, JsonValue]:
    """Evaluate an independently typed item; only successful graph deltas reach CAS."""
    if session.store is None:
        raise ContractViolation("TOPOLOGY_STORE_UNAVAILABLE")
    session.require_current_model_context()
    original = session.network_context
    graph = original.model_copy(deep=True)
    before_case, before_scope, before_epochs = session.case, session.scope, session.epochs
    before_raw = session.allow_model_raw_output
    roots = {row.observation_id: row for row in session.committed_observations}
    active = {row.evidence_id: row for row in session.ledger.active_for_case(graph.case_id)}
    known = session.inventory.devices
    producer = TopologyProducer(
        actor=access.actor if access is not None else f"diagnosis.scoping:{delegation_id}",
        delegation_id=delegation_id, invocation=invocation, tool_call_id=tool_call_id, index=item_index,
    )

    def current(row: ObservationRecord | None) -> bool:
        return (
            row is not None and row.case_id == graph.case_id and row.status is ObservationStatus.SUCCEEDED
            and row.error_code is None and row.device.upper() in devices and permits(row)
            and (row.payload.get("config_epoch"), row.payload.get("state_epoch"))
            == (before_epochs.config_epoch, before_epochs.state_epoch)
            and bool(before_epochs.config_epoch and before_epochs.state_epoch)
        )

    subjects = locate_assertion_subjects(
        original, item, visible_refs=visible_refs, known=known, devices=devices,
        can_read=before_case.task.can_read, bind_visible_version=bind_visible_version,
        component=component, interface_owner=interface_owner,
    )
    if isinstance(subjects, dict):
        return subjects
    left, right, route_parts = subjects
    basis = assertion_basis(
        item.basis_refs, access=access, material_cache=material_cache, delivered_evidence=delivered_evidence,
        roots=roots, active=active, before_epochs=before_epochs, current=current,
    )
    if isinstance(basis, dict):
        return basis
    snapshots, windows = basis
    route_proofs: list[tuple[RouteObservation, str, tuple[str, ...]]] = []

    def route_support(route: RouteObservation, device: str) -> tuple[str, ...]:
        assert access is not None
        locators = access.scoping_route_support(tuple(windows), route, device, material_cache)
        route_proofs.append((route, device, locators))
        return locators

    receipt = stage_structural_assertion(
        original, graph, item, left=left, right=right, route_parts=route_parts,
        producer=producer, visible_refs=visible_refs, roots=roots, active=active,
        windows=windows, snapshots=snapshots, current=current,
        confirmed_receipt=access.confirmed_stdout_receipt if access is not None else None,
        route_support=route_support if access is not None else None,
    )
    if receipt["status"] not in ("PARTIAL", "NO_CHANGE", "COMMITTED"):
        return receipt

    def check(tx: "DomainTransaction") -> None:
        if (
            session.case != before_case or session.scope != before_scope or session.epochs != before_epochs
            or session.allow_model_raw_output != before_raw
        ):
            raise ContractViolation("STRUCTURAL_CONTEXT_CHANGED")
        if tx.get(graph.case_id) != before_case:
            raise ContractViolation("STRUCTURAL_CONTEXT_CHANGED")
        cited_evidence = {ref: active[ref] for ref in snapshots if ref in active}
        session.require_current_read_context(tx, tuple(cited_evidence))
        recheck_assertion_basis(
            tx, graph.case_id, access=access, material_cache=material_cache, snapshots=snapshots,
            windows=windows, roots=roots, cited_evidence=cited_evidence, current=current,
        )
        if access is not None and windows:
            for route, device, locations in route_proofs:
                if access.scoping_route_support(
                    tuple(windows), route, device, material_cache, recheck_only=True,
                ) != locations:
                    raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")

    if receipt["status"] != "COMMITTED":
        with session.store.transaction(write=False) as tx:
            check(tx)
        return receipt
    graph = type(graph).model_validate(graph.model_dump())
    scope = advance_footprint(tuple(
        roots[ref] for ref in sorted({root for ids in snapshots.values() for root in ids})
    )) if advance_footprint is not None else before_scope
    successor = before_case.advance(CaseStatus.RUNNING)

    def persist(tx: "DomainTransaction") -> None:
        check(tx)
        tx.replace(successor, before_case.revision)
        tx.replace_topology(original, graph)
        if scope != before_scope:
            tx.replace_scope(scope, before_scope.revision)

    session.trace.append("scoping_structural_assertion_committed", {
        "invocation": invocation, "tool_call_id": tool_call_id, "delegation_id": delegation_id,
        "index": item_index, "case_revision": successor.revision, "status": "COMMITTED",
        **({"component": component} if component is not None else {}),
        "topology_refs": receipt["changed_refs"], "changes": receipt["changes"],
        "assurance": receipt["assurance"],
    }, commit=persist)
    session.case, session.network_context, session.scope = successor, graph, scope
    return receipt


def commit_topology_removals(
    session: "DiagnosisSession", update: DirectedRemovals, *,
    access: "EvidenceAccess | None", delivered_evidence: Collection[str],
    visible_refs: Collection[str], devices: frozenset[str],
    permits: Callable[[ObservationRecord], bool], delegation_id: str,
    advance_footprint: Callable[[tuple[ObservationRecord, ...]], InvestigationScope] | None = None,
) -> tuple[dict[str, JsonValue], tuple[int, dict, dict] | None]:
    if session.store is None:
        raise ContractViolation("TOPOLOGY_STORE_UNAVAILABLE")
    original = session.network_context
    graph = original.model_copy(deep=True)
    observed = {row.observation_id: row for row in session.committed_observations}
    evidence = {row.evidence_id: row for row in session.ledger.active_for_case(graph.case_id)}
    topology_sources = access.topology_sources() if access is not None else None

    def current(row: ObservationRecord | None) -> bool:
        return (
            row is not None and row.case_id == graph.case_id
            and row.status is ObservationStatus.SUCCEEDED
            and permits(row) and row.device.upper() in devices
            and (row.payload.get("config_epoch"), row.payload.get("state_epoch"))
            == (session.epochs.config_epoch, session.epochs.state_epoch)
        )

    def resolve(refs: Collection[str], field: str) -> dict[str, tuple[str, ...]]:
        return removal_basis(
            refs, field, access=access, observed=observed, evidence=evidence, lookup=session.ledger.get,
            topology_sources=topology_sources, delivered_evidence=delivered_evidence,
            permits=permits, devices=devices, current=current,
        )

    receipt, removals, material_roots, graph_roots = stage_topology_removals(
        original, graph, update, visible_refs=visible_refs, devices=devices,
        known_devices=session.inventory.devices | session.case.task.denied_read_devices,
        evidence=evidence, observed=observed, resolve=resolve, topology_sources=topology_sources,
        stdout_coverage=access.stdout_coverage if access is not None else None,
    )
    if receipt["status"] == "NO_CHANGE":
        return receipt, None
    scope = session.scope
    if advance_footprint and receipt["topology_refs"]:
        scope = advance_footprint(tuple(observed[root] for root in sorted(graph_roots)))

    successor = session.case.advance(CaseStatus.RUNNING)

    def persist(tx: "DomainTransaction") -> None:
        session.require_current_read_context(tx, tuple(ref for ref in material_roots if ref in evidence))
        recheck_removal_basis(
            tx, graph.case_id, material_roots=material_roots, observed=observed,
            topology_sources=topology_sources,
        )
        tx.replace(successor, session.case.revision)
        tx.replace_topology(original, graph)
        if scope != session.scope:
            tx.replace_scope(scope, session.scope.revision)

    session.trace.append(
        "scoping_topology_committed", {
            **receipt, "delegation_id": delegation_id,
            "topology_nodes_added": sorted(graph.nodes.keys() - original.nodes.keys()),
            "topology_edges_added": sorted(graph.edges.keys() - original.edges.keys()),
            "topology_attributes_changed": graph.changed_attributes(original),
            "removals": removals,
        }, commit=persist,
    )
    session.case, session.network_context = successor, graph
    session.scope = scope
    sequence = len(session.trace.events)
    return receipt, (sequence, deepcopy(session.trace.events[-1]), deepcopy(receipt))


def committed_removal_feedback(
    results: tuple[dict, ...], *, commit: tuple[int, dict, dict] | None,
    session: "DiagnosisSession", access: "EvidenceAccess | None",
    permits: Callable[[ObservationRecord], bool], bind_sources: Callable,
) -> tuple[dict, Callable[[], None]] | None:
    """Project only the still-authorized amendment, never the removed object."""
    if commit is None:
        return None
    sequence, event, receipt = commit
    if not receipt["removed_refs"] or sum(result == receipt for result in results) != 1:
        return None
    material = frozenset(
        ref for row in event["payload"]["removals"] for ref in row["material_refs"]
    )
    store = session.store
    if store is None or access is None or not material:
        return None
    case_id = session.case.case_id
    authorize_sources = bind_sources(
        {"basis_refs": sorted(material)}, (), lambda *_: None,
    )

    def authorize(recipient=None) -> None:
        authorize_sources(recipient)
        with store.transaction(write=False) as tx:
            if tx.diagnosis_event(case_id, sequence) != event:
                raise PermissionDenied("SCOPING_REMOVAL_ACK_NOT_COMMITTED")
            require_removal_sources(
                tx, case_id, material=material, epochs=session.epochs, permits=permits, access=access,
            )

    try:
        authorize()
    except DomainError:
        return None
    return {"status": "COMMITTED", "removed_refs": list(receipt["removed_refs"])}, authorize
