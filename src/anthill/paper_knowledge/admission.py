"""Source-reviewed method registry and conservative binding against observed state."""

from collections.abc import Callable
from dataclasses import dataclass

from .models import Advice, Check, Gap, Outcome, Role, Snapshot, Source


@dataclass(frozen=True)
class ReviewedMethod:
    method_id: str
    source: Source
    roles: frozenset[Role]
    required_observables: frozenset[str]
    capability: str
    mechanism: str
    # Explicitly reviewed possible observable outcomes by mutually compatible
    # state; keys match trusted hypothesis mechanism tags or HVA subject refs.
    outcomes: tuple[tuple[str, frozenset[Outcome]], ...]
    support: str
    refute: str
    stop: str
    binder: Callable[[Snapshot], Check | None]
    cost: int = 1
    exploration_only: bool = False
    supportive_only: bool = False


def admit(
    method: ReviewedMethod, state: Snapshot, gaps: tuple[Gap, ...], sources: frozenset[Source]
) -> tuple[int, Advice] | None:
    if (
        not state.valid()
        or state.closing
        or not state.validation_pending
        or method.source not in sources
        or state.role not in method.roles
        or not state.object_id
        or not method.required_observables
        or method.cost <= 0
        or not all((method.method_id, method.mechanism, method.support, method.refute, method.stop))
    ):
        return None
    # Applicability requires trusted, object-linked observations; obtainable
    # additional measurements are proved by the exact authorized Check.
    observed = {
        o.observable for o in state.observations if o.object_id == state.object_id and o.fingerprint
    }
    if not method.required_observables <= observed:
        return None
    check = method.binder(state)
    if (
        check is None
        or check.object_id != state.object_id
        or check.capability != method.capability
        or check not in state.authorized_checks
        or check in state.completed_checks
    ):
        return None
    predictions = dict(method.outcomes)
    if not predictions or any(not v for v in predictions.values()):
        return None

    # UNKNOWN and BOTH do not create a discrimination claim.
    def separates(a, b):
        return bool(a and b and not a & b and not (a | b) & {Outcome.UNKNOWN, Outcome.BOTH})

    live = {h.mechanism for h in state.live if h.mechanism}
    score = 0
    gap = None
    one_sided = False
    if state.role == Role.HVA and method.supportive_only:
        assigned = next((h.mechanism for h in state.live if h.ref == state.subject), "")
        possible = predictions.get(method.mechanism, frozenset())
        contrary = predictions.get("not:" + method.mechanism, frozenset())
        if (
            Gap.VALIDATION in gaps
            and assigned == method.mechanism
            and Outcome.SUPPORT in possible
            and possible <= {Outcome.SUPPORT, Outcome.UNKNOWN}
            and contrary == frozenset({Outcome.UNKNOWN})
        ):
            score, gap = 0, Gap.VALIDATION
            one_sided = True
    elif method.exploration_only or method.supportive_only:
        # A one-sided method cannot silently fall back into full discrimination.
        pass
    elif state.role == Role.HVA:
        if Gap.VALIDATION in gaps and separates(
            predictions.get(state.subject), predictions.get("not:" + state.subject)
        ):
            score, gap = 1, Gap.VALIDATION
        else:
            # A binder may use the known mechanism of this specific assigned hypothesis.
            assigned = next((h.mechanism for h in state.live if h.ref == state.subject), "")
            if (
                assigned
                and Gap.VALIDATION in gaps
                and separates(predictions.get(assigned), predictions.get("not:" + assigned))
            ):
                score, gap = 1, Gap.VALIDATION
    else:
        if Gap.DISCRIMINATION in gaps:
            keys = sorted(live)
            score = sum(
                separates(predictions.get(a), predictions.get(b))
                for j, a in enumerate(keys)
                for b in keys[j + 1 :]
            )
            if score:
                gap = Gap.DISCRIMINATION
        if (
            gap is None
            and method.mechanism not in live
            and (Gap.COVERAGE in gaps or Gap.CHALLENGE in gaps)
        ):
            if separates(
                predictions.get(method.mechanism), predictions.get("not:" + method.mechanism)
            ):
                score, gap = 1, Gap.COVERAGE if Gap.COVERAGE in gaps else Gap.CHALLENGE
    if (
        gap is None
        and state.role == Role.GDA
        and method.exploration_only
        and method.mechanism not in live
        and (Gap.COVERAGE in gaps or Gap.CHALLENGE in gaps)
        and Outcome.SUPPORT in predictions.get(method.mechanism, ())
    ):
        # One-sided, source-reviewed exploration can reveal a new fact but
        # is never credited as a discriminating check or a refutation.
        score, gap = 0, Gap.EXPLORATION
        one_sided = True
    if gap is None:
        return None
    text = (
        f"Optional paper-method check: {check.capability} on {check.object_id}; "
        f"argument: {check.argument}. Candidate mechanism: {method.mechanism}. "
        f"Support condition: {method.support}. "
        f"Refute condition: {method.refute if not one_sided else 'unknown-only'}. "
        f"Stop/unknown: {method.stop}. Not device evidence; do not infer a verdict from advice."
    )
    if gap == Gap.EXPLORATION:
        text += " Exploration only; absence or a failed check remains UNKNOWN."
    if one_sided and gap == Gap.VALIDATION:
        text += " Supportive-only verification; absence or a failed check remains UNKNOWN."
    evidence_key = (
        frozenset(
            (o.observable, o.fingerprint)
            for o in state.observations
            if o.object_id == check.object_id
        ),
        frozenset(c for c in state.authorized_checks if c.object_id == check.object_id),
    )
    return score, Advice(
        state.scope,
        state.revision,
        method.method_id,
        method.source,
        check,
        gap,
        text,
        evidence_key=evidence_key,
    )
