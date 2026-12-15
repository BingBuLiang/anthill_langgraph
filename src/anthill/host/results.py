"""Host-only admission of independent saved judgments and their terminal selection."""

from hashlib import sha256
from json import dumps
from re import fullmatch

from pydantic import TypeAdapter, ValidationError

from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.case.records import CaseStatus
from anthill.case.result import DiagnosisDecision, DiagnosisResult, RCAResult
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.decision_sources import (
    Citation,
    bind_source,
    freeze_result_sources,
    merge_source,
    response_sources,
    source_is_current,
    validation_sources,
)
from anthill.host.epochs import current_epochs
from anthill.host.history import delivered_messages, material_delivered
from anthill.host.report_authority import (
    current_reports,
    delivered_review,
    report_guidance,
    require_selected_reports,
    select_support,
)
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.provenance import contested, structural_dependencies
from anthill.reasoning.records import BoundRef
from anthill.topology.versions import topology_ref, topology_version

TERMINAL_PROPOSAL = TypeAdapter(TerminalAction)


def _structure_version(tx, state, topology_basis):
    structures = topology_basis(tx) if topology_basis and any(
        topology_ref(e.source.ref) for e in state.relations
    ) else {}

    def structure_version(ref):
        return topology_version(structures[ref]) if ref in structures else None

    return structure_version


def _version_binder(received):
    def bind_version(ref, field, version, kind):
        key = ref.rsplit("@", 1)[0]
        if ref != f"{key}@{version}" or ref not in received:
            raise ContractViolation(f"{kind}_VERSION_NOT_CURRENT_OR_DELIVERED")
        return key

    return bind_version


def _active_case(tx, case_id, actor):
    case = tx.get(case_id)
    if case.status != CaseStatus.RUNNING:
        raise ContractViolation("CASE_NOT_RUNNING")
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    return case


def propose_result(tx, case_id, actor, action, *, topology_basis=None, check_output=None):
    case = _active_case(tx, case_id, actor)
    action = TERMINAL_PROPOSAL.validate_python(action)
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    proposal, fingerprint, _, _ = bind(action)
    return tx.save_result(case_id, actor, proposal, fingerprint)


