"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from pydantic import JsonValue

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.epistemic_state import (
    HypothesisSnapshot,
)
from anthill.case.policies.fault_targets import (
    ensure_hypothesis_fault_targets,
    excluded_fault_targets_named,
)
from anthill.contracts.case import TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import (
    ContextPack,
    EpistemicStateSummary,
    EpochMatch,
)
from anthill.contracts.enums import (
    DiagnosisDecision,
)
from anthill.contracts.errors import (
    CliCommandDenied,
    ContractViolation,
    PermissionDenied,
)
from anthill.contracts.findings import VerificationFinding
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisProposal,
    DiagnosisTurn,
    Hypothesis,
    HypothesisAdmissionIssue,
    hypothesis_basis_sets,
    invalid_hypothesis_basis,
)


@dataclass(frozen=True)
class _AdmissionVerdict:
    r"""L4 假设准入的拒绝裁决：`feedback` 是模型下一轮可见的反馈。

    - 普通准入错误：`feedback` 保持原有字符串格式（兼容历史契约）；
    - 归因约束（`EXCLUDED_FAULT_TARGET`）：`feedback` 是结构化的
      `HypothesisAdmissionIssue`，并额外携带被拒对象与约束，供
      `DiagnosisTrace` 完整落盘。
    """

    reason: str
    feedback: JsonValue
    rejected_hypothesis_refs: tuple[str, ...] = ()
    rejected_fault_targets: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


def _sorted_json_list(values: Iterable[str]) -> list[JsonValue]:
    return [value for value in sorted(values)]


def _cli_admission_issue(exc: Exception) -> dict[str, JsonValue] | None:
    """Expose Host-owned CTBench command choices without weakening the gateway policy."""
    if not isinstance(exc, CliCommandDenied):
        return None
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": exc.reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }


def _bind_interpretation_evidence_refs(
    turn: DiagnosisTurn, context: ContextPack, model_context: ContextPack,
    access: EvidenceAccess | None,
) -> DiagnosisTurn:
    def visible(pack: ContextPack) -> set[str]:
        return {row.evidence_id for row in pack.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH}

    eligible = visible(context) & visible(model_context)
    interpretations = []
    for item in turn.candidate_interpretations:
        misplaced = tuple(ref for ref in item.span_refs
                          if ref in eligible and (access is None or not access.has_span(ref)))
        evidence = tuple(dict.fromkeys((*item.evidence_refs, *misplaced)))
        if not misplaced or len(evidence) > 12:
            interpretations.append(item)
            continue
        interpretations.append(item.model_copy(update={
            "evidence_refs": evidence,
            "span_refs": tuple(ref for ref in item.span_refs if ref not in misplaced),
        }))
    return turn.model_copy(update={"candidate_interpretations": tuple(interpretations)})


