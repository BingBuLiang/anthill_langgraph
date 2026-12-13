"""Resolve the claim graph and index the actual sources of a diagnosis."""

from collections.abc import Callable

from anthill.communication.messages import VerificationReport
from anthill.contracts.cognition import BoundRef
from anthill.contracts.diagnosis import (
    DiagnosisBasisBinding,
    FaultAnchorBinding,
)
from anthill.evidence.references import ReferenceIssue
from anthill.reasoning.versions import canonical_ref
from anthill.topology.versions import topology_ref


def bind_decision_basis(
    reference: str, field: str, *, state, bind_version: Callable, material: Callable,
    bind_source: Callable, allow_claim: bool = True, report: VerificationReport | None = None,
) -> DiagnosisBasisBinding:
    """Bind direct citations or the frozen material of an already admitted REPORT."""
    claims = {pin.ref: pin for pin in report.claims} if report else {}
    report_sources = {}
    if report:
        for claim, refs in report.claim_sources.items():
            for ref in refs:
                report_sources.setdefault(ref, []).append(claims[claim])
        pending = [
            (pin.ref, pin.version, tuple(report_sources.get(pin.ref, ())), report.material_receipts.get(pin.ref, ()))
            for pin in report.material
        ]
    else:
        pending = [(reference, None, (), ())]
    sources: dict[str, FaultAnchorBinding] = {}
    while pending:
        ref, version, source_claims, cited_receipts = pending.pop()
        direct = version is None
        key = canonical_ref(ref)
        if report is None and allow_claim and (claim := state.claims.get(key)) is not None:
            if direct:
                bind_version(ref, field, claim.version, "CLAIM")
            elif version != claim.version:
                raise ReferenceIssue("CLAIM", "STALE", field, reference)
            if key in claims:
                continue
            pin = claims[key] = BoundRef(ref=key, version=claim.version)
            pending.extend((row.source.ref, row.source.version, (pin,), row.citation_receipt_ids)
                           for row in state.relations.values() if row.target == pin)
            pending.extend((source.ref, source.version, (pin,), row.basis_receipts.get(source.ref, ()))
                           for row in state.claim_evaluations.values() if row.subject == pin
                           for source in row.basis)
            continue
        if not direct and topology_ref(ref):
            if report is not None:
                continue
            if material(ref, field) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, reference)
            continue
        source_key, binding, cited_receipts = bind_source(ref, version, cited_receipts, field)
        previous = sources.get(source_key)
        sources[source_key] = binding.model_copy(update={
            "citation_receipt_ids": tuple(dict.fromkeys(
                (*(previous.citation_receipt_ids if previous else ()), *cited_receipts)
            )),
            "claims": tuple(dict.fromkeys((*(previous.claims if previous else ()), *source_claims))),
        })
    if not sources:
        raise ReferenceIssue(
            "CLAIM", "NO_EVIDENCE_BASIS", field, reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return DiagnosisBasisBinding(
        reference=reference, claims=tuple(claims.values()), sources=tuple(sources.values()),
    )


def index_cited_claims(bindings: list[DiagnosisBasisBinding]) -> tuple[DiagnosisBasisBinding, ...]:
    """Index the Claims actually adopted in this decision by exact source identity."""
    by_source = {}
    for binding in bindings:
        for source in binding.sources:
            key = source.span.span_id if source.span else source.evidence_id
            by_source.setdefault(key, {}).update(dict.fromkeys(source.claims))
    indexed = {}
    for binding in bindings:
        if binding.reference.startswith(("span:", "receipt:", "ev:")):
            claims = tuple(dict.fromkeys(
                pin for source in binding.sources
                for pin in by_source[source.span.span_id if source.span else source.evidence_id]
            ))
            if claims:
                binding = binding.model_copy(update={"claims": claims})
        indexed.setdefault(binding.reference, binding)
    return tuple(indexed.values())
