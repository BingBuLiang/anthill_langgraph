"""Host-state-driven trigger policy; does not ask the model whether to search."""

from dataclasses import dataclass, field

from .models import Gap, Role, Snapshot


@dataclass
class Trigger:
    threshold: int = 2
    _previous: dict[tuple, tuple] = field(default_factory=dict)
    _ages: dict[tuple, tuple[frozenset[str], int, str]] = field(default_factory=dict)

    def evaluate(self, state: Snapshot) -> tuple[Gap, ...]:
        if state.closing or not state.valid() or not state.validation_pending:
            return ()
        # Fingerprints are Host-confirmed observations, not receipt IDs.
        material = (
            state.object_id,
            frozenset((o.object_id, o.observable, o.fingerprint) for o in state.observations),
            frozenset((h.ref, h.status, h.predicted) for h in state.hypotheses),
            frozenset(state.authorized_checks),
            frozenset(state.completed_checks),
            frozenset(state.uncovered),
            state.conflicting,
        )
        prev = self._previous.get(state.scope)
        self._previous[state.scope] = material
        # Track the same unresolved gap, not lack of global activity. A retry
        # of one native decision revision is not an additional stalled round.
        missing = frozenset(state.uncovered)
        previous_missing, previous_age, previous_revision = self._ages.get(
            state.scope, (frozenset(), 0, "")
        )
        old_age = previous_age if missing == previous_missing else 0
        age = old_age
        if missing:
            if missing != previous_missing or previous_revision != state.revision:
                age += 1
        else:
            age = 0
        self._ages[state.scope] = (missing, age, state.revision)
        changed = prev is None or material != prev
        gaps: list[Gap] = []
        if state.role == Role.HVA:
            if changed:
                gaps.append(Gap.VALIDATION)
        else:
            if (missing and old_age < self.threshold <= age) or (
                changed and (state.conflicting or state.hypotheses and not state.live)
            ):
                gaps.append(Gap.COVERAGE)
            if changed and len(state.live) >= 2:
                # Actual useful differentiation must be proved by method admission.
                gaps.append(Gap.DISCRIMINATION)
            if state.object_id and (prev is None or material[:2] != prev[:2]):
                gaps.append(Gap.CHALLENGE)
        return tuple(gaps)

    def expire(self, scope: tuple) -> None:
        self._previous.pop(scope, None)
        self._ages.pop(scope, None)
