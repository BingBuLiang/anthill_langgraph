"""Serialize the recorded E–C–H graph with its original relations and receipts."""

from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_ref


def cognition_view(state: EpistemicState, material) -> dict:
    """Serialize the complete terminal graph, including original citation receipt IDs."""
    hypotheses = state.hypothesis_refs
    claims = state.claims
    relations = state.current_relations(lambda ref: material(ref, "source_ref"))
    evidence = {
        r.source.ref
        for r in relations
        if r.source.ref not in state.claims and not topology_ref(r.source.ref)
    }
    nodes = [{"kind": "evidence", "ref": ref} for ref in sorted(evidence)]
    for ref in (*sorted(claims), *hypotheses):
        row = state.claims.get(ref) or state.hypothesis(ref)
        assert row is not None
        explanation = state.explanation(ref, row.version) if ref in hypotheses else None
        nodes.append(
            {
                **({"rationale": explanation} if explanation else {}),
                "kind": "claim" if ref in state.claims else "hypothesis",
                **row.model_dump(mode="json"),
                "version_ref": f"{ref}@{row.version}",
            }
        )
    return {
        "nodes": nodes,
        "relations": [dict(ref=row.ref, **row.model_dump(mode="json")) for row in relations],
    }
