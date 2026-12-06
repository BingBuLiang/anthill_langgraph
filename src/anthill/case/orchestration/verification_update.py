"""Stage one assignment's epistemic update before making any record visible."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from json import dumps
from typing import NoReturn

from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence_access import EvidenceQuote
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    PremiseConflict,
    SubmitVerificationUpdate,
    VerificationArgument,
    VerificationAssignment,
    VerificationClaim,
    VerificationCognitionRecord,
    VerificationCondition,
    VerificationJudgment,
)


@dataclass(frozen=True)
class Grounding:
    ref: str
    evidence: tuple[str, ...] = ()
    spans: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    observations: tuple[str, ...] = ()
    objects: tuple[str, ...] = ()
    absence_domains: tuple[str, ...] = ()
    comparison_objects: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationUpdate:
    assessments: tuple[AssessmentRecord, ...]
    cognition: tuple[VerificationCognitionRecord, ...]
    aliases: dict[str, str]


def _identity(prefix: str, *parts: object) -> str:
    encoded = dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return prefix + ":" + sha256(encoded).hexdigest()


def _unique(values):
    return tuple(dict.fromkeys(values))


def _merge(ref: str, rows: tuple[Grounding, ...]) -> Grounding:
    return Grounding(
        ref,
        *(_unique(value for row in rows for value in getattr(row, field))
          for field in (
              "evidence", "spans", "findings", "observations", "objects",
              "absence_domains", "comparison_objects",
          )),
    )


def stage_verification_update(
    assignment: VerificationAssignment,
    action: SubmitVerificationUpdate,
    history: tuple[AssessmentRecord, ...],
    cognition: tuple[VerificationCognitionRecord, ...],
    now: datetime,
    ground: Callable[[str | EvidenceQuote, str], Grounding],
    conflict_revision: Callable[[str], int | None],
    reported_symptoms: tuple[str, ...] = (),
    claim_subject: Callable[[str], tuple[str, int] | None] = lambda _: None,
    reviewable_conflicts: dict[str, AssessmentRecord] | None = None,
    recheck_evidence: Callable[[str, str], None] | None = None,
) -> VerificationUpdate:
    goal = assignment.goal
    owner = assignment.assignment_ref
    current_cognition = {row.ref: row for row in cognition if not row.withdrawn}
    for row in cognition:
        if row.supersedes:
            current_cognition.pop(row.supersedes, None)
    subjects = {row.premise_id: row for row in history}
    current_assessments = {row.assessment_id: row for row in subjects.values()
                           if row.argument and not row.withdrawn}
    records = list(cognition)
    assessments = list(history)
    aliases: dict[str, str] = {}
    pending: dict[
        str, tuple[str, VerificationCondition | VerificationClaim | VerificationJudgment]
    ] = {}
    staged_direct = False

    def reject(code: str, path: str, guidance: str = "") -> NoReturn:
        detail = f"{path}: {guidance}" if guidance else path
        raise ContractViolation(f"{code}: {detail}")

    for field in ("conditions", "claims", "assessments", "leads"):
        for index, item in enumerate(getattr(action, field)):
            path = f"{field}[{index}]"
            key = item.ref or path
            if key in pending:
                reject("DUPLICATE_VERIFICATION_REF", path + ".ref")
            pending[key] = path, item

    visiting: set[str] = set()

    def resolve(ref: str, path: str) -> str:
        if ref.startswith("local:"):
            if ref not in pending:
                reject("UNKNOWN_LOCAL_VERIFICATION_REF", path,
                       "Use a local: alias declared in this update or a current committed ID.")
            return stage(ref)
        return ref

    def active_assessment(ref: str, path: str) -> AssessmentRecord:
        row = current_assessments.get(ref)
        if row is None:
            raise ContractViolation(f"ASSESSMENT_OUTSIDE_ASSIGNMENT_OR_STALE: {path}")
        return row

    def include_evidence(result: Grounding, refs: tuple[str, ...], path: str) -> Grounding:
        # An exact quote names a span. Keep its explicitly cited Evidence dependency
        # when a later judgment reuses the committed claim or assessment.
        for evidence in refs:
            if evidence not in result.evidence and recheck_evidence is not None:
                recheck_evidence(evidence, path)
        return _merge(result.ref, (result, Grounding(result.ref, evidence=refs)))

    def grounds(ref: str, path: str, lineage: frozenset[str] = frozenset()) -> Grounding:
        if ref in lineage or len(lineage) >= 32:
            reject("INVALID_VERIFICATION_LINEAGE", path)
        if row := current_cognition.get(ref):
            if row.kind != "claim":
                reject("NON_MATERIAL_VERIFICATION_REF", path)
            normalized = _merge(
                ref, tuple(grounds(item, path, lineage | {ref}) for item in row.basis_refs),
            )
            cited_evidence = tuple(item for item in row.field_basis_refs if item.startswith("ev:"))
            normalized = include_evidence(normalized, cited_evidence, path)
            return Grounding(
                ref, normalized.evidence, normalized.spans, normalized.findings,
                normalized.observations, row.target_objects or normalized.objects,
                normalized.absence_domains,
                row.target_objects if len(row.target_objects) == 1 else (),
            )
        if row := current_assessments.get(ref):
            assert row.argument is not None
            if row.proposal.assessment == "UNDETERMINED":
                reject("ASSESSMENT_NOT_DIRECTIONAL", path)
            # Traverse immutable, previously staged refs and recheck every source.
            basis = tuple(grounds(item, path, lineage | {ref}) for item in row.argument.basis_refs)
            return include_evidence(_merge(ref, basis), row.proposal.evidence_refs, path)
        return ground(ref, path)

    def material(
        refs: tuple[str | EvidenceQuote, ...], path: str
    ) -> tuple[tuple[str, ...], Grounding]:
        rows = tuple(
            ground(ref, f"{path}[{i}]") if isinstance(ref, EvidenceQuote)
            else grounds(resolve(ref, f"{path}[{i}]"), f"{path}[{i}]") for i, ref in enumerate(refs)
        )
        if len({row.ref for row in rows}) != len(rows):
            reject("DUPLICATE_VERIFICATION_BASIS", path)
        return tuple(row.ref for row in rows), _merge("", rows)

    def stage_assessment(item: VerificationJudgment, path: str) -> str:
        nonlocal staged_direct
        direct = item.subject is None
        if direct and staged_direct:
            reject("DUPLICATE_CURRENT_GOAL_ASSESSMENT", path,
                   "Submit one judgment of the assigned goal per update.")
        staged_direct |= direct
        subject = (
            goal.subject_ref if item.subject is None else resolve(item.subject, path + ".subject")
        )
        subject_record = current_cognition.get(subject)
        external_subject = claim_subject(subject)
        if not (direct or
                subject_record and subject_record.kind in {"condition", "claim"} or external_subject):
            reject("INVALID_VERIFICATION_SUBJECT", path + ".subject",
                   "Omit subject for the assigned goal. For a local judgment use a current "
                   "Condition or Claim alias or ID, or a delivered candidate interpretation ID.")
        basis, field = material(item.basis_refs, path + ".basis_refs")
        if item.judgment != "UNDETERMINED" and not field.observations:
            reject("ASSESSMENT_REQUIRES_FIELD_EVIDENCE", path + ".basis_refs")
        if item.absence_domain is not None and item.absence_domain not in field.absence_domains:
            reject("ASSESSMENT_ABSENCE_NOT_COVERED", path + ".absence_domain")
        if direct and len(goal.object_refs) > 1 and item.judgment != "UNDETERMINED":
            if not set(goal.object_refs) <= set(field.comparison_objects):
                reject("COMPARISON_PARTICIPANTS_NOT_GROUNDED", path + ".basis_refs",
                       "Ground every goal.object_refs participant with structured evidence or a "
                       "grounded claim naming that participant as its sole target.")
        conflict = item.premise_conflict
        disputed_revision = None
        if conflict is not None:
            disputed_revision = conflict_revision(conflict.invalidated_ref)
            if item.judgment != "REFUTED" or disputed_revision is None:
                reject("INVALID_PREMISE_CONFLICT", path + ".premise_conflict")
            counterbasis, counter = material(
                conflict.conflict_evidence_refs, path + ".premise_conflict.conflict_evidence_refs",
            )
            if not counter.observations or not set(counterbasis) <= set(basis):
                reject("PREMISE_CONFLICT_REQUIRES_REFUTING_BASIS", path + ".premise_conflict")
            conflict = PremiseConflict(
                invalidated_ref=conflict.invalidated_ref, conflict_evidence_refs=counterbasis
            )
        coverage = "FULL_MECHANISM" if direct and goal.mechanism_subject else "PREMISE_ONLY"
        observed = frozenset(field.observations)
        review_refs = item.reviewed_conflict_refs
        if review_refs and (item.judgment != "SUPPORTED" or len(review_refs) != len(set(review_refs))):
            reject("INVALID_CONFLICT_REVIEW", path + ".reviewed_conflict_refs")
        for ref in review_refs:
            disputed = (reviewable_conflicts or {}).get(ref)
            previous_argument = disputed.argument if disputed else None
            if (
                not disputed or disputed.assignment_ref == owner or not previous_argument
                or not previous_argument.premise_conflict
                or previous_argument.premise_conflict.invalidated_ref != subject
                or previous_argument.conflict_revision != conflict_revision(subject)
                or not observed.difference(previous_argument.observation_refs)
            ):
                reject("INVALID_CONFLICT_REVIEW", path + ".reviewed_conflict_refs")
        effect = None
        if item.claims_causal_effect:
            if (
                coverage != "FULL_MECHANISM" or item.judgment != "SUPPORTED"
                or goal.causal_scope != "ACTUAL_FAULT_CONTRIBUTION"
            ):
                reject("INVALID_VERIFICATION_CAUSAL_EFFECT", path + ".claims_causal_effect",
                       "Declare a symptom effect only for a supported full mechanism about "
                       "actual fault contribution. Otherwise omit this field.")
            if len(reported_symptoms) == 1 and not item.target_symptom_indices:
                effect = reported_symptoms[0]
            elif (
                len(reported_symptoms) > 1
                and len(item.target_symptom_indices) == 1
                and item.target_symptom_indices[0] < len(reported_symptoms)
            ):
                effect = reported_symptoms[item.target_symptom_indices[0]]
            else:
                reject("VERIFICATION_SYMPTOM_SELECTION_REQUIRED", path + ".target_symptom_indices",
                       "Select one displayed symptom index when several symptoms are listed.")
        elif item.target_symptom_indices:
            reject("UNCLAIMED_VERIFICATION_EFFECT", path + ".target_symptom_indices")
        argument = VerificationArgument(
            subject_ref=subject, coverage=coverage, basis_refs=basis,
            subject_revision=external_subject[1] if external_subject else None,
            mechanism_revision=goal.mechanism_revision if coverage == "FULL_MECHANISM" else None,
            observation_refs=tuple(sorted(set(field.observations))), premise_conflict=conflict,
            conflict_revision=disputed_revision,
            reviewed_conflict_refs=review_refs,
            causal_effect_ref=effect,
        )
        statement = goal.proposition if direct else goal.question
        if subject_record:
            statement = subject_record.statement
        if external_subject:
            statement = external_subject[0]
        proposal = AssessmentPremise(
            statement=statement,
            assessment=item.judgment, explanation=item.rationale, absence_domain=item.absence_domain,
            conclusion_scope=goal.assessment_scope, causal_scope=goal.causal_scope if direct else None,
            evidence_refs=field.evidence, span_refs=field.spans, finding_refs=field.findings,
        )
        premise = _identity("premise", owner, subject)
        prior = subjects.get(premise)
        if prior and not prior.withdrawn and prior.argument == argument and prior.proposal == proposal:
            if item.supersedes not in {None, prior.assessment_id, prior.previous_assessment_ref}:
                reject("INVALID_ASSESSMENT_REVISION", path + ".supersedes")
            return prior.assessment_id
        if item.supersedes is not None and (
            not prior or prior.withdrawn or item.supersedes != prior.assessment_id
        ):
            reject("INVALID_ASSESSMENT_REVISION", path + ".supersedes")
        if not direct and prior and not prior.withdrawn and item.supersedes is None:
            reject("ASSESSMENT_REVISION_REQUIRED", path + ".supersedes")
        previous = prior.assessment_id if prior else None
        identity = _identity("assess", owner, argument.model_dump(mode="json"),
                             proposal.model_dump(mode="json"), previous)
        row = AssessmentRecord(
            assessment_id=identity, case_id=goal.case_id, goal_id=goal.goal_id,
            assignment_ref=owner, producer_ref=owner, case_revision=goal.diagnosis_revision,
            scope_revision=assignment.granted_scope.revision, admitted_at=now,
            premise_id=premise, plan_revision=len(assessments) + 1,
            previous_assessment_ref=previous, direct_goal_answer=direct,
            proposal=proposal, argument=argument, grounding_span_refs=field.spans,
        )
        if previous:
            current_assessments.pop(previous, None)
        current_assessments[identity] = subjects[premise] = row
        assessments.append(row)
        return identity

    def stage(ref: str) -> str:
        if ref in aliases:
            return aliases[ref]
        path, item = pending[ref]
        if ref in visiting:
            reject("CYCLIC_VERIFICATION_UPDATE", path)
        visiting.add(ref)
        if isinstance(item, VerificationJudgment):
            identity = stage_assessment(item, path)
        else:
            kind = path.split("[", 1)[0].removesuffix("s")
            basis, field = material(getattr(item, "basis_refs", ()), path + ".basis_refs")
            objects = item.target_objects
            if len(set(objects)) != len(objects):
                reject("DUPLICATE_VERIFICATION_OBJECT", path + ".target_objects")
            allowed_objects = set(goal.object_refs) | assignment.granted_scope.devices
            if not set(objects) <= allowed_objects | set(field.objects):
                reject("VERIFICATION_OBJECT_OUTSIDE_ASSIGNMENT", path + ".target_objects",
                       "Use an exact assigned device or object ID, or an object ID grounded by the "
                       "basis. Omit target_objects when no narrower object needs to be named.")
            if kind == "claim" and (not field.observations or not set(objects) <= set(field.objects)):
                reject("CLAIM_OBJECT_NOT_GROUNDED", path + ".basis_refs")
            critique = getattr(item, "goal_critique", None)
            if critique == "GOAL_PREMISE_INVALID" and not any(
                (assessment := current_assessments.get(resolve(ref, path))) is not None
                and assessment.proposal.assessment == "REFUTED"
                for ref in basis
            ):
                reject("GOAL_CRITIQUE_REQUIRES_REFUTED_PREMISE", path + ".basis_refs")
            field_refs = _unique((*field.evidence, *field.spans, *field.findings))
            payload = {
                "assignment_ref": owner, "kind": kind, "statement": item.statement,
                "target_objects": objects, "basis_refs": basis, "field_basis_refs": field_refs,
                "observation_refs": tuple(sorted(set(field.observations))),
                "role": getattr(item, "role", None), "goal_critique": critique,
                "supersedes": item.supersedes,
            }
            identity = _identity(kind, payload)
            if identity not in current_cognition:
                if item.supersedes:
                    prior = current_cognition.get(item.supersedes)
                    if prior is None or prior.kind != kind:
                        reject("INVALID_VERIFICATION_REVISION", path + ".supersedes")
                    del current_cognition[item.supersedes]
                if any(row.ref == identity for row in records):
                    reject("VERIFICATION_REVISION_REQUIRED", path + ".supersedes")
                row = VerificationCognitionRecord(ref=identity, **payload)
                records.append(row)
                current_cognition[identity] = row
        visiting.remove(ref)
        if ref.startswith("local:"):
            aliases[ref] = identity
        return identity

    for ref in pending:
        stage(ref)

    for index, ref in enumerate(action.retract_refs):
        path = f"retract_refs[{index}]"
        if row := current_cognition.pop(ref, None):
            records.append(row.model_copy(update={
                "ref": _identity(row.kind, owner, ref, "withdrawn"),
                "withdrawn": True, "supersedes": ref,
            }))
        elif not any(row.withdrawn and row.supersedes == ref for row in records):
            if any(row.withdrawn and row.previous_assessment_ref == ref for row in assessments):
                continue
            row = active_assessment(ref, path)
            assessments.append(row.model_copy(update={
                "assessment_id": _identity("assess", owner, ref, "withdrawn"),
                "withdrawn": True, "previous_assessment_ref": ref,
                "plan_revision": len(assessments) + 1, "admitted_at": now,
            }))
            del current_assessments[ref]

    superseded_assessments = {row.assessment_id for row in assessments} - current_assessments.keys()
    for row in assessments[len(history):]:
        if row.withdrawn:
            continue
        assert row.argument is not None
        for ref in (row.argument.subject_ref, *row.argument.basis_refs):
            if ref.startswith(("condition:", "claim:")) and ref not in current_cognition:
                reject("VERIFICATION_DEPENDENCY_SUPERSEDED", "assessments")
            if ref in superseded_assessments:
                reject("VERIFICATION_DEPENDENCY_SUPERSEDED", "assessments")
    return VerificationUpdate(tuple(assessments), tuple(records), aliases)
