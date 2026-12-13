"""Assignment-local observations for audit and model feedback."""


from anthill.contracts.verification import (
    InspectEvidenceAction,
    InvestigationFeedback,
    InvestigationProgress,
    ReadCliAction,
    ReadNetworkAction,
    VerificationAction,
)


class InvestigationProgressTracker:
    """Summarize observed actions without restricting the next one."""

    def __init__(self) -> None:
        self._actions: set[tuple[str, str]] = set()
        self._boundaries: dict[tuple[str, str], InvestigationFeedback] = {}
        self._directions: dict[str, InvestigationFeedback] = {}
        self._cycles = 0
        self._progress = 0
        self._repeated = 0
        self._unavailable = 0
        self._recent: tuple[str, ...] = ()
        self.reads = 0
        self.unknown_reads = 0
        self.reuses = 0
        self.skill_loads = 0
        self.skill_reuses = 0

    def note_cognition_commit(self) -> None:
        self._cycles += 1
        self._progress += 1
        self._recent = ("COGNITION_COMMITTED",)

    def action(
        self, action: VerificationAction, key: str, reason: str | None = None,
        *, repeated: bool = False,
    ) -> None:
        is_read = isinstance(action, (ReadNetworkAction, ReadCliAction))
        signature = (key, reason or "")
        repeated = repeated or signature in self._actions
        self._actions.add(signature)
        if reason:
            self._unavailable += 1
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

    def snapshot(
        self, resources: dict[str, int],
    ) -> InvestigationProgress:
        return InvestigationProgress(
            recent_changes=self._recent,
            acquisition_directions=tuple(self._directions.values())[-8:],
            feedback=tuple(self._boundaries.values())[-16:],
            completed_cycles=self._cycles,
            material_progress_cycles=self._progress,
            repeated_actions=self._repeated,
            unavailable_actions=self._unavailable,
            observation_reuses=self.reuses,
            physical_reads=self.reads,
            unknown_physical_reads=self.unknown_reads,
            skill_loads=self.skill_loads,
            skill_reuses=self.skill_reuses,
            resource_usage=resources,
        )
