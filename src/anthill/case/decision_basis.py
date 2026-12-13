"""Resolve the claim graph and index the actual sources of a diagnosis."""

from collections.abc import Callable

from anthill.case.result_contract import (
    DiagnosisBasisBinding,
    FaultAnchorBinding,
)
from anthill.evidence.references import ReferenceIssue
from anthill.reasoning.provenance import trace
from anthill.evidence.references import canonical_ref
from anthill.reasoning.records import BoundRef


def bind_decision_basis(
    reference: str,
    field: str,
    *,
    state,
    bind_version: Callable,
    bind_source: Callable,
    topology_version: Callable = lambda ref: None,
) -> DiagnosisBasisBinding:
    """Resolve current exact Claim and Evidence citations."""
    claims = ()
    pending = [(reference, None, (), (), None)]
    sources: dict[str, FaultAnchorBinding] = {}
    if claim := state.claims.get(canonical_ref(reference)):
        bind_version(reference, field, claim.version, "CLAIM")
        ancestry = trace(
            state,
            BoundRef(ref=claim.ref, version=claim.version),
            historical=True,
            include_refutations=False,
        )
        from anthill.topology.versions import topology_ref

        if any(topology_ref(r.source.ref) and topology_version(r.source.ref) != r.source.version
               for r in ancestry.relations):
            raise ReferenceIssue("CLAIM", "STALE", field, reference)
        claims = ancestry.claims
        if any(state.claims[pin.ref].version != pin.version for pin in claims):
            raise ReferenceIssue("CLAIM", "STALE", field, reference)
        pending = [
            (r.source.ref, r.source.version, (r.target,), r.citation_receipt_ids, r.producer)
            for r in ancestry.relations
            if r.source in ancestry.evidence
        ]
    for ref, version, source_claims, cited_receipts, producer in pending:
        source_key, binding, cited_receipts = bind_source(
            ref, version, cited_receipts, field, producer=producer
        )
        previous = sources.get(source_key)
        sources[source_key] = binding.model_copy(
            update={
                "citation_receipt_ids": tuple(
                    dict.fromkeys(
                        (*(previous.citation_receipt_ids if previous else ()), *cited_receipts)
                    )
                ),
                "claims": tuple(
                    dict.fromkeys((*(previous.claims if previous else ()), *source_claims))
                ),
            }
        )
    if not sources:
        raise ReferenceIssue(
            "CLAIM",
            "NO_EVIDENCE_BASIS",
            field,
            reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return DiagnosisBasisBinding(
        reference=reference,
        claims=claims,
        sources=tuple(sources.values()),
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
            claims = tuple(
                dict.fromkeys(
                    pin
                    for source in binding.sources
                    for pin in by_source[source.span.span_id if source.span else source.evidence_id]
                )
            )
            if claims:
                binding = binding.model_copy(update={"claims": claims})
        indexed.setdefault(binding.reference, binding)
    return tuple(indexed.values())