def _span_reference_verdict(
    turn: DiagnosisTurn, context: ContextPack, access: EvidenceAccess | None,
    model_context: ContextPack | None = None,
) -> _AdmissionVerdict | None:
    """Report rejected fields using only evidence visible in the model snapshot."""
    fields = [
        (f"{name}[{index}].span_refs", item.ref, item.span_refs)
        for name in ("hypotheses", "candidate_interpretations")
        for index, item in enumerate(getattr(turn, name))
    ]
    if turn.verify_call is not None:
        fields.append(("verify_call.goal.span_refs", None, turn.verify_call.goal.span_refs))
    model_pack = model_context if model_context is not None else context
    model_evidence = {row.evidence_id: row for row in model_pack.evidence_summary}
    current_evidence = {row.evidence_id: row for row in context.evidence_summary}
    fields_with_errors: list[dict[str, JsonValue]] = []
    for field_path, owner_ref, refs in fields:
        invalid = {ref for ref in refs if access is None or not access.has_span(ref)}
        if invalid:
            known_evidence = invalid & model_evidence.keys()
            current = {
                ref for ref in known_evidence
                if (row := current_evidence.get(ref)) is not None
                and row.active and row.epoch_match is not EpochMatch.MISMATCH
                and model_evidence[ref].active
                and model_evidence[ref].epoch_match is not EpochMatch.MISMATCH
            }
            stale = {
                ref for ref in known_evidence
                if not model_evidence[ref].active
                or model_evidence[ref].epoch_match is EpochMatch.MISMATCH
                or ((row := current_evidence.get(ref)) is not None and (
                    not row.active or row.epoch_match is EpochMatch.MISMATCH
                ))
            }
            fields_with_errors.append({
                "field_path": field_path, "owner_ref": owner_ref,
                "invalid_refs": _sorted_json_list(invalid),
                "misplaced_evidence_refs": _sorted_json_list(current),
                "stale_evidence_refs": _sorted_json_list(stale),
            })
    if fields_with_errors:
        reason = "INVALID_SPAN_REFERENCE"
        first = fields_with_errors[0]
        model_spans = {row.span_id for row in model_pack.retained_spans}
        return _AdmissionVerdict(reason=reason, feedback={
            "stage": "HOST_ADMISSION", "code": reason, **first,
            "invalid_fields": fields_with_errors,
            "responsibility": "HOST" if access is None else "REFERENCE_ADMISSION",
            "reference_status": "ACCESS_UNAVAILABLE" if access is None else "NOT_ACCESSIBLE",
            "retryable": access is not None,
            "available_span_refs": _sorted_json_list(
                row.span_id for row in context.retained_spans
                if row.span_id in model_spans and access is not None and access.has_span(row.span_id)
            ),
            "allowed_corrections": [] if access is None else [
                "Use retained raw span IDs in span_refs. For structured Evidence IDs, "
                "use the owning object's evidence_refs where supported; otherwise omit "
                "the reference or obtain a retained span through evidence access."
            ],
            "reason": (
                "Evidence access is unavailable to the host."
                if access is None else
                "Span IDs must refer to accessible committed raw evidence spans."
            ),
            "committed": False,
        })
    return None


class _HypothesisUpdateViolation(ContractViolation):
    def __init__(self, code: str, index: int, ref: str, field: str, reason: str, **details: JsonValue):
        super().__init__(f"{code}: {ref}. {reason}")
        self.feedback = {
            "code": code, "field_path": f"hypotheses[{index}].{field}",
            "hypothesis_ref": ref, **details,
        }


