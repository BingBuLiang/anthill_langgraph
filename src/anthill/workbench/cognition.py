"""Project the current reasoning graph under the existing Workbench display constraints."""

from __future__ import annotations

from collections.abc import Collection

from anthill.contracts.cognition import BoundRef, ClaimEvaluation, Relation
from anthill.contracts.errors import DomainError
from anthill.reasoning.cognition import (
    DIRECTIONAL, HypothesisReport, Material, current_basis, grounded_claims, valid_relations,
)
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.topology.versions import topology_ref


def _project_relations(relations: tuple[Relation, ...]) -> tuple[Relation, ...]:
    recent = sorted(reversed(range(len(relations))),
                    key=lambda index: relations[index].relation != "REFUTES")[:48]
    return tuple(relations[index] for index in sorted(recent))


def _with_evaluation_grounds(
    relations: tuple[Relation, ...], evaluations: Collection[ClaimEvaluation],
) -> tuple[Relation, ...]:
    """Show one neutral edge per source and subject, retaining evaluation provenance."""
    grounds = {}
    for evaluation in evaluations:
        for source in evaluation.basis:
            if source.ref.startswith(("ev:", "span:", "receipt:")):
                grounds.setdefault((source, evaluation.subject), []).append(evaluation)
    result = []
    for relation in relations:
        matches = grounds.pop((relation.source, relation.target), ()) if relation.relation == "GROUNDS" else ()
        result.append(relation.model_copy(update={
            "evaluation_producers": tuple(dict.fromkeys(row.producer for row in matches)),
        }) if matches else relation)
    for (source, target), matches in grounds.items():
        producers = tuple(dict.fromkeys(row.producer for row in matches))
        result.append(Relation(
            source=source, target=target, relation="GROUNDS", producer=producers[0],
            evaluation_producers=producers,
        ))
    return tuple(result)


def cognition_view(
    state: EpistemicState,
    material: Material,
    *,
    hypothesis_refs: Collection[str] | None = None,
    focus_refs: Collection[str] = (),
    assignment_ref: str | None = None,
    bounded: bool = True,
    resolve_report: HypothesisReport | None = None,
    page_focus: bool = False,
    recall_index: bool = False,
) -> dict:
    hypotheses = tuple(
        ref for ref in state.hypothesis_refs if hypothesis_refs is None or ref in hypothesis_refs
    )
    relations = valid_relations(state, material)
    grounded = grounded_claims(state, relations, material)
    claims = set(state.claims)
    if assignment_ref:
        selected = {
            ref
            for ref, claim in state.claims.items()
            if claim.producer.assignment_ref == assignment_ref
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
        # Keep authoritative counterevidence and divergent current evaluations ahead
        # of recent, unrelated claims when the existing projection fills up.
        assessed: dict[str, set[str]] = {}
        for row in state.claim_evaluations.values():
            if (
                row.subject.ref in claims and row.status is not None
                and current_basis(state, row.subject, material)
                and all(current_basis(state, pin, material) for pin in row.basis)
            ):
                assessed.setdefault(row.subject.ref, set()).add(row.status)
        disagreements = {ref for ref, statuses in assessed.items() if len(statuses) > 1}
        counter = tuple(row for row in relations if row.relation == "REFUTES")
        connected = {pin.ref for row in counter for pin in (row.source, row.target)}
        important = disagreements | connected
        recent_claims = [ref for ref in reversed(state.claims) if ref in claims]
        selected_claims = sorted(recent_claims, key=lambda ref: ref not in important)[:24]
        claims = set(selected_claims)
        recent_hypotheses = tuple(reversed(hypotheses))
        selected_hypotheses = set(sorted(recent_hypotheses, key=lambda ref: ref not in connected)[:24])
        hypotheses = tuple(ref for ref in hypotheses if ref in selected_hypotheses)
    visible = claims | set(hypotheses)
    recall_targets = sorted({
        row.target.ref for row in relations
        if row.target.ref not in visible or row.source.ref in allowed_claims - claims
    }) if recall_index else []
    evaluations = [
        row
        for row in state.claim_evaluations.values()
        if row.subject.ref in claims
        and row.status is not None
        and current_basis(state, row.subject, material)
        and all(
            current_basis(state, basis, material)
            and (basis.ref not in state.claims or basis.ref in allowed_claims)
            for basis in row.basis
        )
        and (
            row.status not in DIRECTIONAL
            or any(
                basis.ref in grounded
                or (basis.ref not in state.claims and not topology_ref(basis.ref))
                for basis in row.basis
            )
        )
    ]
    relations = tuple(
        row
        for row in relations
        if row.target.ref in visible
        and (row.source.ref not in state.claims or row.source.ref in claims)
    )
    relations = _with_evaluation_grounds(relations, evaluations)
    if bounded:
        selected = _project_relations(relations)
        if recall_index:
            recall_targets = sorted({
                *recall_targets, *(row.target.ref for row in relations if row not in selected),
            })
        relations = selected
    by_claim = {}
    for row in evaluations:
        by_claim.setdefault(row.subject.ref, []).append(
            row.model_dump(mode="json", exclude={"basis_receipts"} if bounded or page_focus else None)
        )
    evidence = {
        pin.ref
        for pin in (
            *(row.source for row in relations),
            *(basis for row in evaluations for basis in row.basis),
        )
        if pin.ref not in state.claims and not topology_ref(pin.ref)
    }
    nodes = [{"kind": "evidence", "ref": ref} for ref in sorted(evidence)]
    for ref in sorted(claims):
        claim = state.claims[ref]
        current = by_claim.get(ref, [])
        nodes.append(
            {
                "kind": "claim",
                **claim.model_dump(mode="json"),
                "version_ref": f"{ref}@{claim.version}",
                "evaluations": current,
                **({"status": "UNASSESSED"} if not current else {}),
            }
        )
    for ref in hypotheses:
        hyp = state.hypothesis(ref)
        assert hyp is not None
        evaluation = hyp.evidence_assessment
        binding = state.hypothesis_evaluation_basis.get(ref)
        if binding and binding[0] == hyp.mechanism_version:
            directional = evaluation in DIRECTIONAL
            subject = BoundRef(ref=ref, version=hyp.mechanism_version)

            for basis in binding[1]:
                if basis.ref.startswith("REPORT:"):
                    try:
                        report_version = resolve_report(basis.ref, subject, directional) if resolve_report else None
                    except DomainError:
                        report_version = None
                    if report_version != basis.version:
                        evaluation = None
                        break
                elif not current_basis(state, basis, material):
                    evaluation = None
                    break
            if directional and not any(
                basis.ref in grounded
                or (basis.ref not in state.claims and not topology_ref(basis.ref))
                for basis in binding[1]
            ):
                evaluation = None
        nodes.append(
            {
                "kind": "hypothesis",
                "ref": ref,
                "mechanism": hyp.mechanism,
                "rationale": hyp.rationale,
                "fault_targets": list(hyp.fault_targets),
                "version": hyp.mechanism_version,
                "snapshot_version": hyp.snapshot_version,
                "version_ref": f"{ref}@{hyp.snapshot_version}",
                "status": evaluation or "UNASSESSED",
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
            row.model_dump(mode="json", exclude={"citation_receipt_ids"} if (bounded or page_focus) else None)
            for row in relations
        ],
        **({"recall_targets": recall_targets} if recall_targets else {}),
    }
