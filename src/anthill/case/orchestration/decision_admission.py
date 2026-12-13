"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Callable

from anthill.host.decision_sources import response_sources
from anthill.reasoning.decision_basis import index_cited_claims
from anthill.topology.versions import topology_ref
from anthill.reasoning.reports import report_is_current
from anthill.host.report_authority import require_selected_reports
from anthill.communication.delivery import delivered_report_refs, report_fingerprint
from anthill.reasoning.fault_targets import (
    ensure_decision_fault_target,
    ensure_hypothesis_fault_targets,
)
from anthill.ctbench.scoring import scoring_line
from anthill.evidence.references import ReferenceIssue
from anthill.reasoning.versions import canonical_ref
from anthill.contracts.cognition import BoundRef
from anthill.contracts.diagnosis import (
    DiagnosisDecisionProposal,
    DiagnosisResult,
    SymptomExplanation,
)
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.agents.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisTurn,
    PartialAction,
)
from anthill.network.raw_outputs import RawOutputError


def admit_response(
    projector, turn: DiagnosisTurn, *, action_identity: tuple[str, str],
    action_digest: str, validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
) -> tuple[DiagnosisResult | None, dict | None]:
    """Validate the response against the confirmed Case snapshot without mutating authority."""
    action = turn.action
    assert isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
    session = projector.session
    case = session.case
    snapshot = projector.model_snapshot
    assert snapshot is not None
    state = session.epistemic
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
            if code == "RCA_REPORT_AUTHORITY_UNAVAILABLE":
                owner = "HOST"
            elif code in {"RCA_CONTESTED_MECHANISM", "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"} or (
                code.startswith("RCA_REPORT_") and code not in {
                    "RCA_REPORT_TARGET_MISMATCH", "RCA_REPORT_NOT_DELIVERED", "RCA_REPORT_CITATION_REQUIRED",
                }
            ):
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
            session.bind_cognition_version(ref, field, row.snapshot_version, "HYPOTHESIS")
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
    reports_by_hypothesis = {}
    report_refs = ()
    basis_bindings = []
    limitations = action.limitations
    unresolved = action.unresolved
    summary = action.reason if isinstance(action, AbstainAction) else action.summary
    if complete or partial:
        bind_basis, bind_anchor = response_sources(projector)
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
                check(field, scoring_line, anchor[0] if anchor else item.anchor, output, field)

            for report_index, ref in enumerate(item.reports):
                if ref in adopted:
                    error(f"{path}.reports[{report_index}]", "RCA_DUPLICATE_REPORT_REFERENCE",
                          "Adopt an independent report only once.", reference=ref)
                adopted.add(ref)
            if subject is None:
                unchecked.extend((
                    {"field": f"{path}.reports", "reason": "Hypothesis binding failed."},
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
            check(
                f"{path}.reports", require_selected_reports, session, (subject.ref,), item.reports,
                projector.cognition_material, state=state,
            )
            reports_by_hypothesis[subject.ref] = item.reports
        report_refs = tuple(dict.fromkeys(ref for item in action.selected for ref in item.reports))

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
        report_refs = action.reports
        delivered = delivered_report_refs(session.trace.events)
        records = {row.report_ref: row for row in session.completed_reports.values() if row.report_ref}
        grounded_report = False
        for index, ref in enumerate(report_refs):
            report = records.get(ref)
            if (report is None or ref not in delivered or not report.agent_reported
                or report.case_id != case.case_id or report.interaction_error is not None
                or report.execution_outcome not in {"COMPLETED", "PARTIAL"}
                or not report_is_current(report, state, session.scope.revision, case.task.revision,
                                         projector.cognition_material)
            ):
                error(f"reports[{index}]", "REPORT_NOT_CURRENT_OR_DELIVERED",
                      "Adopt an applicable report actually delivered for this Case.", reference=ref)
            elif report.conclusion in {"SUPPORTED", "PROVISIONAL", "REFUTED"} and any(
                not topology_ref(pin.ref) for pin in report.material
            ):
                grounded_report = True
        if not action.basis and not grounded_report:
            error("basis", "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED",
                  "Cite substantive material or a grounded independent finding for the partial diagnosis.",
                  blocked=True)

    reports = {row.report_ref: row for row in session.completed_reports.values()}
    if not errors:
        for index, ref in enumerate(report_refs):
            report = reports[ref]
            if any(not topology_ref(pin.ref) for pin in report.material):
                field = f"reports[{index}]"
                if bound := check(field, bind_basis, ref, field, report=report):
                    basis_bindings.append(bound)

    if errors:
        first = errors[0]
        return None, {
            "stage": "HOST_ADMISSION", "action": "respond", "code": first["code"],
            "field_path": first["field"], "reason": first["message"], "committed": False,
            "outcome": "BLOCKED" if any(item["blocked"] for item in errors) else "RECOVERABLE_ERROR",
            "errors": errors, "unchecked": unchecked,
        }
    versions = {
        source.evidence_id: source.version
        for source in (*bindings.values(), *(source for ref in basis_bindings for source in ref.sources))
    }
    result = DiagnosisResult(
        case_id=case.case_id, case_revision=case.revision + 1,
        action_identity=action_identity, action_digest=action_digest,
        proposal=DiagnosisDecisionProposal(
            decision=turn.decision, case_revision=case.revision, scope_revision=session.scope.revision,
            evidence_version=snapshot[2], summary=summary,
            selected_hypotheses=tuple(chosen), report_refs=report_refs,
            hypothesis_bindings=tuple(BoundRef(ref=row.ref, version=row.snapshot_version)
                                      for row in chosen.values()),
            mechanism_versions={ref: row.mechanism_version for ref, row in chosen.items()},
            reports_by_hypothesis=reports_by_hypothesis,
            report_fingerprints={ref: report_fingerprint(reports[ref]) for ref in report_refs},
            anchors=tuple(anchors.values()), basis=action.basis if complete or partial else (),
            explained_symptoms=tuple(row.symptom for row in symptoms),
            symptom_explanations=tuple(symptoms), alternatives=tuple(comparisons),
            contradictions=action.contradictions if complete else (),
            limitations=limitations, unresolved=unresolved,
            follow_up=action.follow_up if not complete else None,
        ),
        localization={ref: anchor.localization for ref, anchor in anchors.items()},
        mechanisms={ref: row.mechanism for ref, row in chosen.items()},
        anchor_bindings=bindings,
        configuration_sources={ref: item.config_path for ref, item in bindings.items()
                               if item.config_path is not None and anchors[ref].kind == "CONFIGURATION"},
        fault_reasons={ref: anchor.fault_reason for ref, anchor in anchors.items() if anchor.fault_reason},
        basis_bindings=index_cited_claims(basis_bindings), evidence_ids=tuple(sorted(versions)),
        evidence_versions=versions, config_epoch=session.epochs.config_epoch,
    )
    if complete and validate_conclusion is not None:
        validate_conclusion(result)
    return result, None