def _bind_hypothesis_updates(
    proposal: DiagnosisProposal,
    previous: Mapping[str, HypothesisSnapshot],
    context: ContextPack,
    delivered_findings: Collection[str] | None = None,
    *, claim_material: Mapping[str, tuple[str, ...]] | None = None,
    delivered_claims: Collection[str] = (),
) -> DiagnosisTurn:
    """Apply only explicit candidate edits, and retire inherited stale references."""
    visible_findings, available_basis, visible_evidence = hypothesis_basis_sets(
        context, delivered_findings,
    )
    _, _, current_evidence = hypothesis_basis_sets(context, None)
    claim_material = claim_material or {}
    visible_spans = {
        row.span_id for row in context.retained_spans
        if delivered_findings is None or row.span_id in delivered_findings
    }
    current_spans = {row.span_id for row in context.retained_spans}
    unavailable = {
        row.ref: set(row.unavailable_assessment_basis) for row in
        getattr(context.epistemic_state, "hypotheses", ())
    }
    # Validate the entire batch before constructing any accepted updates.
    known_hypotheses = set(previous) | {update.ref for update in proposal.hypotheses}
    for index, update in enumerate(proposal.hypotheses):
        if "rivals" in update.model_fields_set:
            invalid = set(update.rivals) - known_hypotheses
            if update.ref in update.rivals:
                invalid.add(update.ref)
            if invalid:
                raise _HypothesisUpdateViolation(
                    "INVALID_HYPOTHESIS_RIVALS", index, update.ref, "rivals",
                    "Rivals must reference other committed or same-batch hypotheses.",
                    invalid_refs=sorted(invalid),
                )
    hypotheses = []
    for index, update in enumerate(proposal.hypotheses):
        prior = previous.get(update.ref)
        data = {
            field: getattr(prior, field)
            for field in Hypothesis.model_fields
            if prior is not None and hasattr(prior, field)
        }
        for field in ("ref", "mechanism", "rationale", "investigation_priority", "fault_targets"):
            if field in update.model_fields_set:
                data[field] = getattr(update, field)
        if not data.get("mechanism") or not data.get("rationale"):
            missing = [field for field in ("mechanism", "rationale") if not data.get(field)]
            raise _HypothesisUpdateViolation(
                "HYPOTHESIS_DESCRIPTION_REQUIRED", index, update.ref, missing[0],
                f"Supply {', '.join(missing)} for this hypothesis.",
                hypothesis_exists=prior is not None, missing_fields=missing,
            )
        if prior is not None and (
            " ".join(data.get("mechanism", "").split()) != " ".join(prior.mechanism.split())
            or set(data.get("fault_targets", ())) != set(prior.fault_targets)
        ):
            # Evidence belongs to the old hypothesis meaning, not just its stable ref.
            # Explicit supports/conflicts below may bind current evidence again.
            for field in (
                "evidence_refs", "span_refs", "knowledge_refs", "interpretation_refs",
                "supports", "conflicts",
            ):
                data[field] = ()
            data["evidence_assessment"] = None
        lost_basis = False
        for field, available in (("evidence_refs", current_evidence), ("span_refs", current_spans)):
            original = data.get(field, ())
            data[field] = tuple(
                ref for ref in original if ref in available and ref not in unavailable.get(update.ref, ())
            )
            lost_basis |= len(data[field]) != len(original)
        current_basis = (visible_findings | current_evidence | current_spans | claim_material.keys()) - unavailable.get(update.ref, set())
        for field in ("supports", "conflicts"):
            bindings = [
                item.model_copy(update={"basis_ids": tuple(ref for ref in item.basis_ids if ref in current_basis)})
                for item in data.get(field, ())
            ]
            lost_basis |= any(
                before.basis_ids != after.basis_ids
                for before, after in zip(data.get(field, ()), bindings, strict=True)
            )
            for item in getattr(update, field):
                refs = []
                for ref in item.basis_ids:
                    if ref.startswith("obs:"):
                        candidates = sorted(
                            row.evidence_id for row in context.evidence_summary
                            if row.observation_id == ref and row.evidence_id in visible_evidence
                        )
                        if len(candidates) > 1:
                            raise _HypothesisUpdateViolation(
                                "AMBIGUOUS_HYPOTHESIS_BASIS", index, update.ref, field,
                                "Cite a specific delivered Evidence record for this observation.",
                                invalid_refs=[ref], available_evidence_refs=candidates[:8],
                            )
                        if candidates:
                            ref = candidates[0]
                    refs.append(ref)
                invalid = invalid_hypothesis_basis(
                    refs, visible_findings, available_basis, visible_evidence,
                ) - visible_spans - (claim_material.keys() & set(delivered_claims))
                if invalid:
                    raise _HypothesisUpdateViolation(
                        "INVALID_HYPOTHESIS_BASIS", index, update.ref, f"{field}.basis_ids",
                        "Cite delivered current Evidence, Findings, spans with content, or grounded Claim refs from the reasoning graph.",
                        invalid_refs=sorted(invalid),
                    )
                binding = item.model_copy(update={"basis_ids": tuple(dict.fromkeys(refs))})
                if binding not in bindings:
                    bindings.append(binding)
                grounded = {basis for ref in refs for basis in claim_material.get(ref, ())}
                grounded.update(
                    basis for row in context.finding_summary
                    if row.finding.finding_id in available_basis and row.finding.finding_id in refs
                    for basis in row.finding.evidence_refs
                )
                for ref_field, available in (("evidence_refs", current_evidence), ("span_refs", current_spans)):
                    explicit = visible_evidence if ref_field == "evidence_refs" else visible_spans
                    data[ref_field] = tuple(dict.fromkeys(
                        (*data[ref_field], *(ref for ref in refs if ref in explicit),
                         *sorted(grounded & available)),
                    ))
            data[field] = tuple(bindings)
        directional = {"SUPPORTED", "REFUTED", "PROVISIONAL"}
        if "evidence_assessment" in update.model_fields_set:
            if update.evidence_assessment in directional and not any(
                item.basis_ids for item in (*data["supports"], *data["conflicts"])
            ):
                raise _HypothesisUpdateViolation(
                    "HYPOTHESIS_ASSESSMENT_REQUIRES_EVIDENCE", index, update.ref, "evidence_assessment",
                    "Cite applicable evidence, leave the candidate unassessed, or record UNDETERMINED.",
                    hypothesis_exists=prior is not None,
                )
            data["evidence_assessment"] = update.evidence_assessment
        elif lost_basis and data.get("evidence_assessment") in directional:
            data["evidence_assessment"] = None
        if "unknowns" in update.model_fields_set:
            data["unresolved_preconditions"] = update.unknowns
        if "rivals" in update.model_fields_set:
            data["alternative_to"] = tuple(dict.fromkeys(update.rivals))
        linked_open = any(
            update.ref in item.hypothesis_refs and item.disposition == "OPEN"
            for item in context.epistemic_state.critical_unknowns
        ) or any(update.ref in item.hypothesis_refs for item in proposal.critical_unknowns)
        data["explanation_status"] = (
            "CONTRADICTED" if data.get("evidence_assessment") == "REFUTED"
            and any(item.basis_ids for item in data["conflicts"])
            else "INCOMPLETE" if data.get("unresolved_preconditions") or data.get("necessary_unknown_refs") or linked_open
            else "ADEQUATE" if any(item.basis_ids for item in data["supports"])
            else "INCOMPLETE"
        )
        data["assessment"] = "RETAINED" if prior is not None else "PROPOSED"
        hypotheses.append(Hypothesis.model_validate(data))
    return DiagnosisTurn.model_construct(
        hypotheses=tuple(hypotheses),
        candidate_interpretations=proposal.candidate_interpretations,
        critical_unknowns=proposal.critical_unknowns,
        question_dispositions=proposal.question_dispositions,
        action=proposal.action,
    )