def _result_binder(tx, case, actor, topology_basis, check_output):
    """Use one graph, report set and verified byte cache for this transaction."""
    case_id = case.case_id
    epochs = current_epochs(tx, case_id)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    received = material_delivered(tx, case_id, actor)

    structure_version = _structure_version(tx, state, topology_basis)
    validation = validation_sources(tx, case_id, epochs)
    lookup, _ = validation
    current = current_reports(
        tx, case_id, actor, state, topology_version=structure_version,
        source_current=lambda pin: source_is_current(tx, case_id, pin, lookup=lookup),
    )
    delivered = dict(delivered_messages(tx, case_id, actor))
    bind_version = _version_binder(received)
    bind_basis, bind_location = response_sources(
        tx, case_id, actor, epochs, state, bind_version, topology_version=structure_version,
        validation=validation,
    )

    def adopt_report(ref, target):
        report = delivered_review(state, current, delivered, ref, target)
        if report["source_pins"]:
            return Citation(
                reference=ref,
                claims=tuple(BoundRef(ref=canonical_ref(pin), version=int(pin.rsplit("@", 1)[1]))
                             for pin in report["claim_pins"]),
                sources=tuple(
                    bind_source(*lookup(source))
                    for source in report["source_pins"]
                ),
            )
        return None

    def material(ref):
        if topology_ref(ref):
            return structure_version(ref)
        if not ref.startswith("E"):
            return None
        try:
            _, span = lookup(ref)
        except DomainError:
            return None
        return span.span_id

    def bind(action, result_ref=None):
        action = select_support(action, current, delivered, received, result_ref)
        structures = set()

        def hypothesis(ref, path):
            row = state.hypothesis(canonical_ref(ref))
            if row is None:
                raise ReferenceIssue("HYPOTHESIS", "NOT_FOUND" if ref.startswith("hyp:") else "WRONG_TYPE", path, ref)
            bind_version(ref, path, row.version, "HYPOTHESIS")
            case.task.require_fault_targets(row.fault_targets)
            for dependency in structural_dependencies(state, BoundRef(ref=row.ref, version=row.version)):
                structures.add(dependency)
                if structure_version(dependency.ref) != dependency.version:
                    raise ContractViolation("RCA_STRUCTURE_STALE")
            return row

        field = "basis"
        locations, citations, mechanisms, reports = [], [], {}, {}
        complete = action.kind == "CONCLUDE"
        try:
            for i, ref in enumerate(getattr(action, "basis", ())):
                field = f"basis[{i}]"
                citations.append(bind_basis(ref, field))
            if complete:
                field = "hypothesis"
                target = action.hypothesis
                subject = hypothesis(target, field)
                mechanisms[target] = subject.mechanism
                for i, location in enumerate(action.locations):
                    field = f"locations[{i}]"
                    located, sources = bind_location(location, field)
                    field += ".device"
                    if located.device.upper() not in {name.upper() for name in subject.fault_targets}:
                        raise ContractViolation("RCA_LOCATION_OUTSIDE_MECHANISM_FAULT_TARGETS")
                    case.task.require_fault_targets((located.device,))
                    locations.append(located)
                    citations.extend(sources)
                field = "output_selections"
                output = case.task.output_spec
                for i, item in enumerate(action.output_selections):
                    if item.location_index >= len(locations):
                        field = f"output_selections[{i}].location_index"
                        raise ContractViolation("RESULT_OUTPUT_LOCATION_INVALID")
                if output and output.adapter_options:
                    if check_output is None:
                        raise ContractViolation("OUTPUT_ADAPTER_REQUIRED")
                    check_output(locations, action.output_selections, output)
                field = "reports"
                if len(set(action.reports)) != len(action.reports):
                    raise ContractViolation("RCA_DUPLICATE_REPORT_REFERENCE")
                require_selected_reports(target, action.reports, field, current=current, delivered=delivered)
                if contested(state, target, material):
                    raise ContractViolation("RCA_CONTESTED_MECHANISM")
                reports[target] = action.reports
                remaining = {item.symptom_id for item in case.task.goal.symptoms}
                for i, item in enumerate(action.explained_symptoms):
                    field = f"explained_symptoms[{i}].symptom"
                    if item.symptom not in remaining:
                        raise ContractViolation("RCA_INVALID_SYMPTOM")
                    remaining.remove(item.symptom)
                for i, ref in enumerate(action.alternative_hypotheses):
                    field = f"alternative_hypotheses[{i}]"
                    if hypothesis(ref, field).ref == subject.ref:
                        raise ContractViolation("SELECTED_HYPOTHESIS_IS_ALTERNATIVE")
                if action.decisive_counterevidence:
                    field = "decisive_counterevidence"
                    raise ContractViolation("RCA_DECISIVE_CONTRADICTION")
                if action.relation_refs:
                    valid = {edge.ref for edge in state.current_relations(material)} & received
                    for i, ref in enumerate(action.relation_refs):
                        field = f"relation_refs[{i}]"
                        if ref not in valid:
                            raise ContractViolation("RCA_RELATION_NOT_CURRENT_OR_DELIVERED")
            elif action.kind == "PARTIAL":
                for i, ref in enumerate(action.hypotheses):
                    field = f"hypotheses[{i}]"
                    mechanisms[ref] = hypothesis(ref, field).mechanism
                reports = dict(sorted(action.reports.items()))
            field = "reports"
            adopted = [(ref, target) for target, refs in reports.items() for ref in refs]
            if len(adopted) > 16 or len(set(adopted)) != len(adopted):
                raise ContractViolation("RCA_INVALID_REPORT_SELECTION")
            for i, (ref, target) in enumerate(adopted):
                field = f"reports[{i}]"
                if citation := adopt_report(ref, target):
                    citations.append(citation)
            if action.kind == "PARTIAL" and not citations:
                field = "basis"
                raise ContractViolation("PARTIAL_SUBSTANTIVE_BASIS_REQUIRED")
        except (PermissionDenied, ContractViolation) as error:
            if isinstance(error, RawOutputError) or str(error).startswith("EVIDENCE_ARCHIVE_INTEGRITY"):
                raise
            _reject(error, field, result_ref, action, current, delivered)

        sources, index = freeze_result_sources(citations)
        proposal = action.model_dump(mode="json")
        if complete:
            proposal["locations"] = [row.model_dump(mode="json") for row in locations]
        # Only the first confirmed receipt for each cited source is authoritative.
        pins = {key: source.model_dump(mode="json")
                for key, source in sources.items()}
        fingerprint = sha256(dumps([
            case_id, actor, proposal, mechanisms, pins, [item.model_dump(mode="json") for item in index],
            sorted((pin.ref, pin.version) for pin in structures),
            [current[ref, target] for ref, target in adopted],
        ], sort_keys=True).encode()).hexdigest()
        snapshot = dict(
            topology_dependencies=tuple(sorted(structures, key=lambda pin: (pin.ref, str(pin.version)))),
            decision=DiagnosisDecision(action.kind), mechanisms=mechanisms, reports=reports,
            summary=action.reason if action.kind == "ABSTAIN" else action.summary,
            locations=tuple(locations), output_selections=action.output_selections if complete else (),
            contributions=action.explained_symptoms if complete else (),
            alternatives=action.alternative_hypotheses if complete else (),
            relation_refs=action.relation_refs if complete else (), basis_bindings=index,
            limitations=action.limitations, unresolved=action.unresolved,
            follow_up=None if complete else action.follow_up,
        )
        return proposal, fingerprint, snapshot, sources


    return bind


