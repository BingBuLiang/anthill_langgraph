"""Validate a diagnosis against bound evidence, hypotheses and independent reports."""

from collections.abc import Callable

from pydantic import TypeAdapter

from anthill.agents.general_diagnosis.terminal import (
    AbstainAction,
    ConcludeAction,
    PartialAction,
    TerminalAction,
)
from anthill.case.result_contract import DiagnosisDecision, DiagnosisDecisionProposal
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.references import ReferenceIssue
from anthill.network.raw_outputs import RawOutputError
from anthill.evidence.references import canonical_ref
from anthill.reasoning.records import BoundRef


def evaluate_response[T](
    action: TerminalAction,
    *,
    case,
    state,
    evidence_version: str,
    bind_version: Callable,
    sources: Callable,
    require_reports: Callable,
    bind_report: Callable,
    check_output: Callable,
    assemble: Callable[..., T],
) -> tuple[T | None, dict | None]:
    """Check the structured proposal and its exact pins without mutating the Case."""
    assert isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
    errors: list[dict] = []

    def error(field, code, message, *, reference=None):
        errors.append({"field": field, "code": code, "message": message, "reference": reference})

    def check(field, fn, *args):
        try:
            return fn(*args)
        except ReferenceIssue as exc:
            error(field if exc.field == "references" else exc.field, exc.code, exc.guidance, reference=exc.ref)
        except (PermissionDenied, ContractViolation) as exc:
            code = str(exc).partition(":")[0]
            if isinstance(exc, RawOutputError) or code == "EVIDENCE_ARCHIVE_INTEGRITY":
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
    locations = []
    locations_by_target = {}
    output_selections = ()
    alternatives = []
    symptoms = []
    reports_by_target = {}
    report_refs = ()
    adopted_reports = []
    basis_bindings = []
    limitations = action.limitations
    unresolved = action.unresolved
    summary = action.reason if isinstance(action, AbstainAction) else action.summary
    bind_location = None
    if complete or partial:
        bind_basis, bind_location = sources()
        for i, ref in enumerate(action.basis):
            field = f"basis[{i}]"
            if bound := check(field, bind_basis, ref, field):
                basis_bindings.append(bound)

    if complete:
        assert bind_location is not None
        adopted = set()
        [item] = action.selected
        output = case.task.output_spec
        path = "selected[0]"
        subject = hypothesis(item.hypothesis, f"{path}.hypothesis")
        for j, location in enumerate(item.locations):
            field = f"{path}.locations[{j}]"
            bound = check(field, bind_location, location, field)
            if bound is None:
                locations.append(None)
                continue
            located, citations = bound
            basis_bindings.extend(citations)
            if subject and located.device.upper() not in {name.upper() for name in subject.fault_targets}:
                error(
                    f"{field}.device", "RCA_LOCATION_OUTSIDE_MECHANISM_FAULT_TARGETS",
                    "Select a location within this hypothesis's allowed attribution targets.",
                )
            check(field, case.task.require_fault_targets, (located.device,))
            locations.append(located)
        locations_by_target[canonical_ref(item.hypothesis)] = tuple(range(len(locations)))
        output_selections = item.output_selections
        scoring = output is not None and bool(output.fault_reasons_by_locator)
        if scoring and not output_selections:
            error(f"{path}.output_selections", "CTBENCH_ANSWER_FIELDS",
                  "Provide the task's required output selections for this Result.")
        for j, selection in enumerate(output_selections):
            field = f"{path}.output_selections[{j}]"
            if selection.location_index >= len(locations):
                error(f"{field}.location_index", "RESULT_OUTPUT_LOCATION_INVALID",
                      "Select an existing location index in this Result.")
            elif scoring and (located := locations[selection.location_index]) is not None:
                check(field, check_output, located, selection, output, field)
        for report_index, ref in enumerate(item.reports):
            if ref in adopted:
                error(
                    f"{path}.reports[{report_index}]",
                    "RCA_DUPLICATE_REPORT_REFERENCE",
                    "Adopt an independent report only once.",
                    reference=ref,
                )
            adopted.add(ref)
        if subject is not None:
            chosen[subject.ref] = subject
            check(
                f"{path}.reports",
                require_reports,
                f"{subject.ref}@{subject.version}",
                item.reports,
                f"{path}.reports",
            )
            reports_by_target[item.hypothesis] = item.reports
        report_refs = item.reports
        adopted_reports = [(ref, item.hypothesis) for ref in report_refs]

        expected = {row.symptom_id for row in case.task.goal.symptoms}
        seen_symptoms = set()
        for index, item in enumerate(action.explained_symptoms):
            path = f"explained_symptoms[{index}]"
            if item.symptom not in expected or item.symptom in seen_symptoms:
                error(
                    f"{path}.symptom",
                    "RCA_INVALID_SYMPTOM",
                    "Use each relevant Task symptom ID once per Result.",
                    reference=item.symptom,
                )
            seen_symptoms.add(item.symptom)
            links = []
            for link_index, ref in enumerate(item.hypotheses):
                linked = hypothesis(ref, f"{path}.hypotheses[{link_index}]")
                if linked is not None:
                    if linked.ref not in chosen or linked.ref in links:
                        error(
                            f"{path}.hypotheses[{link_index}]",
                            "RCA_INVALID_SYMPTOM_HYPOTHESIS",
                            "Use distinct selected mechanisms.",
                            reference=ref,
                        )
                    links.append(linked.ref)
            symptoms.append(item.model_copy(update={"hypotheses": tuple(links)}))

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
        reports_by_target = action.reports
        adopted_reports = [(ref, target) for target, refs in action.reports.items() for ref in refs]
        report_refs = tuple(dict.fromkeys(ref for ref, _ in adopted_reports))
        if len(adopted_reports) > 16 or len(set(adopted_reports)) != len(adopted_reports):
            error("reports", "RCA_INVALID_REPORT_SELECTION", "Choose at most 16 distinct report judgments.")

    if not errors:
        for index, (ref, target) in enumerate(adopted_reports):
            field = f"reports[{index}]"
            if bound := check(field, bind_report, ref, target, field):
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
        report_refs=report_refs,
        hypothesis_bindings=tuple(
            BoundRef(ref=row.ref, version=row.version) for row in chosen.values()
        ),
        reports_by_target=reports_by_target,
        locations=tuple(locations),
        locations_by_target=locations_by_target,
        output_selections=output_selections,
        basis=action.basis if complete or partial else (),
        explained_symptoms=tuple(row.symptom for row in symptoms),
        symptom_explanations=tuple(symptoms),
        alternative_hypotheses=tuple(alternatives),
        relation_refs=action.relation_refs if complete else (),
        limitations=limitations,
        unresolved=unresolved,
        follow_up=action.follow_up if not complete else None,
    )
    return assemble(proposal, chosen, basis_bindings), None


TERMINAL_PROPOSAL = TypeAdapter(TerminalAction)


def candidate_for(tx, case_id, ref):
    return next(
        (
            row
            for row in tx.diagnosis_events(case_id)
            if row["kind"] == "result_proposed" and row["ref"] == ref
        ),
        None,
    )
