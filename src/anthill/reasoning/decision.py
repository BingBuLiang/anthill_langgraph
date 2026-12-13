"""Validate a diagnosis against bound evidence, hypotheses and independent evaluations."""

from collections.abc import Callable
from secrets import token_urlsafe

from pydantic import TypeAdapter

from anthill.reasoning.records import BoundRef
from anthill.agents.general_diagnosis.terminal import (
    AbstainAction,
    ConcludeAction,
    PartialAction,
    TerminalAction,
)
from anthill.reasoning.diagnosis import DiagnosisDecisionProposal, SymptomExplanation
from anthill.case.diagnosis import DiagnosisResult
from anthill.reasoning.diagnosis import DiagnosisDecision
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.references import ReferenceIssue
from anthill.network.raw_outputs import RawOutputError
from anthill.reasoning.fault_targets import (
    ensure_decision_fault_target,
    ensure_hypothesis_fault_targets,
)
from anthill.reasoning.versions import canonical_ref


def require_selected_evaluations(target, refs, *, state, current, delivered, finish_pins, source_is_current):
    """Support is snapshot-specific; an applicable refutation survives a narrative edit."""
    if any(ref not in finish_pins or ref not in delivered for ref in refs):
        raise ContractViolation("RCA_EVALUATION_NOT_CITED_OR_DELIVERED")
    candidates = [current.get(ref) for ref in refs]
    if any(item is None for item in candidates):
        raise ContractViolation("RCA_EVALUATION_NOT_APPLICABLE")
    if any(item["target_ref"] != target for item in candidates):
        raise ContractViolation("RCA_EVALUATION_TARGET_MISMATCH")
    identity = canonical_ref(target)
    hypothesis = state.hypothesis(identity)
    for item in current.values():
        ref, _, version = item["target_ref"].rpartition("@")
        if ref != identity or item["verdict"] != "REFUTED":
            continue
        old = state.hypothesis_at(ref, int(version))
        if item["target_ref"] == target or (
            hypothesis and old and old.mechanism_version == hypothesis.mechanism_version
        ):
            raise ContractViolation("RCA_CONTESTED_MECHANISM")
    if not candidates or any(
        item["coverage"] != "FULL_MECHANISM" or item["verdict"] != "SUPPORTED"
        for item in candidates
    ):
        raise ContractViolation("RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED")
    if hypothesis and any(
        edge.relation == "REFUTES"
        and edge.target.ref == identity
        and edge.target.version == hypothesis.mechanism_version
        and source_is_current(
            edge.source.ref if edge.source.ref.startswith("span:")
            else f"{edge.source.ref}@{edge.source.version}"
        )
        for edge in state.relations.values()
    ):
        raise ContractViolation("RCA_CONTESTED_MECHANISM")