def _reject(error, field, result_ref, action, current, delivered):
    code = str(error).partition(":")[0]
    message = str(error)
    if isinstance(error, ReferenceIssue):
        code, field, message = error.code, error.field, error.guidance
    if not fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", code):
        code = "RESULT_ADMISSION_DENIED"
    kind, _, problem = code.partition("_")
    repair = "Result"
    guidance = "Correct this Result field with save_diagnosis and select the saved Result in FINISH."
    if code == "CLAIM_SOURCE_NOT_DELIVERED":
        repair = "reasoning"
        guidance = "Check the Claim grounding or submit a different lawful basis with save_diagnosis."
    elif code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
        message = "The cited evidence was not delivered to the current GDA."
        guidance = (
            "Obtain authorized delivery or submit a corrected save_diagnosis with a delivered basis. "
            "Repeating FINISH or editing finish.results alone cannot repair this Result."
        )
    elif code == "CTBENCH_ANSWER_FIELDS":
        guidance = "Correct the output selection with save_diagnosis. Changing finish.note cannot change it."
    elif result_ref is None and action.kind == "CONCLUDE" and code in {
        "RCA_REPORT_TARGET_MISMATCH", "RCA_REPORT_NOT_CITED_OR_DELIVERED",
        "RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
    }:
        repair = "reasoning"
        guidance = report_guidance(action.hypothesis, current, delivered)
    elif code.startswith(("HYPOTHESIS_", "CLAIM_", "RCA_REPORT_", "RCA_INDEPENDENT_",
                          "RCA_STRUCTURE_", "RCA_CONTESTED_", "RCA_DECISIVE_")):
        repair = "reasoning"
        guidance = (
            "Review current versions, evidence, independent REPORTs and objections. "
            "Resolve the indicated issue before resubmitting with save_diagnosis or select a valid Result."
        )
    raise ReferenceIssue(
        kind, problem, field, "", guidance=guidance,
        details={"message": message, "repair": repair, **({"result_ref": result_ref} if result_ref else {})},
    )


def _check_selection(results, task):
    def conflict(message):
        raise ReferenceIssue("FINISH", "INCOMPATIBLE_RESULTS", "references", "", guidance=message)

    if len(results) > 1 and any(row.decision == DiagnosisDecision.ABSTAIN for row in results):
        conflict("Select ABSTAIN alone.")
    chosen = [canonical_ref(pin) for row in results if row.decision == DiagnosisDecision.CONCLUDE
              for pin in row.mechanisms]
    if len(set(chosen)) != len(chosen):
        conflict("Select only one revision of each RCA in finish.results.")
    selected = {canonical_ref(pin) for row in results for pin in row.mechanisms}
    if any(canonical_ref(pin) in selected for row in results for pin in row.alternatives):
        conflict("A selected RCA is also an alternative. Choose consistent Results.")
    if all(row.decision == DiagnosisDecision.CONCLUDE for row in results):
        covered = {item.symptom for row in results for item in row.contributions}
        missing = {s.symptom_id for s in task.goal.symptoms} - covered
        if missing:
            raise ReferenceIssue(
                "RCA", "UNEXPLAINED_SYMPTOMS", "references", "",
                guidance="Investigate remaining symptoms, select another Result or save an explicit partial diagnosis.",
                details={"unexplained_symptoms": sorted(missing)},
            )


def admit_finish(tx, case_id, actor, result_ids, *, topology_basis=None, check_output=None):
    """Revalidate each selected Result and its joint coverage on the terminal snapshot."""
    case = _active_case(tx, case_id, actor)
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    results, sources = [], {}
    seen = set()
    for index, ref in enumerate(result_ids):
        if ref in seen:
            continue
        seen.add(ref)
        candidate = tx.saved_result(case_id, ref) if fullmatch(r"R[1-9][0-9]*", ref) else None
        if candidate is None or candidate["actor"] != actor or candidate["ref"] != ref:
            raise ReferenceIssue(
                "FINISH", "PROPOSAL_REQUIRED", f"references[{index}]", "",
                guidance="Use only your saved Result IDs in finish.results.",
            )
        try:
            action = TERMINAL_PROPOSAL.validate_python(candidate["proposal"])
        except ValidationError as error:
            raise ReferenceIssue(
                "RESULT", "INVALID_STRUCTURE", f"references[{index}]", "",
                guidance="Resubmit each RCA separately with save_diagnosis and select the new Results.",
                details={"repair": "Result", "result_ref": ref},
            ) from error
        _, fingerprint, snapshot, bindings = bind(action, ref)
        if candidate.get("fingerprint") != fingerprint:
            raise ReferenceIssue(
                "RESULT", "SOURCE_IDENTITY_CHANGED", f"references[{index}]", "",
                guidance="Sources for this saved Result changed or were not pinned. Submit a current Result.",
                details={"repair": "Result", "result_ref": ref},
            )
        results.append(RCAResult(result_id=ref, **snapshot))
        for key, source in bindings.items():
            sources[key] = merge_source(sources.get(key), source)
    if not results:
        raise ReferenceIssue("FINISH", "PROPOSAL_REQUIRED", "references", "",
                             guidance="Select at least one Result saved by save_diagnosis.")
    _check_selection(results, case.task)
    return DiagnosisResult(case_id=case_id, case_revision=case.revision+1, results=tuple(results),
                           source_bindings=sources, config_epoch=current_epochs(tx, case_id).config_epoch)
