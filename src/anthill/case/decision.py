"""Validate a diagnosis against bound evidence, hypotheses and independent evaluations."""

from collections.abc import Callable
from secrets import token_urlsafe

from pydantic import TypeAdapter

from anthill.agents.general_diagnosis.terminal import (
    AbstainAction,
    ConcludeAction,
    PartialAction,
    TerminalAction,
)
from anthill.case.diagnosis import DiagnosisResult
from anthill.ctbench.output import scoring_line
from anthill.case.result_contract import DiagnosisDecision, DiagnosisDecisionProposal
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.references import ReferenceIssue
from anthill.network.raw_outputs import RawOutputError
from anthill.evidence.references import canonical_ref
from anthill.reasoning.records import BoundRef


def evaluate_response(
    action: TerminalAction,
    *,
    case,
    state,
    evidence_version: str,
    bind_version: Callable,
    sources: Callable,
    require_evaluations: Callable,
    bind_evaluation: Callable,
    check_output: Callable,
    assemble: Callable,
) -> tuple[DiagnosisResult | None, dict | None]:
    """Check the structured proposal and its exact pins without mutating the Case."""
    assert isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
    errors: list[dict] = []

    def error(field, code, message, *, reference=None):
        errors.append({"field": field, "code": code, "message": message, "reference": reference})

    def check(field, fn, *args):
        try:
            return fn(*args)
        except ReferenceIssue as exc:
            error(exc.field, exc.code, exc.guidance, reference=exc.ref)
        except (PermissionDenied, ContractViolation) as exc:
            code = str(exc).partition(":")[0]
            if isinstance(exc, RawOutputError) or code == "DECISION_ANCHOR_ARCHIVE_INTEGRITY":
                raise
            error(field, code, str(exc))
        return None

    def hypothesis(ref, field):
        row = state.hypothesis(canonical_ref(ref))
        if row is None:
            problem = "NOT_FOUND" if ref.startswith("hyp:") else "WRONG_TYPE"
            error(
                field,
                f"HYPOTHESIS_{problem}",
                "Use a current delivered Hypothesis reference.",
                reference=ref,
            )
            return None
        if check(field, bind_version, ref, field, row.version, "HYPOTHESIS") is None:
            return None
        check(field, case.task.require_fault_targets, row.fault_targets)
        return row

    complete = isinstance(action, ConcludeAction)
    partial = isinstance(action, PartialAction)
    chosen = {}
    anchors = []
    bindings = []
    alternatives = []
    symptoms = []
    evaluations_by_hypothesis = {}
    evaluation_refs = ()
    basis_bindings = []
    limitations = action.limitations
    unresolved = action.unresolved
    summary = action.reason if isinstance(action, AbstainAction) else action.summary
    bind_anchor = None
    if complete or partial:
        bind_basis, bind_anchor = sources()
        for i, ref in enumerate(action.basis):
            field = f"basis[{i}]"
            if bound := check(field, bind_basis, ref, field):
                basis_bindings.append(bound)

    if complete:
        assert bind_anchor is not None
        adopted = set()
        explicit = {canonical_ref(item.hypothesis) for item in action.selected}
        output = case.task.output_spec
        for index, item in enumerate(action.selected):
            path = f"selected[{index}]"
            subject = hypothesis(item.hypothesis, f"{path}.hypothesis")
            for j, location in enumerate(item.anchors):
                field = f"{path}.anchors[{j}]"
                anchor = check(field, bind_anchor, location, canonical_ref(item.hypothesis), field)
                if output is not None and output.fault_reasons_by_locator:
                    check(field, check_output, anchor[0] if anchor else location, output, field)
                if subject and location.device.upper() not in {
                    name.upper() for name in subject.fault_targets
                }:
                    error(
                        f"{field}.device",
                        "RCA_ANCHOR_OUTSIDE_MECHANISM_FAULT_TARGETS",
                        "Select an anchor within this hypothesis's allowed attribution targets.",
                    )
                if anchor:
                    check(field, case.task.require_fault_targets, (anchor[0].device,))
                    anchors.append(anchor[0])
                    bindings.append(anchor[1])
            for evaluation_index, ref in enumerate(item.evaluations):
                if ref in adopted:
                    error(
                        f"{path}.evaluations[{evaluation_index}]",
                        "RCA_DUPLICATE_EVALUATION_REFERENCE",
                        "Adopt an independent evaluation only once.",
                        reference=ref,
                    )
                adopted.add(ref)
            if subject is None:
                continue
            if subject.ref in chosen:
                error(
                    f"{path}.hypothesis",
                    "DUPLICATE_SELECTED_HYPOTHESIS",
                    "Select each mechanism once.",
                    reference=subject.ref,
                )
            chosen[subject.ref] = subject
            check(
                f"{path}.evaluations",
                require_evaluations,
                f"{subject.ref}@{subject.version}",
                item.evaluations,
            )
            evaluations_by_hypothesis[subject.ref] = item.evaluations
        evaluation_refs = tuple(
            dict.fromkeys(ref for item in action.selected for ref in item.evaluations)
        )

        expected = {row.symptom_id for row in case.task.goal.symptoms}
        seen_symptoms, explained = set(), set()
        for index, item in enumerate(action.explained_symptoms):
            path = f"explained_symptoms[{index}]"
            if item.symptom not in expected or item.symptom in seen_symptoms:
                error(
                    f"{path}.symptom",
                    "RCA_INVALID_SYMPTOM",
                    "Use each Task symptom ID exactly once.",
                    reference=item.symptom,
                )
            seen_symptoms.add(item.symptom)
            links = []
            for link_index, ref in enumerate(item.hypotheses):
                linked = hypothesis(ref, f"{path}.hypotheses[{link_index}]")
                if linked is not None:
                    if linked.ref not in explicit or linked.ref in links:
                        error(
                            f"{path}.hypotheses[{link_index}]",
                            "RCA_INVALID_SYMPTOM_HYPOTHESIS",
                            "Use distinct selected mechanisms.",
                            reference=ref,
                        )
                    links.append(linked.ref)
            explained.update(links)
            symptoms.append(item.model_copy(update={"hypotheses": tuple(links)}))
        if expected - seen_symptoms:
            error(
                "explained_symptoms",
                "RCA_UNEXPLAINED_SYMPTOMS",
                f"Explain the remaining Task symptoms: {sorted(expected - seen_symptoms)}.",
            )
        if explicit - explained and not expected - seen_symptoms:
            error(
                "explained_symptoms",
                "RCA_UNLINKED_MECHANISM",
                "Associate each selected mechanism with at least one symptom.",
            )

        for i, raw in enumerate(action.alternative_hypotheses):
            field = f"alternative_hypotheses[{i}]"
            if candidate := hypothesis(raw, field):
                if candidate.ref in chosen:
                    error(
                        field,
                        "SELECTED_HYPOTHESIS_IS_ALTERNATIVE",
                        "Specify an unselected candidate.",
                    )
                alternatives.append(BoundRef(ref=candidate.ref, version=candidate.version))
        if action.decisive_counterevidence:
            error(
                "decisive_counterevidence",
                "RCA_DECISIVE_CONTRADICTION",
                "Resolve the contradiction before concluding.",
            )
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
            error(
                "basis",
                "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED",
                "Cite substantive material or a grounded independent finding.",
            )

    if errors:
        return None, {"code": errors[0]["code"], "errors": errors}
    proposal = DiagnosisDecisionProposal(
        decision=DiagnosisDecision(action.kind),
        case_revision=case.revision,
        evidence_version=evidence_version,
        summary=summary,
        selected_hypotheses=tuple(chosen),
        evaluation_refs=evaluation_refs,
        hypothesis_bindings=tuple(
            BoundRef(ref=row.ref, version=row.version) for row in chosen.values()
        ),
        evaluations_by_hypothesis=evaluations_by_hypothesis,
        anchors=tuple(anchors),
        basis=action.basis if complete or partial else (),
        explained_symptoms=tuple(row.symptom for row in symptoms),
        symptom_explanations=tuple(symptoms),
        alternative_hypotheses=tuple(alternatives),
        relation_refs=action.relation_refs if complete else (),
        limitations=limitations,
        unresolved=unresolved,
        follow_up=action.follow_up if not complete else None,
    )
    return assemble(proposal, chosen, anchors, bindings, basis_bindings), None


TERMINAL_PROPOSAL = TypeAdapter(TerminalAction)


def propose_result(tx, case_id, actor, action):
    """Publish the Agent's structured anchors and reasoning without ending the task."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(action)
    output = tx.get(case_id).task.output_spec
    if isinstance(action, ConcludeAction) and output is not None and output.fault_reasons_by_locator:
        for i, selected in enumerate(action.selected):
            for j, anchor in enumerate(selected.anchors):
                scoring_line(anchor, output, f"selected[{i}].anchors[{j}]")
    ref = f"result:{token_urlsafe(9)}"
    tx.record(
        case_id,
        kind="result_proposed",
        actor=actor,
        ref=ref,
        proposal=action.model_dump(mode="json"),
    )
    return ref


def candidate_for(tx, case_id, ref):
    return next(
        (
            row
            for row in tx.diagnosis_events(case_id)
            if row["kind"] == "result_proposed" and row["ref"] == ref
        ),
        None,
    )
