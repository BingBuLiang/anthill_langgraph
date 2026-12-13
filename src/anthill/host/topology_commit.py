"""Commit graph changes under the exact model and read authority of the active role."""

from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from pydantic import JsonValue

from anthill.contracts.enums import CaseStatus, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RouteObservation, TopologyProducer
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.topology_update import StructuralAssertion
from anthill.evidence.topology_sources import assertion_basis, recheck_assertion_basis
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
