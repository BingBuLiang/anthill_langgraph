"""Assignment-local control over the current Host assessment."""


from anthill.contracts.goals import (
    InspectEvidenceAction,
    InvestigationFeedback,
    InvestigationProgress,
    ReadCliAction,
    ReadNetworkAction,
    VerificationAction,
)


class InvestigationProgressTracker:
    """Count adjudication checkpoints and bound incomplete acquisition chains."""

    def __init__(
        self, no_progress_limit: int, chain_limit: int,
    ) -> None:
        self._limit = no_progress_limit
        self._chain_limit = chain_limit
        self._actions: set[tuple[str, str]] = set()
        self._boundaries: dict[tuple[str, str], InvestigationFeedback] = {}
        self._directions: dict[str, InvestigationFeedback] = {}
        self._steps = 0
        self._cycles = 0
        self._progress = 0
        self._stalled = 0
        self._repeated = 0
        self._unavailable = 0
        self._recent: tuple[str, ...] = ()
        self.reads = 0
        self.unknown_reads = 0
        self.reuses = 0
        self.skill_loads = 0
        self.skill_reuses = 0
        self.stop: str | None = None
        self._resource_boundary: str | None = None

    def _complete(self, changes: set[str]) -> None:
        self._steps = 0
        self._cycles += 1
        if changes:
            self._stalled = 0
            self._progress += 1
            self._recent = tuple(sorted(changes))
            self.stop = None
            self._resource_boundary = None
        else:
            self._stalled += 1
            if self._stalled >= self._limit and self.stop is None:
                self.stop = self._resource_boundary or "INVESTIGATION_NO_PROGRESS"

    def note_cognition_commit(self) -> None:
        self._complete({"COGNITION_COMMITTED"})

    def reopen_for_material(self) -> None:
        """Allow a new checkpoint after independent formal acquisition."""
        if self.stop:
            self.stop = None
            self._steps = 0

    def consume_material(self) -> None:
        """Grant investigation room after actual new delivery, without crediting an assessment."""
        self._steps = self._stalled = 0
        if self.stop == "INVESTIGATION_NO_PROGRESS":
            self.stop = None

    def action(
        self, action: VerificationAction, key: str, reason: str | None = None,
        *, repeated: bool = False, resource: bool = False,
    ) -> None:
        is_read = isinstance(action, (ReadNetworkAction, ReadCliAction))
        signature = (key, reason or "")
        repeated = repeated or signature in self._actions
        self._actions.add(signature)
        self._steps += 1
        if reason:
            self._unavailable += 1
            if resource:
                self._resource_boundary = reason
            self._boundaries.setdefault(
                signature,
                InvestigationFeedback(
                    action=action.request.operation
                    if isinstance(action, InspectEvidenceAction)
                    else action.kind,
                    reason=reason,
                ),
            )
        if not reason and is_read:
            self._directions.setdefault(key, InvestigationFeedback(
                action=action.kind, reason=action.request.purpose,
            ))
        if repeated:
            self._repeated += 1
        if repeated or self._steps >= self._chain_limit:
            self._complete(set())

    def snapshot(
        self, resources: dict[str, int],
    ) -> InvestigationProgress:
        return InvestigationProgress(
            stop_reason=self.stop,
            recent_changes=self._recent,
            acquisition_directions=tuple(self._directions.values())[-8:],
            feedback=tuple(self._boundaries.values())[-16:],
            completed_cycles=self._cycles,
            material_progress_cycles=self._progress,
            consecutive_no_progress=self._stalled,
            repeated_actions=self._repeated,
            unavailable_actions=self._unavailable,
            observation_reuses=self.reuses,
            physical_reads=self.reads,
            unknown_physical_reads=self.unknown_reads,
            skill_loads=self.skill_loads,
            skill_reuses=self.skill_reuses,
            resource_usage=resources,
        )
