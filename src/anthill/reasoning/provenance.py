"""Structural ancestry and exact citation binding. Edge direction and meaning are preserved."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, canonical_ref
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
    relations = state.active_relations if historical else state.current_relations(material)
    return _walk(root, relations, state.claims, include_refutations=include_refutations)


def _walk(root, relations, known_claims, *, include_refutations=False):
    incoming = defaultdict(list)
    for row in relations:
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
        if pin.ref in known_claims:
            claims.append(pin)
        for row in incoming[pin]:
            edges.append(row)
            if row.source.ref in known_claims:
                pending.append(row.source)
            elif not topology_ref(row.source.ref):
                evidence[row.source] = None
    return Trace(tuple(claims), tuple(evidence), tuple(edges))


def check_directions(state, commit, fields, validate, structure_version, require):
    """Check the bound delta before publishing any Claim or relation."""
    existing = {edge.ref for edge in state.relations}
    added = [edge for edge in commit.relations if edge.ref not in existing]
    if not added:
        return
    relations = (*state.active_relations, *added)
    claims = {**state.claims, **{c.ref: c for c in commit.claims}}
    direct = {}
    for edge in added:
        field = fields[edge]
        if edge.source.ref in claims:
            if edge.relation != "GROUNDS":
                basis = _walk(edge.source, relations, claims)
                _check_versions(basis, claims, structure_version, field, edge.source.ref)
                for pin in basis.evidence:
                    validate(pin, field)
        elif not topology_ref(edge.source.ref):
            validate(edge.source, field)
            if edge.target.ref in claims or edge.relation != "GROUNDS":
                direct.setdefault(edge.source.ref, field)
    if direct:
        require(direct)


def _relation_order(state, events):
    """First insertion and withdrawal positions in this task's ordered journal."""
    added, withdrawn = {}, {}
    for index, event in enumerate(events):
        if event["kind"] == "relation_retracted":
            withdrawn[event["relation_ref"]] = index
        elif event["kind"] == "cognition_committed" and event["payload"].get("relations"):
            payload = event["payload"]
            commit = state.committed((payload["invocation"], payload["tool_call_id"]))
            for edge in commit.relations:
                added.setdefault(edge.ref, index)
    return added, withdrawn


def active_refutations(state, target, material, events):
    """An originally grounded objection needs a surviving path from its first batch."""
    order = None
    current = set()
    for edge in state.active_relations:
        if edge.relation != "REFUTES" or f"{edge.target.ref}@{edge.target.version}" != target:
            continue
        source = state.claims.get(edge.source.ref)
        if (source.version if source else material(edge.source.ref)) != edge.source.version:
            continue
        if source:
            if order is None:
                order = _relation_order(state, events)
                current.update(r.ref for r in state.current_relations(material))
            added, withdrawn = order
            cutoff = added[edge.ref]
            original = (r for r in state.relations
                        if added[r.ref] <= cutoff < withdrawn.get(r.ref, len(events)))
            basis = _walk(edge.source, original, state.claims)
            surviving = (r for r in basis.relations if r.ref in current)
            if basis.evidence and not _walk(edge.source, surviving, state.claims).evidence:
                continue
        yield edge


def claim_ancestry(state, root, topology_version, field, reference):
    """A revised ancestor or a changed topology pin invalidates this citation."""
    ancestry = trace(state, root, historical=True, include_refutations=False)
    _check_versions(ancestry, state.claims, topology_version, field, reference)
    return ancestry


def _check_versions(ancestry, claims, topology_version, field, reference):
    if any(claims[pin.ref].version != pin.version for pin in ancestry.claims) or any(
        topology_ref(edge.source.ref) and topology_version(edge.source.ref) != edge.source.version
        for edge in ancestry.relations
    ):
        raise ReferenceIssue("CLAIM", "STALE", field, reference)


def bind_decision_basis(
    reference: str,
    field: str,
    *,
    state,
    bind_version: Callable,
    topology_version: Callable = lambda ref: None,
):
    """Resolve current exact Claim and Evidence citations."""
    claims = ()
    pending = [(reference, None, (), (), None)]
    if claim := state.claims.get(canonical_ref(reference)):
        bind_version(reference, field, claim.version, "CLAIM")
        ancestry = claim_ancestry(state, BoundRef(ref=claim.ref, version=claim.version),
                                  topology_version, field, reference)
        claims = ancestry.claims
        pending = [
            (r.source.ref, r.source.version, (r.target,), r.citation_receipt_ids, r.producer)
            for r in ancestry.relations
            if r.source in ancestry.evidence
        ]
    if not pending:
        raise ReferenceIssue(
            "CLAIM", "NO_EVIDENCE_BASIS", field, reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return claims, pending


def result_hypothesis(
    ref, path, *, state, visible, bind_version, require_fault_targets,
    structure_version, structures,
):
    if not ref.startswith("hyp:"):
        raise ReferenceIssue("HYPOTHESIS", "WRONG_TYPE", path, ref)
    row = state.hypothesis(canonical_ref(ref))
    if row is None or row.ref not in visible:
        raise ReferenceIssue("HYPOTHESIS", "NOT_FOUND", path, ref)
    bind_version(ref, path, row.version, "HYPOTHESIS")
    require_fault_targets(row.fault_targets)
    for dependency in structural_dependencies(state, BoundRef(ref=row.ref, version=row.version)):
        structures.add(dependency)
        if structure_version(dependency.ref) != dependency.version:
            raise ContractViolation("RCA_STRUCTURE_STALE")
    return row
