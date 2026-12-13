"""Structural ancestry only. Edge direction and meaning are preserved."""

from collections import defaultdict
from dataclasses import dataclass

from anthill.contracts.errors import ContractViolation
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