def _review_turn(
    turn: DiagnosisTurn,
    *,
    context: ContextPack,
    task: TaskContract,
    known_hypotheses: set[str],
    revision: int,
    required_stop: str | None,
) -> _AdmissionVerdict | None:
    if required_stop is not None and turn.decision is DiagnosisDecision.CONTINUE:
        reason = f"{required_stop}: further investigation is unavailable"
        return _AdmissionVerdict(reason=reason, feedback=reason)

    # L4 归因硬闸门（P0-1）：$E$ 设备不能成为根因归因目标，但仍可作证据来源。
    # 这里刻意只校验 `fault_targets`，不校验 `finding_refs`：被排除设备上的证据、
    # 依赖与传播节点依旧合法（读 ≠ 归因）。`ensure_hypothesis_fault_targets` 是
    # 唯一判定入口，本函数把其 PermissionDenied 转成结构化、可解释、可修复的反馈。
    excluded_by_ref: dict[str, tuple[str, ...]] = {}
    for hypothesis in turn.hypotheses:
        try:
            ensure_hypothesis_fault_targets(
                task, hypothesis.fault_targets, hypothesis_id=hypothesis.ref
            )
        except PermissionDenied:
            excluded_by_ref[hypothesis.ref] = tuple(
                sorted(excluded_fault_targets_named(task, hypothesis.fault_targets))
            )
    if excluded_by_ref:
        refs = tuple(sorted(excluded_by_ref))
        targets = {
            target
            for values in excluded_by_ref.values()
            for target in values
        }
        targets = tuple(sorted(targets))
        constraints = tuple(sorted(task.excluded_fault_targets))
        issue = HypothesisAdmissionIssue(
            code="EXCLUDED_FAULT_TARGET",
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
            reason=(
                "EXCLUDED_FAULT_TARGET: an excluded device may be used as an evidence "
                "source, propagation node, or dependency, but may not be named as the "
                "candidate root cause fault target. If the evidence points to an excluded "
                "device, explain the conflict with the task constraint and keep the attribution "
                f"unapproved. Excluded targets: {', '.join(targets)}."
            ),
        )
        return _AdmissionVerdict(
            reason="EXCLUDED_FAULT_TARGET",
            feedback=issue.model_dump(mode="json"),
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
        )

    declared = known_hypotheses | {item.ref for item in turn.hypotheses}
    if any(set(item.hypothesis_refs) - declared for item in turn.critical_unknowns):
        reason = "UNKNOWN_CRITICAL_UNKNOWN_HYPOTHESIS: use committed or newly proposed refs"
        return _AdmissionVerdict(reason=reason, feedback=reason)
    visible_evidence = {
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is not EpochMatch.MISMATCH
    }
    for index, hypothesis in enumerate(turn.hypotheses):
        if invalid_ev := _sorted_json_list(set(hypothesis.evidence_refs) - visible_evidence):
            reason = "INVALID_HYPOTHESIS_EVIDENCE_REFS: cite visible current Evidence IDs"
            return _AdmissionVerdict(reason=reason, feedback={
                "stage": "HOST_ADMISSION",
                "code": "INVALID_HYPOTHESIS_EVIDENCE_REFS",
                "field_path": f"hypotheses[{index}].evidence_refs",
                "constraint": "VISIBLE_CURRENT_EVIDENCE_REFS",
                "hypothesis_ref": hypothesis.ref,
                "invalid_refs": invalid_ev,
                "available_evidence_refs": _sorted_json_list(visible_evidence),
                "allowed_corrections": [
                    "Use evidence_refs only for Evidence IDs in evidence_summary. "
                    "Use span_refs for retained spans; use question_dispositions.basis_refs "
                    "for an observation whose raw window was delivered.",
                ],
                "committed": False,
                "reason": reason,
            })

    for index, interp in enumerate(turn.candidate_interpretations):
        if invalid_ev := _sorted_json_list(set(interp.evidence_refs) - visible_evidence):
            reason = "INVALID_INTERPRETATION_EVIDENCE_REFS"
            return _AdmissionVerdict(reason=reason, feedback={
                "stage": "HOST_ADMISSION", "code": reason,
                "field_path": f"candidate_interpretations[{index}].evidence_refs",
                "interpretation_ref": interp.ref, "invalid_refs": invalid_ev,
                "available_evidence_refs": _sorted_json_list(visible_evidence),
                "reason": "Use active current Evidence IDs from context_pack.evidence_summary.",
                "committed": False,
            })

    return None


def _approved_turn_detail_evidence_ids(
    approved_turn: DiagnosisTurn | EpistemicStateSummary | None,
    pairs: tuple[tuple[AtomicClaim, VerificationFinding], ...],
) -> tuple[str, ...]:
    """Select detail IDs from Findings cited by accepted hypotheses."""
    if approved_turn is None:
        return ()
    by_finding = {finding.finding_id: finding for _, finding in pairs}
    declared = {
        evidence_ref
        for hypothesis in approved_turn.hypotheses
        for binding in (*hypothesis.supports, *hypothesis.conflicts)
        for finding_ref in binding.basis_ids
        if finding_ref in by_finding
        for evidence_ref in by_finding[finding_ref].evidence_refs
    }
    return tuple(sorted(declared))
