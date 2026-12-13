"""Case-owned hypotheses, claims and relations reconstructed from cognition commits."""

from dataclasses import dataclass, field

from anthill.contracts.cognition import (
    BoundRef, Claim, ClaimEvaluation, CognitionCommit, Hypothesis, Relation,
)
from anthill.contracts.context_pack import EpistemicStateSummary, HypothesisStateSummary
from anthill.contracts.errors import ContractViolation


@dataclass(frozen=True, slots=True)
class HypothesisSnapshot:
    hypothesis: Hypothesis
    revision: int
    mechanism_version: int
    snapshot_version: int

    @property
    def ref(self) -> str:
        return self.hypothesis.ref

    @property
    def mechanism(self) -> str:
        return self.hypothesis.mechanism

    @property
    def fault_targets(self) -> tuple[str, ...]:
        return self.hypothesis.fault_targets

    @property
    def rationale(self) -> str:
        return self.hypothesis.rationale

    @property
    def evidence_assessment(self):
        return self.hypothesis.evidence_assessment


@dataclass(slots=True)
class _HypothesisTrack:
    history: list[HypothesisSnapshot] = field(default_factory=list)

    @property
    def current(self) -> HypothesisSnapshot:
        return self.history[-1]


class EpistemicState:
    def __init__(self, *, case_id: str) -> None:
        self.case_id = case_id
        self._hypotheses: dict[str, _HypothesisTrack] = {}
        self.claims: dict[str, Claim] = {}
        self.claim_evaluations: dict[tuple[str, str, str], ClaimEvaluation] = {}
        self.relations: dict[tuple[str, str, str, str, str], Relation] = {}
        self.hypothesis_evaluation_basis: dict[str, tuple[int, tuple[BoundRef, ...]]] = {}
        self.has_cognition = False

    @classmethod
    def from_events(cls, case_id, events):
        state = cls(case_id=case_id)
        for event in events:
            if event["kind"] == "cognition_committed":
                state.record_cognition(CognitionCommit.model_validate(event["payload"]))
        return state

    def hypothesis(self, ref: str) -> HypothesisSnapshot | None:
        track = self._hypotheses.get(ref)
        return track.current if track else None

    def hypothesis_at(self, ref: str, revision: int) -> HypothesisSnapshot | None:
        track = self._hypotheses.get(ref)
        return next((row for row in track.history if row.snapshot_version == revision), None) if track else None

    def record_hypothesis(self, hypothesis: Hypothesis, revision: int) -> None:
        track = self._hypotheses.setdefault(hypothesis.ref, _HypothesisTrack())
        previous = track.current if track.history else None
        if previous and previous.hypothesis == hypothesis:
            return
        version = 1
        if previous:
            substantive = (
                previous.mechanism.split() != hypothesis.mechanism.split()
                or set(previous.fault_targets) != set(hypothesis.fault_targets)
            )
            version = previous.mechanism_version + int(substantive)
            if substantive or previous.evidence_assessment != hypothesis.evidence_assessment:
                self.hypothesis_evaluation_basis.pop(hypothesis.ref, None)
        track.history.append(HypothesisSnapshot(hypothesis, revision, version, len(track.history) + 1))

    def record_cognition(self, commit: CognitionCommit) -> None:
        if commit.case_id != self.case_id or (
            commit.producer.role != "diagnosis.general" and (commit.hypotheses or commit.hypothesis_evaluation_basis)
        ):
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        if any(row.producer != commit.producer for row in (*commit.evaluations, *commit.relations)):
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        for claim in commit.claims:
            prior = self.claims.get(claim.ref)
            if prior is None and (claim.version != 1 or claim.producer != commit.producer):
                raise ContractViolation("INVALID_CLAIM_ORIGIN")
            if prior is not None and (
                claim.version != prior.version + 1 or claim.producer != prior.producer
            ):
                raise ContractViolation("INVALID_CLAIM_VERSION")
        for hypothesis in commit.hypotheses:
            self.record_hypothesis(hypothesis, commit.revision)
        for ref, basis in commit.hypothesis_evaluation_basis.items():
            snapshot = self.hypothesis(ref)
            if snapshot is None:
                raise ContractViolation("UNKNOWN_HYPOTHESIS")
            self.hypothesis_evaluation_basis[ref] = snapshot.mechanism_version, basis
        for claim in commit.claims:
            self.claims.pop(claim.ref, None)
            self.claims[claim.ref] = claim
        for row in commit.evaluations:
            self.claim_evaluations[row.subject.ref, row.producer.role, row.producer.instance_handle] = row
        for row in commit.relations:
            self.relations[
                row.source.ref, row.target.ref, row.relation,
                row.producer.role, row.producer.instance_handle,
            ] = row
        self.has_cognition = True

    def summary(self) -> EpistemicStateSummary:
        return EpistemicStateSummary(hypotheses=tuple(
            HypothesisStateSummary(
                **track.current.hypothesis.model_dump(),
                mechanism_version=track.current.mechanism_version,
                snapshot_version=track.current.snapshot_version,
                first_revision=track.history[0].revision,
                last_revision=track.current.revision,
                revisions=tuple(snapshot.revision for snapshot in track.history),
            )
            for _, track in sorted(self._hypotheses.items())
        ))

    @property
    def hypothesis_refs(self) -> tuple[str, ...]:
        return tuple(sorted(self._hypotheses))