def evaluate_response(
    action: TerminalAction, *, case, state, evidence_version: str,
    bind_version: Callable,
    sources: Callable, require_evaluations: Callable, bind_evaluation: Callable, check_output: Callable, assemble: Callable,
) -> tuple[DiagnosisResult | None, dict | None]:
    """Check the structured proposal and its exact pins without mutating the Case."""
    assert isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
    errors: list[dict] = []
    unchecked: list[dict] = []

    def error(field, code, message, *, blocked=False, reference=None, responsibility="AGENT"):
        errors.append({
            "field": field, "code": code, "message": message, "blocked": blocked,
            "responsibility": responsibility,
            **({"reference": reference} if reference else {}),
        })

    def check(field, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ReferenceIssue as exc:
            message = next(
                (message for suffix, message in (
                    ("NOT_FOUND", "Use a known reference from this Case."),
                    ("NOT_DELIVERED", "Use a reference whose exact content was confirmed delivered to you."),
                    ("QUOTE_REQUIRED", "Use a delivered Span for raw output, or cite a substantive fact."),
                    ("STALE", "Use a currently applicable reference."),
                    ("OUTSIDE_SCOPE", "Use a reference within the current Case authorization."),
                ) if exc.code.endswith(suffix)), exc.guidance,
            )
            missing = exc.code in {"CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE", "CONFIGURATION_ANCHOR_STALE"}
            if exc.code.startswith("CONFIGURATION_ANCHOR_"):
                message = exc.guidance
            error(exc.field, exc.code, message, reference=exc.ref,
                  blocked=missing or exc.code.endswith("OUTSIDE_SCOPE"),
                  responsibility="INVESTIGATION" if missing else "AGENT")
        except PermissionDenied as exc:
            error(field, str(exc).partition(":")[0], str(exc), blocked=True)
        except ContractViolation as exc:
            code = str(exc).partition(":")[0]
            if isinstance(exc, RawOutputError) or code == "DECISION_ANCHOR_ARCHIVE_INTEGRITY":
                raise
            if code in {"RCA_CONTESTED_MECHANISM", "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"}:
                owner = "INVESTIGATION"
            else:
                owner = "AGENT"
            error(field, code, str(exc), blocked=owner != "AGENT", responsibility=owner)
        return None

    def hypothesis(ref, field):
        row = state.hypothesis(canonical_ref(ref))
        if row is None:
            problem = "NOT_FOUND" if ref.startswith("hyp:") else "WRONG_TYPE"
            error(field, f"HYPOTHESIS_{problem}", "Use a current delivered Hypothesis reference.",
                  reference=ref)
            return None
        try:
            bind_version(ref, field, row.snapshot_version, "HYPOTHESIS")
            ensure_hypothesis_fault_targets(case.task, row.fault_targets, hypothesis_id=row.ref)
        except ReferenceIssue as exc:
            error(exc.field, exc.code, exc.guidance, reference=exc.ref)
            return None
        except PermissionDenied as exc:
            error(field, "EXCLUDED_FAULT_TARGET", str(exc), blocked=True)
            return None
        return row

    def citations(refs, field):
        results = []
        for index, ref in enumerate(refs):
            bound = check(f"{field}[{index}]", bind_basis, ref, f"{field}[{index}]")
            if bound is not None:
                results.append(bound)
        return results

    complete = isinstance(action, ConcludeAction)
    partial = isinstance(action, PartialAction)
    chosen = {}
    anchors = {}
    bindings = {}
    comparisons = []
    symptoms = []
    evaluations_by_hypothesis = {}
    evaluation_refs = ()
    basis_bindings = []
    limitations = action.limitations
    unresolved = action.unresolved
    summary = action.reason if isinstance(action, AbstainAction) else action.summary
    if complete or partial:
        bind_basis, bind_anchor = sources()
        basis_bindings.extend(citations(action.basis, "basis"))

    if complete:
        adopted = set()
        explicit = {canonical_ref(item.hypothesis) for item in action.selected}
        output = case.task.output_spec
        for index, item in enumerate(action.selected):
            path = f"selected[{index}]"
            subject = hypothesis(item.hypothesis, f"{path}.hypothesis")
            # Each of these checks has its own prerequisites.
            field = f"{path}.anchor"
            check(f"{field}.device", ensure_decision_fault_target, case.task, item.anchor.device.upper())
            anchor = check(
                field, bind_anchor, item.anchor, canonical_ref(item.hypothesis), field,
            )
            if output is not None and output.fault_reasons_by_locator:
                check(field, check_output, anchor[0] if anchor else item.anchor, output, field)

            for evaluation_index, ref in enumerate(item.evaluations):
                if ref in adopted:
                    error(f"{path}.evaluations[{evaluation_index}]", "RCA_DUPLICATE_EVALUATION_REFERENCE",
                          "Adopt an independent evaluation only once.", reference=ref)
                adopted.add(ref)
            if subject is None:
                unchecked.extend((
                    {"field": f"{path}.evaluations", "reason": "Hypothesis binding failed."},
                    {"field": f"{field}.device", "reason": "Anchor membership in fault_targets requires the hypothesis."},
                ))
                continue
            if subject.ref in chosen:
                error(f"{path}.hypothesis", "DUPLICATE_SELECTED_HYPOTHESIS",
                      "Select each mechanism once.", reference=subject.ref)
            chosen[subject.ref] = subject
            if item.anchor.device.upper() not in {name.upper() for name in subject.fault_targets}:
                error(f"{field}.device", "RCA_ANCHOR_OUTSIDE_MECHANISM_FAULT_TARGETS",
                      "Select an anchor within this hypothesis's allowed attribution targets.")
            if anchor:
                anchors[subject.ref], bindings[subject.ref] = anchor
            check(f"{path}.evaluations", require_evaluations,
                  f"{subject.ref}@{subject.snapshot_version}", item.evaluations)
            evaluations_by_hypothesis[subject.ref] = item.evaluations
        evaluation_refs = tuple(dict.fromkeys(ref for item in action.selected for ref in item.evaluations))

        expected = {row.symptom_id for row in case.task.goal.symptoms}
        seen_symptoms, explained = set(), set()
        symptom_binding_failed = False
        for index, item in enumerate(action.explained_symptoms):
            path = f"explained_symptoms[{index}]"
            if isinstance(item, str):
                if len(expected) != 1:
                    error(path, "RCA_SYMPTOM_ID_REQUIRED",
                          "Identify each symptom explicitly when the task has multiple symptoms.")
                    symptom_binding_failed = True
                    continue
                item = SymptomExplanation(symptom=next(iter(expected)), explanation=item)
            if item.symptom not in expected or item.symptom in seen_symptoms:
                error(f"{path}.symptom", "RCA_INVALID_SYMPTOM",
                      "Use each Task symptom ID exactly once.", reference=item.symptom)
                symptom_binding_failed = True
            seen_symptoms.add(item.symptom)
            links = []
            for link_index, ref in enumerate(item.hypotheses):
                linked = hypothesis(ref, f"{path}.hypotheses[{link_index}]")
                if linked is not None:
                    if linked.ref not in explicit or linked.ref in links:
                        error(f"{path}.hypotheses[{link_index}]", "RCA_INVALID_SYMPTOM_HYPOTHESIS",
                              "Use distinct selected mechanisms.", reference=ref)
                    links.append(linked.ref)
            if not item.hypotheses:
                if len(expected) == 1 or len(explicit) == 1:
                    links = sorted(explicit)
                else:
                    error(f"{path}.hypotheses", "RCA_SYMPTOM_MECHANISM_REQUIRED",
                          "State which selected mechanisms explain this symptom.")
            explained.update(links)
            symptoms.append(item.model_copy(update={"hypotheses": tuple(links)}))
        if (expected - seen_symptoms) and symptom_binding_failed:
            unchecked.append({"field": "explained_symptoms", "reason": "Symptom identity binding failed."})
        elif expected - seen_symptoms:
            error("explained_symptoms", "RCA_UNEXPLAINED_SYMPTOMS",
                  f"Explain the remaining Task symptoms: {sorted(expected - seen_symptoms)}.")
        if explicit - explained and not expected - seen_symptoms:
            error("explained_symptoms", "RCA_UNLINKED_MECHANISM",
                  "Associate each selected mechanism with at least one symptom.")

        for index, row in enumerate(action.alternatives):
            path = f"alternatives[{index}]"
            ref = hypothesis(row.hypothesis_ref, f"{path}.hypothesis_ref")
            if ref is not None:
                if ref.ref in explicit:
                    error(f"{path}.hypothesis_ref", "SELECTED_HYPOTHESIS_IS_ALTERNATIVE",
                          "Select a different candidate for this comparison.", reference=ref.ref)
                comparisons.append(row.model_copy(update={"hypothesis_ref": ref.ref}))
            basis_bindings.extend(citations(row.evidence_refs, f"{path}.evidence_refs"))
            if row.anchor_evidence_ref:
                bound = check(f"{path}.anchor_evidence_ref", bind_basis,
                              row.anchor_evidence_ref, f"{path}.anchor_evidence_ref")
                if bound:
                    basis_bindings.append(bound)
        for index, row in enumerate(action.contradictions):
            path = f"contradictions[{index}]"
            if row.disposition == "DECISIVE":
                error(f"{path}.disposition", "RCA_DECISIVE_CONTRADICTION",
                      "A decisive unresolved contradiction blocks complete diagnosis.",
                      blocked=True, responsibility="INVESTIGATION")
            basis_bindings.extend(citations(row.evidence_refs, f"{path}.evidence_refs"))
    elif partial:
        for index, ref in enumerate(action.hypotheses):
            if subject := hypothesis(ref, f"hypotheses[{index}]"):
                chosen[subject.ref] = subject
        evaluation_refs = action.evaluations

    if not errors:
        for index, ref in enumerate(evaluation_refs):
            field = f"evaluations[{index}]"
            if bound := check(field, bind_evaluation, ref, field):
                basis_bindings.append(bound)
        if partial and not basis_bindings:
            error("basis", "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED",
                  "Cite substantive material or a grounded independent finding.", blocked=True)

    if errors:
        first = errors[0]
        return None, {
            "stage": "HOST_ADMISSION", "action": "respond", "code": first["code"],
            "field_path": first["field"], "reason": first["message"], "committed": False,
            "outcome": "BLOCKED" if any(item["blocked"] for item in errors) else "RECOVERABLE_ERROR",
            "errors": errors, "unchecked": unchecked,
        }
    proposal = DiagnosisDecisionProposal(
        decision=DiagnosisDecision(action.kind), case_revision=case.revision,
        evidence_version=evidence_version, summary=summary,
        selected_hypotheses=tuple(chosen), evaluation_refs=evaluation_refs,
        hypothesis_bindings=tuple(BoundRef(ref=row.ref, version=row.snapshot_version)
                                  for row in chosen.values()),
        mechanism_versions={ref: row.mechanism_version for ref, row in chosen.items()},
        evaluations_by_hypothesis=evaluations_by_hypothesis,
        anchors=tuple(anchors.values()), basis=action.basis if complete or partial else (),
        explained_symptoms=tuple(row.symptom for row in symptoms),
        symptom_explanations=tuple(symptoms), alternatives=tuple(comparisons),
        contradictions=action.contradictions if complete else (),
        limitations=limitations, unresolved=unresolved,
        follow_up=action.follow_up if not complete else None,
    )
    return assemble(proposal, chosen, anchors, bindings, basis_bindings), None



TERMINAL_PROPOSAL = TypeAdapter(TerminalAction)


def propose_result(tx, case_id, actor, action):
    """Publish the Agent's structured anchors and reasoning without ending the task."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(action)
    ref = f"result:{token_urlsafe(9)}"
    tx.record(case_id, kind="result_proposed", actor=actor, ref=ref,
              proposal=action.model_dump(mode="json"))
    return ref


def candidate_for(tx, case_id, ref):
    return next((row for row in tx.diagnosis_events(case_id)
                 if row["kind"] == "result_proposed" and row["ref"] == ref), None)
