"""Resolve the claim graph and index the actual sources of a diagnosis."""

from collections.abc import Callable

from anthill.case.result_contract import (
    DiagnosisBasisBinding,
    ResultBasisBinding,
    SourceBinding,
)
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.reasoning.provenance import trace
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
    sources: dict[str, SourceBinding] = {}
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
                "citation_actors": tuple(dict.fromkeys(
                    (*(previous.citation_actors if previous else ()), *binding.citation_actors)
                )),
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


def freeze_result_sources(bindings: list[DiagnosisBasisBinding]):
    """Freeze each exact source once and index Claim/basis citations into it."""
    sources: dict[str, SourceBinding] = {}
    indexes: dict[str, ResultBasisBinding] = {}
    for binding in bindings:
        keys = []
        for source in binding.sources:
            key = source.span.span_id
            keys.append(key)
            if previous := sources.get(key):
                source = source.model_copy(update={
                    field: tuple(dict.fromkeys((*getattr(previous, field), *getattr(source, field))))
                    for field in ("citation_receipt_ids", "citation_actors", "claims")
                })
            sources[key] = source
        prior = indexes.get(binding.reference)
        indexes[binding.reference] = ResultBasisBinding(
            reference=binding.reference,
            claims=tuple(dict.fromkeys((*(prior.claims if prior else ()), *binding.claims))),
            source_refs=tuple(dict.fromkeys((*(prior.source_refs if prior else ()), *keys))),
        )
    for reference, index in indexes.items():
        if reference.startswith("E"):
            claims = tuple(dict.fromkeys(
                pin for key in index.source_refs for pin in sources[key].claims
            ))
            if claims:
                indexes[reference] = index.model_copy(update={"claims": claims})
    return sources, tuple(indexes.values())


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        evidence_id=span.span_id, observation_id=source.observation_id,
        operation=source.operation, version=source.version, span=span,
    )
