"""Host-owned hypothesis and question state projected from committed diagnosis events.

Replay preserves accepted question identity, revisions, results, and dispositions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import JsonValue, TypeAdapter

from anthill.contracts.cognition import BoundRef, Claim, ClaimEvaluation, CognitionCommit, Relation
from anthill.contracts.context_pack import (
    CriticalUnknownStateSummary,
    EpistemicStateSummary,
    HypothesisAssessmentAudit,
    HypothesisBasis,
    HypothesisStateSummary,
    QuestionActionLink,
    QuestionInvestigationResult,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import EvidenceAssessment


@dataclass(frozen=True, slots=True)
class HypothesisSnapshot:
    ref: str
    assessment: str
    rationale: str
    fault_targets: tuple[str, ...]
    revision: int
    mechanism_version: int = 1
    investigation_priority: str | None = None
    explanation_status: str | None = None
    unresolved_preconditions: tuple[str, ...] = ()
    most_specific_localization: str | None = None
    alternative_to: tuple[str, ...] = ()
    mechanism: str = ""
    necessary_unknown_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    knowledge_refs: tuple[str, ...] = ()
    interpretation_refs: tuple[str, ...] = ()
    interpretation_revisions: tuple[tuple[str, int], ...] = ()
    basis_refs: tuple[str, ...] = ()
    evidence_assessment: EvidenceAssessment | None = None
    supports: tuple[HypothesisBasis, ...] = ()
    conflicts: tuple[HypothesisBasis, ...] = ()


def topology_citation_pins(events: Sequence[Mapping[str, JsonValue]]) -> dict[str, dict]:
    pins = {}
    for event in events:
        payload = event.get("payload")
        if event.get("kind") == "diagnosis_turn" and isinstance(payload, dict):
            recorded = payload.get("structure_basis")
            if isinstance(recorded, dict):
                pins.update((key, row) for key, row in recorded.items() if isinstance(row, dict))
    return pins


def distinct_basis(rows: tuple[HypothesisBasis, ...]) -> tuple[HypothesisBasis, ...]:
    seen = {}
    for row in rows:
        seen.setdefault(row.identity, row)
    return tuple(seen.values())


def project_hypothesis_basis(
    row: HypothesisStateSummary, is_current: Callable[[str], bool],
) -> HypothesisStateSummary:
    """Attenuate the current view while keeping accepted revisions intact."""
    ref_fields = ("evidence_refs", "span_refs", "basis_refs")
    directional = set(row.evidence_refs) | set(row.span_refs) | {
        ref for basis in (*row.supports, *row.conflicts) for ref in basis.basis_ids
    }
    refs = directional | set(row.basis_refs) | set(row.interpretation_refs)
    current = {ref for ref in refs if is_current(ref)}
    lost = refs - current
    if not lost:
        return row
    update = {
        field: tuple(ref for ref in getattr(row, field) if ref in current)
        for field in ref_fields
    }
    update["interpretation_refs"] = tuple(ref for ref in row.interpretation_refs if ref in current)
    for direction in ("supports", "conflicts"):
        update[direction] = tuple(
            basis.model_copy(update={"basis_ids": tuple(ref for ref in basis.basis_ids if ref in current)})
            for basis in getattr(row, direction)
        )
    if lost_directional := lost & directional:
        if row.evidence_assessment in {"SUPPORTED", "REFUTED", "PROVISIONAL"}:
            update["evidence_assessment"] = None
            update["unavailable_assessment_basis"] = tuple(sorted(lost_directional))
        if row.explanation_status in {"ADEQUATE", "CONTRADICTED"}:
            update["explanation_status"] = "INCOMPLETE"
    return row.model_copy(update=update)


@dataclass(frozen=True, slots=True)
class CandidateInterpretationSnapshot:
    ref: str
    kind: str
    claim_text: str
    target_objects: tuple[str, ...]
    span_refs: tuple[str, ...]
    depends_on_interpretations: tuple[str, ...]
    knowledge_refs: tuple[str, ...]
    hypothesis_refs: tuple[str, ...]
    relation_to_hypothesis: str | None
    unresolved_preconditions: tuple[str, ...]
    revision: int
    dependency_revisions: tuple[tuple[str, int], ...] = ()
    evidence_refs: tuple[str, ...] = ()
    supersedes_ref: str | None = None


_INTERPRETATION = TypeAdapter(CandidateInterpretationSnapshot)


def interpretation_json(snapshot: CandidateInterpretationSnapshot) -> dict[str, Any]:
    return _INTERPRETATION.dump_python(snapshot, mode="json")


@dataclass(slots=True)
class _HypothesisTrack:
    ref: str
    first_revision: int
    history: list[HypothesisSnapshot] = field(default_factory=list)
    audits: list[HypothesisAssessmentAudit] = field(default_factory=list)

    @property
    def current(self) -> HypothesisSnapshot:
        return self.history[-1]


@dataclass(slots=True)
class _CriticalUnknownTrack:
    ref: str
    question_id: str
    first_revision: int
    last_revision: int
    questions: list[str] = field(default_factory=list)
    hypothesis_refs: tuple[str, ...] = ()
    investigation_value: str | None = None
    target_objects: tuple[str, ...] = ()
    disposition: Literal["OPEN", "ANSWERED", "DROPPED"] = "OPEN"
    disposition_reason: str | None = None
    answer: str | None = None
    answer_basis_refs: tuple[str, ...] = ()
    latest_investigation: QuestionInvestigationResult | None = None
    supersedes_ref: str | None = None
    superseded_by: str | None = None

    @property
    def question(self) -> str:
        return self.questions[-1]


class EpistemicState:
    """宿主侧、确定性的假设/关键未知跨轮累加器（纯内存，无 I/O）。"""

    def __init__(self, *, case_id: str) -> None:
        self.case_id = case_id
        self._hypotheses: dict[str, _HypothesisTrack] = {}
        self.claims: dict[str, Claim] = {}
        self.claim_evaluations: dict[tuple[str, str, str | None], ClaimEvaluation] = {}
        self.relations: dict[tuple[str, str, str, str, str | None], Relation] = {}
        self.hypothesis_evaluation_basis: dict[str, tuple[int, tuple[BoundRef, ...]]] = {}
        self.has_cognition = False
        self._critical_unknowns: dict[str, _CriticalUnknownTrack] = {}
        self._interpretations: dict[str, CandidateInterpretationSnapshot] = {}
        self.superseded_interpretations: set[str] = set()
        self.interpretation_history: dict[tuple[str, int], CandidateInterpretationSnapshot] = {}

    def hypothesis(self, ref: str) -> HypothesisSnapshot | None:
        track = self._hypotheses.get(ref)
        return track.current if track else None

    def record_cognition(self, commit: CognitionCommit) -> None:
        if commit.case_id != self.case_id or (
            commit.producer.assignment_ref and (commit.hypotheses or commit.hypothesis_evaluation_basis)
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
        self.record_turn(
            {"hypotheses": commit.hypotheses, "next_action": "SUBMIT_REASONING_UPDATE"},
            revision=commit.revision,
        )
        for ref, basis in commit.hypothesis_evaluation_basis.items():
            snapshot = self.hypothesis(ref)
            if snapshot is None:
                raise ContractViolation("UNKNOWN_HYPOTHESIS")
            self.hypothesis_evaluation_basis[ref] = snapshot.mechanism_version, basis
        for claim in commit.claims:
            self.claims.pop(claim.ref, None)
            self.claims[claim.ref] = claim
        for row in commit.evaluations:
            self.claim_evaluations[row.subject.ref, row.producer.role, row.producer.assignment_ref] = row
        for row in commit.relations:
            self.relations[
                row.source.ref, row.target.ref, row.relation,
                row.producer.role, row.producer.assignment_ref,
            ] = row
        self.has_cognition = True

    @property
    def interpretation_refs(self) -> frozenset[str]:
        return frozenset(self._interpretations.keys() - self.superseded_interpretations)

    def interpretation_is_current(
        self, ref: str, revision: int, source_current: Callable[[str], bool] = lambda _: True,
    ) -> bool:
        pending = [(ref, revision)]
        visited = set()
        while pending:
            identity = pending.pop()
            if identity in visited:
                continue
            visited.add(identity)
            row = self._interpretations.get(identity[0])
            if (
                row is None or row.ref in self.superseded_interpretations or row.revision != identity[1]
                or not all(source_current(source) for source in (*row.evidence_refs, *row.span_refs))
                or len(row.dependency_revisions) != len(row.depends_on_interpretations)
            ):
                return False
            pending.extend(row.dependency_revisions)
        return True

    def interpretations(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "ref": item.ref,
                "kind": item.kind,
                "claim_text": item.claim_text,
                "target_objects": list(item.target_objects),
                "span_refs": list(item.span_refs),
                "evidence_refs": list(item.evidence_refs),
                "depends_on_interpretations": list(item.depends_on_interpretations),
                "knowledge_refs": list(item.knowledge_refs),
                "hypothesis_refs": list(item.hypothesis_refs),
                "relation_to_hypothesis": item.relation_to_hypothesis,
                "unresolved_preconditions": list(item.unresolved_preconditions),
                "revision": item.revision,
                **({"supersedes_ref": item.supersedes_ref} if item.supersedes_ref else {}),
            }
            for item in self._interpretations.values()
        )

    # ------------------------------------------------------------------ #
    # 写入：来自受理的 DiagnosisTurn（唯一声明入口）
    # ------------------------------------------------------------------ #

    def record_turn(self, turn: Any, *, revision: int) -> None:
        """受理一轮 `DiagnosisTurn`：upsert 假设快照与关键未知生命周期。

        `turn` 只用到 `.hypotheses`（ref/assessment/rationale/supports/conflicts/
        fault_targets）与 `.critical_unknowns`（ref/question/hypothesis_refs/
        target_objects），与 supervisor 契约保持解耦；接受已受理 turn
        的对象或其在 trace 里的 JSON 形态（`Mapping`），便于离线回放。
        """
        if isinstance(turn, dict):
            hypotheses = turn.get("hypotheses", ())
            unknowns = turn.get("critical_unknowns", ())
            interps = turn.get("candidate_interpretations", ())
            dispositions = turn.get("question_dispositions", ())
            cognition_only = turn.get("next_action") == "SUBMIT_REASONING_UPDATE"
        else:
            hypotheses = turn.hypotheses
            unknowns = turn.critical_unknowns
            interps = getattr(turn, "candidate_interpretations", ())
            dispositions = getattr(turn, "question_dispositions", ())
            cognition_only = getattr(getattr(turn, "action", None), "kind", None) == "SUBMIT_REASONING_UPDATE"
        self._record_questions(unknowns, dispositions, revision)
        declared = {}
        for interp in interps:
            if isinstance(interp, dict):
                iref = interp["ref"]
                snap = CandidateInterpretationSnapshot(
                    ref=iref,
                    kind=str(interp.get("kind") or "DIRECT_READING"),
                    claim_text=str(interp.get("claim_text") or ""),
                    target_objects=tuple(interp.get("target_objects", ())),
                    span_refs=tuple(interp.get("span_refs", ())),
                    evidence_refs=tuple(interp.get("evidence_refs", ())),
                    depends_on_interpretations=tuple(interp.get("depends_on_interpretations", ())),
                    knowledge_refs=tuple(interp.get("knowledge_refs", ())),
                    hypothesis_refs=tuple(interp.get("hypothesis_refs", ())),
                    relation_to_hypothesis=interp.get("relation_to_hypothesis", "INDICATES"),
                    unresolved_preconditions=tuple(interp.get("unresolved_preconditions", ())),
                    supersedes_ref=interp.get("supersedes_ref"),
                    revision=revision,
                )
            else:
                iref = interp.ref
                snap = CandidateInterpretationSnapshot(
                    ref=iref,
                    kind=interp.kind,
                    claim_text=interp.claim_text,
                    target_objects=tuple(interp.target_objects),
                    span_refs=tuple(interp.span_refs),
                    evidence_refs=tuple(interp.evidence_refs),
                    depends_on_interpretations=tuple(interp.depends_on_interpretations),
                    knowledge_refs=tuple(interp.knowledge_refs),
                    hypothesis_refs=tuple(interp.hypothesis_refs),
                    relation_to_hypothesis=interp.relation_to_hypothesis,
                    unresolved_preconditions=tuple(interp.unresolved_preconditions),
                    supersedes_ref=interp.supersedes_ref,
                    revision=revision,
                )
            if iref in declared and declared[iref] != snap:
                raise ContractViolation(f"Conflicting declarations of interpretation: {iref}")
            declared[iref] = snap
        available = self._interpretations.copy()
        # Resolve parents first so a repeated declaration keeps its original revision.
        pending = declared.copy()
        while pending:
            ready = [ref for ref, row in pending.items()
                     if not set(row.depends_on_interpretations).intersection(pending)]
            if not ready:
                raise ContractViolation("CYCLIC_INTERPRETATION_DEPENDENCY")
            for ref in ready:
                row = pending.pop(ref)
                prior = available.get(ref)
                snapshot = replace(row, dependency_revisions=tuple(
                    (parent, available[parent].revision)
                    for parent in row.depends_on_interpretations if parent in available
                ), supersedes_ref=row.supersedes_ref or (prior.supersedes_ref if prior else None))
                if prior is not None and replace(snapshot, revision=prior.revision) == prior:
                    continue
                available[ref] = snapshot
        for ref, snapshot in available.items():
            if self._interpretations.get(ref) == snapshot:
                continue
            if snapshot.supersedes_ref:
                self.superseded_interpretations.add(snapshot.supersedes_ref)
            identity = (ref, revision)
            prior = self.interpretation_history.get(identity)
            if prior is not None and prior != snapshot:
                raise ContractViolation(f"Conflicting interpretation revision: {identity}")
            self.interpretation_history[identity] = snapshot
            self._interpretations[ref] = snapshot
        for hypothesis in hypotheses:
            if isinstance(hypothesis, dict):
                ref = hypothesis["ref"]
                assessment = hypothesis["assessment"]
                rationale = hypothesis["rationale"]
                mechanism = hypothesis.get("mechanism", "")
                necessary_refs = tuple(hypothesis.get("necessary_unknown_refs", ()))
                fault_targets = tuple(hypothesis.get("fault_targets", ()))
            else:
                ref = hypothesis.ref
                assessment = hypothesis.assessment
                rationale = hypothesis.rationale
                mechanism = getattr(hypothesis, "mechanism", "")
                necessary_refs = tuple(getattr(hypothesis, "necessary_unknown_refs", ()))
                fault_targets = tuple(hypothesis.fault_targets)
            investigation_priority = (
                hypothesis.get("investigation_priority") if isinstance(hypothesis, dict)
                else getattr(hypothesis, "investigation_priority", None)
            )
            explanation_status = (
                hypothesis.get("explanation_status")
                if isinstance(hypothesis, dict)
                else getattr(hypothesis, "explanation_status", None)
            )
            supports, conflicts = (
                tuple(HypothesisBasis.model_validate(item) for item in (
                    hypothesis.get(field, ()) if isinstance(hypothesis, dict) else getattr(hypothesis, field, ())
                ))
                for field in ("supports", "conflicts")
            )
            unresolved_preconditions = (
                tuple(hypothesis.get("unresolved_preconditions", ()))
                if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "unresolved_preconditions", ()))
            )
            most_specific_localization = (
                hypothesis.get("most_specific_localization")
                if isinstance(hypothesis, dict)
                else getattr(hypothesis, "most_specific_localization", None)
            )
            alternative_to = (
                tuple(hypothesis.get("alternative_to", ()))
                if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "alternative_to", ()))
            )
            evidence_refs = (
                tuple(hypothesis.get("evidence_refs", ()))
                if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "evidence_refs", ()))
            )
            span_refs = (
                tuple(hypothesis.get("span_refs", ())) if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "span_refs", ()))
            )
            knowledge_refs = (
                tuple(hypothesis.get("knowledge_refs", ())) if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "knowledge_refs", ()))
            )
            interpretation_refs = (
                tuple(hypothesis.get("interpretation_refs", ())) if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "interpretation_refs", ()))
            )
            get = hypothesis.get if isinstance(hypothesis, dict) else (
                lambda key, default, row=hypothesis: getattr(row, key, default)
            )
            basis_refs = tuple(get("basis_refs", ()))
            interpretation_revisions = dict(get("interpretation_revisions", ()))
            for binding in get("bind_interpretation_refs", ()):
                interpretation_revisions[binding] = self._interpretations[binding].revision
            interpretation_revisions = tuple(sorted(interpretation_revisions.items()))
            evidence_assessment = (
                hypothesis.get("evidence_assessment")
                if isinstance(hypothesis, dict)
                else getattr(hypothesis, "evidence_assessment", None)
            )
            track = self._hypotheses.get(ref)
            previous = track.current if track is not None else None
            changed = previous is None or (
                (previous.assessment != assessment and not cognition_only)
                or previous.rationale != rationale
                or previous.investigation_priority != investigation_priority
                or previous.mechanism != mechanism
                or previous.necessary_unknown_refs != necessary_refs
                or previous.evidence_refs != evidence_refs
                or previous.span_refs != span_refs
                or previous.knowledge_refs != knowledge_refs
                or previous.interpretation_refs != interpretation_refs
                or previous.basis_refs != basis_refs
                or previous.interpretation_revisions != interpretation_revisions
                or previous.fault_targets != fault_targets
                or previous.explanation_status != explanation_status
                or previous.unresolved_preconditions != unresolved_preconditions
                or previous.most_specific_localization != most_specific_localization
                or previous.alternative_to != alternative_to
                or previous.evidence_assessment != evidence_assessment
                or previous.supports != supports
                or previous.conflicts != conflicts
            )
            if track is None:
                track = _HypothesisTrack(ref=ref, first_revision=revision)
                self._hypotheses[ref] = track
            if changed:
                if previous and (previous.evidence_assessment != evidence_assessment
                                 or previous.supports != supports or previous.conflicts != conflicts):
                    self.hypothesis_evaluation_basis.pop(ref, None)
                snapshot = HypothesisSnapshot(
                    ref=ref,
                    assessment=assessment,
                    rationale=rationale,
                    investigation_priority=investigation_priority,
                    mechanism=mechanism,
                    necessary_unknown_refs=necessary_refs,
                    evidence_refs=evidence_refs,
                    span_refs=span_refs,
                    knowledge_refs=knowledge_refs,
                    interpretation_refs=interpretation_refs,
                    interpretation_revisions=interpretation_revisions,
                    basis_refs=basis_refs,
                    fault_targets=fault_targets,
                    explanation_status=explanation_status,
                    unresolved_preconditions=unresolved_preconditions,
                    most_specific_localization=most_specific_localization,
                    alternative_to=alternative_to,
                    evidence_assessment=evidence_assessment,
                    supports=supports,
                    conflicts=conflicts,
                    revision=revision,
                    mechanism_version=(
                        1 if previous is None else previous.mechanism_version + int(
                            " ".join(previous.mechanism.split()) != " ".join(mechanism.split())
                            or set(previous.fault_targets) != set(fault_targets)
                        )
                    ),
                )
                track.history.append(snapshot)
                # L4-P2：已受理档位变更的确定性审计（不读语义，纯粹对比快照）。
                track.audits.append(
                    HypothesisAssessmentAudit(
                        revision=revision,
                        previous_assessment=previous.assessment if previous else None,
                        assessment=assessment,
                        explanation_status=explanation_status,
                        mechanism_changed=previous is not None and previous.mechanism != mechanism,
                        fault_targets_changed=previous is not None and set(previous.fault_targets) != set(fault_targets),
                    )
                )
    def _record_questions(
        self, unknowns: Iterable[Any], dispositions: Iterable[Any], revision: int,
    ) -> None:
        pending: dict[str, _CriticalUnknownTrack] = {}
        declarations = list(unknowns)
        if any((row.get("supersedes_ref") if isinstance(row, dict) else getattr(row, "supersedes_ref", None)) for row in declarations):
            by_ref = {(row["ref"] if isinstance(row, dict) else row.ref): row for row in declarations}
            declarations = []
            while by_ref:
                ready = [ref for ref, row in by_ref.items()
                         if (row.get("supersedes_ref") if isinstance(row, dict) else getattr(row, "supersedes_ref", None)) not in by_ref]
                if not ready:
                    raise ContractViolation("CYCLIC_QUESTION_SUPERSEDES")
                declarations.extend(by_ref.pop(ref) for ref in ready)
        for unknown in declarations:
            if isinstance(unknown, dict):
                ref = unknown["ref"]
                question = unknown["question"]
                refs = tuple(unknown.get("hypothesis_refs", ()))
                value = unknown.get("investigation_value")
                objects = tuple(unknown.get("target_objects", ()))
                supersedes_ref = unknown.get("supersedes_ref")
            else:
                ref = unknown.ref
                question = unknown.question
                refs = tuple(unknown.hypothesis_refs)
                value = getattr(unknown, "investigation_value", None)
                objects = tuple(getattr(unknown, "target_objects", ()))
                supersedes_ref = getattr(unknown, "supersedes_ref", None)
            track = self._critical_unknowns.get(ref)
            if track is None:
                if supersedes_ref is not None:
                    prior_track = pending.get(supersedes_ref) or self._critical_unknowns.get(
                        supersedes_ref
                    )
                    if prior_track is None or supersedes_ref == ref or prior_track.superseded_by:
                        raise ContractViolation(
                            f"INVALID_SUPERSEDES_QUESTION_REF: {supersedes_ref}"
                        )
                    pending[supersedes_ref] = replace(
                        prior_track,
                        superseded_by=ref,
                        disposition="DROPPED" if prior_track.disposition == "OPEN" else prior_track.disposition,
                        disposition_reason=(
                            f"SUPERSEDED_BY:{ref}" if prior_track.disposition == "OPEN"
                            else prior_track.disposition_reason
                        ),
                        last_revision=revision,
                    )
                pending[ref] = _CriticalUnknownTrack(
                    ref=ref,
                    question_id=f"question:{uuid5(NAMESPACE_URL, f'{self.case_id}/{ref}').hex}",
                    first_revision=revision,
                    last_revision=revision,
                    questions=[question],
                    hypothesis_refs=refs,
                    investigation_value=value,
                    target_objects=objects,
                    supersedes_ref=supersedes_ref,
                )
                continue
            if supersedes_ref is not None:
                raise ContractViolation(
                    f"QUESTION_REF_ALREADY_EXISTS: {ref}; use a fresh ref when superseding {supersedes_ref}"
                )
            reformulated = (
                track.question != question
                or set(track.hypothesis_refs) != set(refs)
                or (objects and set(objects) != set(track.target_objects))
            )
            if reformulated:
                raise ContractViolation(
                    f"QUESTION_REF_IMMUTABLE: {ref}; create a new question ref "
                    f"(with optional supersedes_ref={ref!r}) when changing question semantics, "
                    "or use question_dispositions to answer/drop/keep it open"
                )
            if value and not track.investigation_value:
                pending[ref] = replace(track, investigation_value=value)
        seen: set[str] = set()
        for item in dispositions:
            data = item if isinstance(item, dict) else item.model_dump()
            ref = data["question_ref"]
            track = pending.get(ref) or self._critical_unknowns.get(ref)
            if track is None or ref in seen:
                raise ContractViolation(f"INVALID_QUESTION_DISPOSITION_REF: {ref}")
            seen.add(ref)
            if data["outcome"] in {"ANSWERED", "OPEN", "DROPPED"}:
                if track.superseded_by:
                    raise ContractViolation(f"QUESTION_SUPERSEDED: {ref}")
                updated = replace(
                    track, disposition=data["outcome"], disposition_reason=data["reason"],
                    answer=data.get("answer") if data["outcome"] == "ANSWERED" else None,
                    answer_basis_refs=tuple(data.get("basis_refs", ()))
                    if data["outcome"] == "ANSWERED" else (),
                )
                if updated != track:
                    pending[ref] = replace(updated, last_revision=revision)
        self._critical_unknowns.update(pending)

    def record_question_dispositions(
        self, dispositions: Iterable[dict[str, Any]], revision: int,
    ) -> None:
        """Apply Host-reviewed ordinary judgments to persistent questions."""
        self._record_questions((), dispositions, revision)

    def refresh_question_answers(self, current: Callable[[str], bool]) -> None:
        for track in self._critical_unknowns.values():
            if track.disposition == "ANSWERED" and not (
                track.answer_basis_refs and all(current(ref) for ref in track.answer_basis_refs)
            ):
                track.disposition = "OPEN"
                track.disposition_reason = "ANSWER_BASIS_NO_LONGER_APPLICABLE"
                track.answer = None
                track.answer_basis_refs = ()

    def link_question(
        self, ref: str, revision: int, action: str,
    ) -> QuestionActionLink:
        track = self._critical_unknowns.get(ref)
        if track is None or track.disposition == "DROPPED" or track.superseded_by is not None:
            raise ContractViolation(f"INVALID_INVESTIGATION_QUESTION_REF: {ref}")
        return QuestionActionLink(
            action_ref=f"diagnosis:{self.case_id}:{revision}", question_id=track.question_id,
            question_ref=ref, revision=revision, action=action,
        )

    def record_question_result(self, result: QuestionInvestigationResult) -> None:
        track = self._critical_unknowns.get(result.link.question_ref)
        if track is not None and track.question_id == result.link.question_id:
            track.latest_investigation = result

    # ------------------------------------------------------------------ #
    def summary(
        self, *, current_answer_basis: Callable[[str], bool] | None = None,
    ) -> EpistemicStateSummary:
        questions = tuple(
            replace(
                track, disposition="OPEN", disposition_reason="ANSWER_BASIS_NO_LONGER_APPLICABLE",
                answer=None, answer_basis_refs=(),
            )
            if current_answer_basis is not None and track.disposition == "ANSWERED" and not (
                track.answer_basis_refs and all(current_answer_basis(ref) for ref in track.answer_basis_refs)
            ) else track
            for track in self._critical_unknowns.values()
        )
        # Represent each undirected rivalry once, without changing declaration history.
        rivals: dict[str, set[str]] = {ref: set() for ref in self._hypotheses}
        for ref, track in self._hypotheses.items():
            for other in track.current.alternative_to:
                if other in rivals and other != ref:
                    first, second = sorted((ref, other))
                    rivals[first].add(second)
        hypotheses = tuple(
            HypothesisStateSummary(
                ref=track.ref,
                assessment=track.current.assessment,
                rationale=track.current.rationale,
                investigation_priority=track.current.investigation_priority,
                mechanism=track.current.mechanism,
                evidence_refs=track.current.evidence_refs,
                span_refs=track.current.span_refs,
                basis_refs=track.current.basis_refs,
                interpretation_refs=track.current.interpretation_refs,
                fault_targets=track.current.fault_targets,
                explanation_status=(
                    "INCOMPLETE"
                    if track.current.explanation_status == "ADEQUATE" and any(
                        unknown.disposition == "OPEN" and track.ref in unknown.hypothesis_refs
                        for unknown in questions
                    )
                    else track.current.explanation_status
                ),
                unresolved_preconditions=track.current.unresolved_preconditions,
                necessary_unknown_refs=tuple(sorted({
                    ref for snapshot in track.history for ref in snapshot.necessary_unknown_refs
                })),
                most_specific_localization=track.current.most_specific_localization,
                alternative_to=tuple(sorted(rivals[track.ref])),
                evidence_assessment=track.current.evidence_assessment,
                supports=distinct_basis(track.current.supports),
                conflicts=distinct_basis(track.current.conflicts),
                audits=tuple(track.audits),
                first_revision=track.first_revision,
                last_revision=track.current.revision,
                revisions=tuple(snapshot.revision for snapshot in track.history),
            )
            for track in sorted(self._hypotheses.values(), key=lambda t: t.ref)
        )
        unknowns = tuple(
            CriticalUnknownStateSummary(
                ref=track.ref,
                question_id=track.question_id,
                questions=tuple(track.questions),
                question=track.question,
                hypothesis_refs=track.hypothesis_refs,
                investigation_value=track.investigation_value,
                target_objects=track.target_objects,
                disposition=track.disposition,
                disposition_reason=track.disposition_reason,
                answer=track.answer,
                answer_basis_refs=track.answer_basis_refs,
                latest_investigation=track.latest_investigation,
                supersedes_ref=track.supersedes_ref,
                superseded_by=track.superseded_by,
                first_revision=track.first_revision,
                last_revision=track.last_revision,
            )
            for track in sorted(questions, key=lambda t: t.ref)
        )
        return EpistemicStateSummary(
            hypotheses=hypotheses, critical_unknowns=unknowns
        )

    @property
    def unresolved_critical_unknowns(self) -> tuple[str, ...]:
        return tuple(sorted(
            ref for ref, track in self._critical_unknowns.items() if track.disposition == "OPEN"
        ))

    @property
    def hypothesis_refs(self) -> tuple[str, ...]:
        return tuple(sorted(self._hypotheses))
