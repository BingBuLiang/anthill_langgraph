"""Host-owned hypothesis and question state projected from committed diagnosis events.

Ordinary answers and drops are independent from formal verification resolutions.
Replay preserves accepted question identity, revisions, results, and dispositions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter

from anthill.contracts.context_pack import (
    CriticalUnknownResolution,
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

_CriticalUnknownStatus = Literal["OPEN", "BLOCKED", "RESOLVED", "SUPERSEDED", "STALE"]

_CU_OPEN: _CriticalUnknownStatus = "OPEN"
_CU_RESOLVED: _CriticalUnknownStatus = "RESOLVED"
# 因**能力缺口**（无 Checker / Checker 执行异常 / 需求规则缺失 / 语义不支持）
# 无法被验证的关键未知（SDO-P0.2 / 审计 R-01）。与 `OPEN` 的区别是"能不能靠
# 继续取证解决"：`OPEN` 能，`BLOCKED` 不能。
_CU_BLOCKED: _CriticalUnknownStatus = "BLOCKED"

# 升档/降档关键词集合（仅用于审计标注的方向分类，不做强弱打分）。
_UPGRADE_ASSESSMENTS = frozenset({"STRENGTHENED", "SUPPORTED"})
_DOWNGRADE_ASSESSMENTS = frozenset({"WEAKENED"})
_CONFLICT_BACKING_STATUSES = frozenset({"INSUFFICIENT", "CONTRADICTED"})


@dataclass(frozen=True, slots=True)
class HypothesisSnapshot:
    ref: str
    assessment: str
    rationale: str
    finding_refs: tuple[str, ...]
    fault_targets: tuple[str, ...]
    revision: int
    investigation_priority: str | None = None
    explanation_status: str | None = None
    supported_findings: tuple[str, ...] = ()
    conflicting_findings: tuple[str, ...] = ()
    unresolved_preconditions: tuple[str, ...] = ()
    most_specific_localization: str | None = None
    alternative_to: tuple[str, ...] = ()
    mechanism: str = ""
    necessary_unknown_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    knowledge_refs: tuple[str, ...] = ()
    interpretation_refs: tuple[str, ...] = ()
    evidence_assessment: EvidenceAssessment | None = None
    supports: tuple[HypothesisBasis, ...] = ()
    conflicts: tuple[HypothesisBasis, ...] = ()


def project_hypothesis_basis(
    row: HypothesisStateSummary, is_current: Callable[[str], bool],
) -> HypothesisStateSummary:
    """Attenuate the current view while keeping accepted revisions intact."""
    ref_fields = ("finding_refs", "supported_findings", "conflicting_findings", "evidence_refs", "span_refs")
    refs = {ref for field in ref_fields for ref in getattr(row, field)}
    refs.update(ref for basis in (*row.supports, *row.conflicts) for ref in basis.basis_ids)
    current = {ref for ref in refs if is_current(ref)}
    lost = refs - current
    if not lost:
        return row
    update = {
        field: tuple(ref for ref in getattr(row, field) if ref in current)
        for field in ref_fields
    }
    for direction in ("supports", "conflicts"):
        update[direction] = tuple(
            basis.model_copy(update={"basis_ids": tuple(ref for ref in basis.basis_ids if ref in current)})
            for basis in getattr(row, direction)
        )
    if row.evidence_assessment in {"SUPPORTED", "REFUTED", "PROVISIONAL"}:
        update["evidence_assessment"] = None
        update["unavailable_assessment_basis"] = tuple(sorted(lost))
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
    relation_to_hypothesis: str
    unresolved_preconditions: tuple[str, ...]
    revision: int
    dependency_revisions: tuple[tuple[str, int], ...] = ()
    evidence_refs: tuple[str, ...] = ()


_INTERPRETATION = TypeAdapter(CandidateInterpretationSnapshot)


def interpretation_json(snapshot: CandidateInterpretationSnapshot) -> dict[str, Any]:
    return _INTERPRETATION.dump_python(snapshot, mode="json")


@dataclass(frozen=True, slots=True)
class _AssessmentAudit:
    revision: int
    previous_assessment: str | None
    assessment: str
    finding_delta: tuple[str, ...]
    supported_findings: tuple[str, ...]
    conflicting_findings: tuple[str, ...]
    explanation_status: str | None
    mechanism_changed: bool
    note: str


def _audit_note(
    *,
    previous: HypothesisSnapshot | None,
    assessment: str,
    finding_delta: tuple[str, ...],
    conflicting_findings: tuple[str, ...],
    explanation_status: str | None,
) -> str:
    """对一次已受理的档位变更给出**不读语义**的确定性标注（§5.4）。"""
    if previous is None:
        return "FIRST_DECLARATION"
    if previous.assessment == assessment:
        return "STANDING_HELD_REVISED"
    if assessment in _DOWNGRADE_ASSESSMENTS:
        if conflicting_findings:
            return "DOWNGRADE_CONFLICT_BACKED"
        if explanation_status == "CONTRADICTED":
            return "DOWNGRADE_CONTRADICTED_BACKED"
        if explanation_status == "INSUFFICIENT":
            return "DOWNGRADE_INSUFFICIENT_BACKED"
        return "DOWNGRADE_WITHOUT_CONFLICT_BACKING"
    if assessment in _UPGRADE_ASSESSMENTS:
        if finding_delta:
            return "PROMOTION_FRESH_EVIDENCE"
        return "PROMOTION_WITHOUT_FRESH_EVIDENCE"
    return "ASSESSMENT_CHANGED"


@dataclass(slots=True)
class _HypothesisTrack:
    ref: str
    first_revision: int
    history: list[HypothesisSnapshot] = field(default_factory=list)
    audits: list[_AssessmentAudit] = field(default_factory=list)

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
    legacy_operation: str | None = None
    investigation_value: str | None = None
    target_objects: tuple[str, ...] = ()
    disposition: Literal["OPEN", "ANSWERED", "DROPPED"] = "OPEN"
    disposition_reason: str | None = None
    answer: str | None = None
    answer_basis_refs: tuple[str, ...] = ()
    latest_investigation: QuestionInvestigationResult | None = None
    status: _CriticalUnknownStatus = _CU_OPEN
    blocked_reason: str | None = None
    supersedes_ref: str | None = None
    superseded_by: str | None = None
    resolutions: list[CriticalUnknownResolution] = field(default_factory=list)

    @property
    def question(self) -> str:
        return self.questions[-1]


class EpistemicState:
    """宿主侧、确定性的假设/关键未知跨轮累加器（纯内存，无 I/O）。"""

    def __init__(self, *, case_id: str) -> None:
        self.case_id = case_id
        self._hypotheses: dict[str, _HypothesisTrack] = {}
        self._critical_unknowns: dict[str, _CriticalUnknownTrack] = {}
        self._interpretations: dict[str, CandidateInterpretationSnapshot] = {}
        self.interpretation_history: dict[tuple[str, int], CandidateInterpretationSnapshot] = {}

    @property
    def interpretation_refs(self) -> frozenset[str]:
        return frozenset(self._interpretations)

    def interpretation_is_current(self, ref: str, revision: int) -> bool:
        pending = [(ref, revision)]
        visited = set()
        while pending:
            identity = pending.pop()
            if identity in visited:
                continue
            visited.add(identity)
            row = self._interpretations.get(identity[0])
            if (
                row is None or row.revision != identity[1]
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
            }
            for item in self._interpretations.values()
        )

    # ------------------------------------------------------------------ #
    # 写入：来自受理的 DiagnosisTurn（唯一声明入口）
    # ------------------------------------------------------------------ #

    def record_turn(self, turn: Any, *, revision: int, legacy_questions: bool = False) -> None:
        """受理一轮 `DiagnosisTurn`：upsert 假设快照与关键未知生命周期。

        `turn` 只用到 `.hypotheses`（ref/assessment/rationale/finding_refs/
        fault_targets）与 `.critical_unknowns`（ref/question/hypothesis_refs/
        observation_operation），与 supervisor 契约保持解耦；接受已受理 turn
        的对象或其在 trace 里的 JSON 形态（`Mapping`），便于离线回放。
        """
        if isinstance(turn, dict):
            hypotheses = turn.get("hypotheses", ())
            unknowns = turn.get("critical_unknowns", ())
            interps = turn.get("candidate_interpretations", ())
            dispositions = turn.get("question_dispositions", ())
        else:
            hypotheses = turn.hypotheses
            unknowns = turn.critical_unknowns
            interps = getattr(turn, "candidate_interpretations", ())
            dispositions = getattr(turn, "question_dispositions", ())
        self._record_questions(unknowns, dispositions, revision, legacy=legacy_questions)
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
                    relation_to_hypothesis=str(interp.get("relation_to_hypothesis") or "INDICATES"),
                    unresolved_preconditions=tuple(interp.get("unresolved_preconditions", ())),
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
                    revision=revision,
                )
            if iref in declared and declared[iref] != snap:
                raise ContractViolation(f"Conflicting declarations of interpretation: {iref}")
            declared[iref] = snap
        available = self._interpretations | declared
        for ref, snapshot in declared.items():
            snapshot = replace(snapshot, dependency_revisions=tuple(
                (parent, available[parent].revision)
                for parent in snapshot.depends_on_interpretations if parent in available
            ))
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
                finding_refs = tuple(hypothesis.get("finding_refs", ()))
                fault_targets = tuple(hypothesis.get("fault_targets", ()))
            else:
                ref = hypothesis.ref
                assessment = hypothesis.assessment
                rationale = hypothesis.rationale
                mechanism = getattr(hypothesis, "mechanism", "")
                necessary_refs = tuple(getattr(hypothesis, "necessary_unknown_refs", ()))
                finding_refs = tuple(hypothesis.finding_refs)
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
            supported_findings = (
                tuple(hypothesis.get("supported_findings", ()))
                if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "supported_findings", ()))
            )
            conflicting_findings = (
                tuple(hypothesis.get("conflicting_findings", ()))
                if isinstance(hypothesis, dict)
                else tuple(getattr(hypothesis, "conflicting_findings", ()))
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
            evidence_assessment = (
                hypothesis.get("evidence_assessment")
                if isinstance(hypothesis, dict)
                else getattr(hypothesis, "evidence_assessment", None)
            )
            track = self._hypotheses.get(ref)
            previous = track.current if track is not None else None
            changed = previous is None or (
                previous.assessment != assessment
                or previous.rationale != rationale
                or previous.investigation_priority != investigation_priority
                or previous.mechanism != mechanism
                or previous.necessary_unknown_refs != necessary_refs
                or previous.finding_refs != finding_refs
                or previous.evidence_refs != evidence_refs
                or previous.span_refs != span_refs
                or previous.knowledge_refs != knowledge_refs
                or previous.interpretation_refs != interpretation_refs
                or previous.fault_targets != fault_targets
                or previous.explanation_status != explanation_status
                or previous.supported_findings != supported_findings
                or previous.conflicting_findings != conflicting_findings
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
                snapshot = HypothesisSnapshot(
                    ref=ref,
                    assessment=assessment,
                    rationale=rationale,
                    investigation_priority=investigation_priority,
                    mechanism=mechanism,
                    necessary_unknown_refs=necessary_refs,
                    finding_refs=finding_refs,
                    evidence_refs=evidence_refs,
                    span_refs=span_refs,
                    knowledge_refs=knowledge_refs,
                    interpretation_refs=interpretation_refs,
                    fault_targets=fault_targets,
                    explanation_status=explanation_status,
                    supported_findings=supported_findings,
                    conflicting_findings=conflicting_findings,
                    unresolved_preconditions=unresolved_preconditions,
                    most_specific_localization=most_specific_localization,
                    alternative_to=alternative_to,
                    evidence_assessment=evidence_assessment,
                    supports=supports,
                    conflicts=conflicts,
                    revision=revision,
                )
                track.history.append(snapshot)
                # L4-P2：已受理档位变更的确定性审计（不读语义，纯粹对比快照）。
                track.audits.append(
                    _AssessmentAudit(
                        revision=revision,
                        previous_assessment=previous.assessment if previous else None,
                        assessment=assessment,
                        finding_delta=tuple(
                            sorted(set(finding_refs) - set(previous.finding_refs))
                            if previous is not None
                            else tuple(sorted(set(finding_refs)))
                        ),
                        supported_findings=supported_findings,
                        conflicting_findings=conflicting_findings,
                        explanation_status=explanation_status,
                        mechanism_changed=previous is not None and previous.mechanism != mechanism,
                        note=_audit_note(
                            previous=previous,
                            assessment=assessment,
                            finding_delta=(
                                tuple(sorted(set(finding_refs) - set(previous.finding_refs)))
                                if previous is not None
                                else ()
                            ),
                            conflicting_findings=conflicting_findings,
                            explanation_status=explanation_status,
                        ),
                    )
                )
    def _record_questions(
        self, unknowns: Iterable[Any], dispositions: Iterable[Any], revision: int,
        *, legacy: bool,
    ) -> None:
        pending: dict[str, _CriticalUnknownTrack] = {}
        for unknown in unknowns:
            if isinstance(unknown, dict):
                ref = unknown["ref"]
                question = unknown["question"]
                refs = tuple(unknown.get("hypothesis_refs", ()))
                operation = unknown.get("observation_operation") if legacy else None
                value = unknown.get("investigation_value")
                objects = tuple(unknown.get("target_objects", ()))
                reason = unknown.get("revision_reason") if legacy else None
                supersedes_ref = unknown.get("supersedes_ref") if not legacy else None
            else:
                ref = unknown.ref
                question = unknown.question
                refs = tuple(unknown.hypothesis_refs)
                operation = getattr(unknown, "observation_operation", None) if legacy else None
                value = getattr(unknown, "investigation_value", None)
                objects = tuple(getattr(unknown, "target_objects", ()))
                reason = getattr(unknown, "revision_reason", None) if legacy else None
                supersedes_ref = getattr(unknown, "supersedes_ref", None) if not legacy else None
            track = self._critical_unknowns.get(ref)
            if track is None:
                if reason:
                    raise ContractViolation(f"QUESTION_REVISION_UNKNOWN_REF: {ref}")
                if supersedes_ref is not None:
                    prior_track = pending.get(supersedes_ref) or self._critical_unknowns.get(
                        supersedes_ref
                    )
                    if prior_track is None or supersedes_ref == ref:
                        raise ContractViolation(
                            f"INVALID_SUPERSEDES_QUESTION_REF: {supersedes_ref}"
                        )
                    pending[supersedes_ref] = replace(
                        prior_track,
                        status="SUPERSEDED" if prior_track.status != _CU_RESOLVED else prior_track.status,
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
                    legacy_operation=operation,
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
                or (legacy and track.legacy_operation != operation)
            )
            if not legacy:
                if reformulated:
                    raise ContractViolation(
                        f"QUESTION_REF_IMMUTABLE: {ref}; create a new question ref "
                        f"(with optional supersedes_ref={ref!r}) when changing question semantics, "
                        "or use question_dispositions to answer/drop/keep it open"
                    )
                if value and not track.investigation_value:
                    pending[ref] = replace(track, investigation_value=value)
                continue
            if reformulated:
                pending[ref] = replace(
                    track, questions=[*track.questions, question], hypothesis_refs=refs,
                    investigation_value=value or track.investigation_value,
                    legacy_operation=operation if legacy else track.legacy_operation,
                    last_revision=revision, status=_CU_OPEN, blocked_reason=None,
                    disposition="OPEN", disposition_reason=None,
                    answer=None, answer_basis_refs=(),
                    latest_investigation=None,
                )
            elif legacy:
                pending[ref] = replace(
                    track, last_revision=revision,
                    status=_CU_OPEN if track.status in {_CU_RESOLVED, _CU_BLOCKED} else track.status,
                    blocked_reason=None,
                )
        seen: set[str] = set()
        for item in dispositions:
            data = item if isinstance(item, dict) else item.model_dump()
            ref = data["question_ref"]
            track = pending.get(ref) or self._critical_unknowns.get(ref)
            if track is None or ref in seen:
                raise ContractViolation(f"INVALID_QUESTION_DISPOSITION_REF: {ref}")
            seen.add(ref)
            if data["outcome"] in {"ANSWERED", "OPEN", "DROPPED"}:
                pending[ref] = replace(
                    track, disposition=data["outcome"], disposition_reason=data["reason"],
                    answer=data.get("answer") if data["outcome"] == "ANSWERED" else None,
                    answer_basis_refs=tuple(data.get("basis_refs", ()))
                    if data["outcome"] == "ANSWERED" else (),
                    last_revision=revision,
                )
        self._critical_unknowns.update(pending)

    def record_question_dispositions(
        self, dispositions: Iterable[dict[str, Any]], revision: int,
    ) -> None:
        """Apply Host-reviewed ordinary judgments without modifying formal status."""
        self._record_questions((), dispositions, revision, legacy=False)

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
    # Formal transitions from committed verification
    # ------------------------------------------------------------------ #

    def record_resolution(
        self, *, cu_refs: Iterable[str], finding_refs: Iterable[str], revision: int
    ) -> None:
        """一条 Goal 返回终结 Finding 且引用了这些 CU → 判定 `RESOLVED`。

        只作用于**已声明**的关键未知；未声明的 ref 静默跳过。
        `RESOLVED` 覆盖任何既有状态（含 `BLOCKED`）：已经拿到确定性回答的问题，
        不能因为更早一轮的能力缺口而继续显示为阻塞。
        """
        resolved = tuple(sorted(set(finding_refs)))
        for ref in cu_refs:
            track = self._critical_unknowns.get(ref)
            if track is None:
                continue
            track.status = _CU_RESOLVED
            track.blocked_reason = None
            track.last_revision = revision
            track.resolutions.append(
                CriticalUnknownResolution(
                    revision=revision,
                    question=track.question,
                    finding_refs=resolved,
                )
            )

    def record_capability_block(
        self, *, cu_refs: Iterable[str], reason: str, revision: int
    ) -> None:
        r"""把因**能力缺口**无法验证的关键未知标记为 `BLOCKED`（SDO-P0.2 / R-01）。

        `OPEN` 与 `BLOCKED` 的区别不是"严重程度"，而是**能否通过继续取证解决**：

        - `OPEN`：还缺证据，再查一次有机会解决；
        - `BLOCKED`：本平台在结构上无法验证该命题（没有对应的确定性 Checker、
          Checker 执行异常、需求规则缺失、语义不支持）。

        混同两者的后果是双向的：对 Agent，"没有 Checker"读起来像"证据不足"，
        于是反复发起注定失败的查询；对结案准入，"阻塞"读起来像"还在进行中"，
        于是未决原因被悄悄抹平。

        **三条边界**（与 `record_resolution` 对称）：

        1. 只作用于**已声明**的 CU；未声明的 ref 静默跳过（不凭空造未知）。
        2. **不降级已解决的决议**：`RESOLVED` 的 CU 保持 `RESOLVED`——已经拿到的
           确定性回答，不因后续某次能力缺口而失效（那是失效传播的职责，不是这里）。
        3. **只改状态与理由**：不删除 `questions` / `resolutions` 历史，不触碰
           Ledger、Finding 或任何证据引用——这是纯内存的观察状态投影。
        """
        for ref in cu_refs:
            track = self._critical_unknowns.get(ref)
            if track is None or track.status == _CU_RESOLVED:
                continue
            track.status = _CU_BLOCKED
            track.blocked_reason = reason
            track.last_revision = revision

    # ------------------------------------------------------------------ #
    # 读取：持久状态投影（无模型自述）
    # ------------------------------------------------------------------ #

    def refresh_resolutions(self, current_finding_refs: frozenset[str]) -> None:
        """Keep resolution history and reopen a current unsupported resolution."""
        for track in self._critical_unknowns.values():
            if track.status == _CU_RESOLVED and track.resolutions:
                refs = track.resolutions[-1].finding_refs
                if not refs or not set(refs) <= current_finding_refs:
                    track.status = "STALE"

    def summary(self) -> EpistemicStateSummary:
        hypotheses = tuple(
            HypothesisStateSummary(
                ref=track.ref,
                assessment=track.current.assessment,
                rationale=track.current.rationale,
                investigation_priority=track.current.investigation_priority,
                mechanism=track.current.mechanism,
                finding_refs=track.current.finding_refs,
                evidence_refs=track.current.evidence_refs,
                span_refs=track.current.span_refs,
                fault_targets=track.current.fault_targets,
                explanation_status=(
                    "INCOMPLETE"
                    if track.current.explanation_status == "ADEQUATE" and any(
                        unknown.status == _CU_OPEN
                        and track.ref in unknown.hypothesis_refs
                        and (
                            unknown.disposition == "OPEN"
                            or any(unknown.ref in snapshot.necessary_unknown_refs for snapshot in track.history)
                        )
                        for unknown in self._critical_unknowns.values()
                    )
                    else track.current.explanation_status
                ),
                supported_findings=track.current.supported_findings,
                conflicting_findings=track.current.conflicting_findings,
                unresolved_preconditions=track.current.unresolved_preconditions,
                necessary_unknown_refs=tuple(sorted({
                    ref for snapshot in track.history for ref in snapshot.necessary_unknown_refs
                })),
                most_specific_localization=track.current.most_specific_localization,
                alternative_to=track.current.alternative_to,
                evidence_assessment=track.current.evidence_assessment,
                supports=track.current.supports,
                conflicts=track.current.conflicts,
                audits=tuple(
                    HypothesisAssessmentAudit(
                        revision=audit.revision,
                        previous_assessment=audit.previous_assessment,
                        assessment=audit.assessment,
                        finding_delta=audit.finding_delta,
                        supported_findings=audit.supported_findings,
                        conflicting_findings=audit.conflicting_findings,
                        explanation_status=audit.explanation_status,
                        mechanism_changed=audit.mechanism_changed,
                        note=audit.note,
                    )
                    for audit in track.audits
                ),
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
                status=track.status,
                blocked_reason=track.blocked_reason,
                supersedes_ref=track.supersedes_ref,
                superseded_by=track.superseded_by,
                first_revision=track.first_revision,
                last_revision=track.last_revision,
                resolutions=tuple(track.resolutions),
            )
            for track in sorted(
                self._critical_unknowns.values(), key=lambda t: t.ref
            )
        )
        return EpistemicStateSummary(
            hypotheses=hypotheses, critical_unknowns=unknowns
        )

    @property
    def unresolved_critical_unknowns(self) -> tuple[str, ...]:
        r"""当前**尚未获得确定性回答**的关键未知 ref（供 L4 收口/审计消费）。

        判据是"非 `RESOLVED`"，不是"等于 `OPEN`"：`BLOCKED` 同样是未决。
        若把 `BLOCKED` 排除在这份清单外，就等于让"能力缺口"在收口时**消失**，
        结案准入会把一个结构上无法验证的问题当成"已经没什么未决的了"
        ——这正是认识隔离要防的那种静默升级（SDO-P0.2 / R-01）。
        """
        return tuple(
            sorted(
                ref
                for ref, track in self._critical_unknowns.items()
                if track.status != _CU_RESOLVED
            )
        )

    @property
    def hypothesis_refs(self) -> tuple[str, ...]:
        return tuple(sorted(self._hypotheses))
