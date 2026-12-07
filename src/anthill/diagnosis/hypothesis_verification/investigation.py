"""Assignment-local control over the current Host assessment."""

from collections.abc import Callable
from time import perf_counter

from anthill.contracts.goals import (
    AssessmentRecord,
    AssessmentStop,
    GoalAssessment,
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
        material_identity: Callable[[str, str], str],
    ) -> None:
        self._limit = no_progress_limit
        self._chain_limit = chain_limit
        self._material_identity = material_identity
        self._known_relevant: set[str] = set()
        self._seen_updates: set[tuple[str, str]] = set()
        self._judgments: dict[str, str] = {}
        self._seen_material: set[str] = set()
        self._actions: set[tuple[str, str]] = set()
        self._boundaries: dict[tuple[str, str], InvestigationFeedback] = {}
        self._planned = False
        self._directions: dict[str, InvestigationFeedback] = {}
        self._steps = 0
        self._cycles = 0
        self._progress = 0
        self._stalled = 0
        self._repeated = 0
        self._unavailable = 0
        self._recent: tuple[str, ...] = ()
        self.control_seconds = 0.0
        self.reads = 0
        self.unknown_reads = 0
        self.reuses = 0
        self.skill_loads = 0
        self.skill_reuses = 0
        self.stop: AssessmentStop | None = None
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
                self.stop = self.boundary_stop("INVESTIGATION_NO_PROGRESS")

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
        if self.stop and self.stop.reason_code == "INVESTIGATION_NO_PROGRESS":
            self.stop = None

    def boundary_stop(self, reason: str) -> AssessmentStop:
        if self._resource_boundary:
            return AssessmentStop(kind="RESOURCE", reason_code=self._resource_boundary)
        return AssessmentStop(kind="EPISTEMIC", reason_code=reason)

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

    def checkpoint(
        self, assessment: GoalAssessment, records: tuple[AssessmentRecord, ...],
        *, adjudicated: bool,
    ) -> None:
        started = perf_counter()
        changes: set[str] = set()
        applicable = set(assessment.applicable_assessment_refs)
        for row in records:
            premise = row.premise_id
            if premise is None or row.assessment_id not in applicable:
                continue
            item = row.proposal
            material = {
                self._material_identity(ref, assessment.material_observation_refs.get(ref, ref))
                for ref in (*row.grounding_span_refs, *item.evidence_refs, *item.finding_refs)
            }
            label = item.assessment
            if row.argument and premise in self._judgments and self._judgments[premise] != label:
                changes.add(f"{label}:{premise}")
            self._judgments[premise] = label
            for basis in material:
                token = (premise, basis)
                if (
                    token not in self._seen_updates
                    and (premise in self._known_relevant or basis not in self._seen_material)
                ):
                    changes.add(f"{label}:{premise}")
                self._seen_updates.add(token)
                self._seen_material.add(basis)

        # An unresolved declaration alone cannot create a new credit bucket for
        # a basis already credited to another premise with the same judgment.
        initial_plan = adjudicated and not self._planned and bool(records)
        if initial_plan:
            self._known_relevant.update(row.premise_id for row in records if row.premise_id)
            self._planned = True
        if changes or adjudicated and (not initial_plan or self._steps):
            self._complete(changes)
        self.control_seconds += perf_counter() - started

    def snapshot(
        self, assessment: GoalAssessment, resources: dict[str, int], *, seconds: float = 0.0,
    ) -> InvestigationProgress:
        return InvestigationProgress(
            gap_codes=assessment.reason_codes,
            assessment_stop=self.stop,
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
            control_seconds=self.control_seconds + seconds,
            resource_usage=resources,
        )
