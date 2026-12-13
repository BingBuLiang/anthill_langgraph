"""Project the current reasoning graph under the existing Workbench display constraints."""

from __future__ import annotations

from collections.abc import Callable, Collection

from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import Relation
from anthill.topology.versions import topology_ref


def _project_relations(relations: tuple[Relation, ...]) -> tuple[Relation, ...]:
    recent = sorted(
        reversed(range(len(relations))), key=lambda index: relations[index].relation != "REFUTES"
    )[:48]
    return tuple(relations[index] for index in sorted(recent))


def cognition_view(
    state: EpistemicState,
    material: Callable,
    *,
    hypothesis_refs: Collection[str] | None = None,
    focus_refs: Collection[str] = (),
    instance_handle: str | None = None,
    bounded: bool = True,
    page_focus: bool = False,
    recall_index: bool = False,
) -> dict:
    hypotheses = tuple(
        ref for ref in state.hypothesis_refs if hypothesis_refs is None or ref in hypothesis_refs
    )
    relations = state.current_relations(lambda ref: material(ref, "source_ref"))
    claims = set(state.claims)
    if instance_handle:
        selected = {
            ref
            for ref, claim in state.claims.items()
            if claim.producer.instance_handle == instance_handle
        } | set(hypotheses)
        while (
            upstream := {
                row.source.ref
                for row in relations
                if row.target.ref in selected and row.source.ref in claims
            }
            - selected
        ):
            selected.update(upstream)
        claims.intersection_update(selected)
    allowed_claims = frozenset(claims)
    if bounded:
        counter = tuple(row for row in relations if row.relation == "REFUTES")
        connected = {pin.ref for row in counter for pin in (row.source, row.target)}
        important = connected
        recent_claims = [ref for ref in reversed(state.claims) if ref in claims]
        selected_claims = sorted(recent_claims, key=lambda ref: ref not in important)[:24]
        claims = set(selected_claims)
        recent_hypotheses = tuple(reversed(hypotheses))
        selected_hypotheses = set(
            sorted(recent_hypotheses, key=lambda ref: ref not in connected)[:24]
        )
        hypotheses = tuple(ref for ref in hypotheses if ref in selected_hypotheses)
    visible = claims | set(hypotheses)
    recall_targets = (
        sorted(
            {
                row.target.ref
                for row in relations
                if row.target.ref not in visible or row.source.ref in allowed_claims - claims
            }
        )
        if recall_index
        else []
    )
    relations = tuple(
        row
        for row in relations
        if row.target.ref in visible
        and (row.source.ref not in state.claims or row.source.ref in claims)
    )
    if bounded:
        selected = _project_relations(relations)
        if recall_index:
            recall_targets = sorted(
                {
                    *recall_targets,
                    *(row.target.ref for row in relations if row not in selected),
                }
            )
        relations = selected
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
    if focus_refs:
        known = {node["ref"] for node in nodes}
        focus = set(focus_refs) & known
        if not focus:
            return {"nodes": [], "relations": []}
        focused = tuple(
            row for row in relations if row.source.ref in focus or row.target.ref in focus
        )
        if not page_focus:
            focused = _project_relations(focused)
        neighbors = focus | {pin.ref for row in focused for pin in (row.source, row.target)}
        nodes = [node for node in nodes if node["ref"] in neighbors]
        relations = focused
    return {
        "nodes": nodes,
        "relations": [
            dict(
                ref=row.ref,
                **row.model_dump(
                    mode="json",
                    exclude={"citation_receipt_ids"} if (bounded or page_focus) else None,
                ),
            )
            for row in relations
        ],
        **({"recall_targets": recall_targets} if recall_targets else {}),
    }
