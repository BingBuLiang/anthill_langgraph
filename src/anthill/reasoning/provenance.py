"""Structural ancestry only. Edge direction and meaning are preserved."""

from collections import defaultdict
from dataclasses import dataclass

from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.records import BoundRef, Relation
from anthill.topology.versions import topology_ref


@dataclass(frozen=True)
class Trace:
    claims: tuple[BoundRef, ...]
    evidence: tuple[BoundRef, ...]
    relations: tuple[Relation, ...]


def structural_dependencies(state, target):
    """Exact neutral sources of this proposition and its cited Claims, excluding rebuttals."""
    ancestry = trace(state, target, historical=True, include_refutations=False)
    return {edge.source for edge in ancestry.relations if topology_ref(edge.source.ref)}


def trace(state, root: BoundRef, *, material=None, historical=False, include_refutations=True):
    """Follow exact incoming edges. Current queries require a live material resolver."""
    current = state.claims.get(root.ref) or state.hypothesis(root.ref)
    if not current or (
        historical
        and not (
            state.claim_at(root.ref, root.version) or state.hypothesis_at(root.ref, root.version)
        )
    ):
        raise ContractViolation("UNKNOWN_PROPOSITION")
    if not historical and (material is None or root.version != current.version):
        raise ContractViolation("CURRENT_PROPOSITION_AND_MATERIAL_REQUIRED")
    incoming = defaultdict(list)
    for row in state.relations if historical else state.current_relations(material):
        if include_refutations or row.relation != "REFUTES":
            incoming[row.target].append(row)
    pending = [root]
    visited = set()
    claims, evidence, edges = [], {}, []
    while pending:
        pin = pending.pop()
        if pin in visited:
            continue
        visited.add(pin)
        if pin.ref in state.claims:
            claims.append(pin)
        for row in incoming[pin]:
            edges.append(row)
            if row.source.ref in state.claims:
                pending.append(row.source)
            elif not topology_ref(row.source.ref):
                evidence[row.source] = None
    return Trace(tuple(claims), tuple(evidence), tuple(edges))


def contested(state, target, material):
    """Retain current objections unless their sole historical grounding was withdrawn."""
    for edge in state.relations:
        if edge.relation != "REFUTES" or f"{edge.target.ref}@{edge.target.version}" != target:
            continue
        source = state.claims.get(edge.source.ref)
        if (source.version if source else material(edge.source.ref)) != edge.source.version:
            continue
        if source:
            historical = trace(state, edge.source, historical=True, include_refutations=False)
            live = trace(state, edge.source, material=material, include_refutations=False)
            # A withdrawn sole basis no longer contests. Preserve independent live
            # objections, including ungrounded objections and hidden REPORTs.
            if historical.evidence and not live.evidence:
                continue
        return True

    return False


def claim_ancestry(state, root, topology_version, field, reference):
    """A revised ancestor or a changed topology pin invalidates this citation."""
    ancestry = trace(state, root, historical=True, include_refutations=False)
    if any(state.claims[pin.ref].version != pin.version for pin in ancestry.claims) or any(
        topology_ref(edge.source.ref) and topology_version(edge.source.ref) != edge.source.version
        for edge in ancestry.relations
    ):
        raise ReferenceIssue("CLAIM", "STALE", field, reference)
    return ancestry
