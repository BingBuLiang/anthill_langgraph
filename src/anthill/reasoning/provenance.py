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


def unverified_neutral(state, relations, *, proven=()):
    """Only a live, exact proof can discharge a neutral Evidence leaf."""
    pending = {edge.ref: edge.source.ref for edge in relations
               if edge.relation == "GROUNDS" and edge.source.ref.startswith("E")
               and edge.ref not in proven}
    if not pending:
        return ()
    # Reconstruct each direction's original dependency scope. Re-submitting the
    # same edge never extends its proof to later additions on the same version.
    prefix = {}
    for batch in state.relation_batches():
        roots = set()
        for edge in batch:
            key = edge.ref
            if key in state.retracted or key in prefix:
                continue
            prefix[key] = edge
            if edge.relation != "GROUNDS" and edge.source.ref.startswith("claim:"):
                target = state.claims.get(edge.target.ref) or state.hypothesis(edge.target.ref)
                if target.version == edge.target.version:
                    roots.add(edge.source)
        for root in roots:
            basis = _walk(root, prefix.values(), state.claims)
            if all(state.claims[p.ref].version == p.version for p in basis.claims):
                for row in basis.relations:
                    pending.pop(row.ref, None)
        if not pending:
            break
    return tuple(dict.fromkeys(pending.values()))


def check_directions(state, commit, fields, validate, structure_version, require):
    """Check the bound delta before publishing any Claim or relation."""
    existing = {edge.ref for edge in state.relations}
    directions = [edge for edge in commit.relations
                  if edge.relation != "GROUNDS" and edge.ref not in existing]
    if not directions:
        return
    relations = (*state.active_relations, *(e for e in commit.relations if e.ref not in existing))
    claims = {**state.claims, **{c.ref: c for c in commit.claims}}
    dependencies, direct = {}, {}
    for edge in directions:
        field = fields[edge]
        if edge.source.ref.startswith("E"):
            direct.setdefault(edge.source.ref, field)
            continue
        basis = _walk(edge.source, relations, claims)
        _check_versions(basis, claims, structure_version, field, edge.source.ref)
        for pin in basis.evidence:
            validate(pin.ref, field)
        for row in basis.relations:
            dependencies.setdefault(row, field)
    needed = set(unverified_neutral(state, dependencies))
    for row, field in dependencies.items():
        if row.source.ref in needed:
            direct.setdefault(row.source.ref, field)
    if direct:
        require(direct)


def active_refutations(state, target, material):
    """Retain current objections unless their sole historical grounding was withdrawn."""
    for edge in state.active_relations:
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
