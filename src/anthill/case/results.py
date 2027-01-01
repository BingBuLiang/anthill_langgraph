"""Admission of independent saved judgments and their terminal selection."""

from functools import partial
from hashlib import sha256
from json import dumps

from pydantic import TypeAdapter, ValidationError

from anthill.agents.general_diagnosis.terminal import ConcludeAction, PartialAction, TerminalAction
from anthill.case.finish import select_results
from anthill.case.provenance import response_sources, result_snapshot
from anthill.case.records import CaseStatus
from anthill.case.result import (
    Citation,
    RCAResult,
    SourceBinding,
)
from anthill.case.tools import reject_result
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.anchors import matches_binding
from anthill.evidence.raw_outputs import RawOutputError
from anthill.evidence.sources import bind_source, validation_sources
from anthill.host.grounding import received_content, require_content
from anthill.host.history import delivered_messages, formal_reports, material_delivered
from anthill.host.report_authority import (
    current_reports,
    delivered_review,
    report_guidance,
    require_selected_reports,
    select_support,
)
from anthill.host.validation import report_paths
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.provenance import active_refutations, result_hypothesis, trace
from anthill.reasoning.result_proposals import PendingPartial
from anthill.reasoning.records import BoundRef
from anthill.topology.versions import topology_ref, topology_version

TERMINAL_PROPOSAL = TypeAdapter(TerminalAction)


class _LegacyConclude(ConcludeAction):
    """Read pre-removal proposals with their original fingerprint inputs."""

    alternative_hypotheses: tuple[str, ...]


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
            current = f"{key}@{version}"
            raise ReferenceIssue(
                kind, "VERSION_NOT_CURRENT_OR_DELIVERED", field, ref,
                guidance="Use the current delivered version.",
                details={"current_ref": current} if current in received else {},
            )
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
    action = TERMINAL_PROPOSAL.validate_python(action) if not isinstance(action, PendingPartial) else action
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    proposal, fingerprint, snapshot, bindings = bind(action)
    saved = {
        "result": RCAResult(result_id="R1", **snapshot).model_dump(mode="json", exclude={"result_id"}),
        "bindings": {key: source.model_dump(mode="json") for key, source in bindings.items()},
    }
    return tx.save_result(case_id, actor, proposal, fingerprint, saved)


def _result_binder(tx, case, actor, topology_basis, check_output):
    """Use one graph, report set and authorized source cache for this transaction."""
    case_id = case.case_id
    task_id = tx.instances(case_id)[actor]["task_id"]
    events = tx.cognition_events(case_id, task_id) if task_id is not None else ()
    state = load_task_graph(tx, case_id, actor, events=events)
    if state is None:
        raise ContractViolation("DIAGNOSTIC_TASK_REQUIRED")
    received = material_delivered(tx, case_id, actor)

    structure_version = _structure_version(tx, state, topology_basis)
    lookup = validation_sources(tx, case_id)
    current = current_reports(
        tx, case_id, actor, state, topology_version=structure_version,
    )
    delivered = dict(delivered_messages(tx, case_id, actor))
    visible_hypotheses = {canonical_ref(pin) for pin in received if pin.startswith("hyp:")}
    bind_version = _version_binder(received)
    bind_basis, bind_location = response_sources(
        tx, case_id, actor, state, bind_version, topology_version=structure_version,
        validation=lookup,
    )

    received_span = received_content(tx, case_id, actor)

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

    def bind(action, result_ref=None, *, content_verified=False):
        structures = set()

        hypothesis = partial(
            result_hypothesis, state=state, visible=visible_hypotheses, bind_version=bind_version,
            require_fault_targets=case.task.require_fault_targets,
            structure_version=structure_version, structures=structures,
        )
        field = "basis"
        locations, citations, mechanisms, reports = [], [], {}, {}
        complete = action.kind == "CONCLUDE"
        try:
            if complete:
                field = "hypothesis"
                target = action.hypothesis
                subject = hypothesis(target, field)
                mechanisms[target] = subject.mechanism
                if isinstance(action, _LegacyConclude):
                    # Old fingerprints include topology dependencies of these references.
                    for ref in action.alternative_hypotheses:
                        hypothesis(ref, field)
                field = "reports"
                action = select_support(action, current, delivered, result_ref)
                if len(set(action.reports)) != len(action.reports):
                    repeats = [f"reports[{i}] ({pin})" for i, pin in enumerate(action.reports)
                               if pin in action.reports[:i]]
                    raise ReferenceIssue(
                        "RCA", "DUPLICATE_REPORT_REFERENCE", field, "",
                        guidance="Remove repeated REPORT entries: " + ", ".join(repeats),
                    )
                require_selected_reports(
                    target, action.reports, field, current=current, delivered=delivered,
                )
                conflicts = list(active_refutations(state, target, material, events))
                if conflicts:
                    ids = {ref: name for name, ref in state.relation_ids().items()}
                    rows = []
                    for edge in conflicts:
                        source = edge.source.ref
                        if not source.startswith("E"):
                            source += f"@{edge.source.version}"
                        row = {"relation": "REFUTES", "target": target}
                        if edge.ref in received:
                            row.update(relation_ref=ids[edge.ref], source=source,
                                       owner=edge.producer.instance_handle, owner_role=edge.producer.role)
                        else:
                            row["withheld"] = True
                        rows.append(row)
                    raise ReferenceIssue(
                        "RCA", "CONTESTED_MECHANISM", "hypothesis", target,
                        guidance="Review the active REFUTES relations and their sources. "
                                 "Only the creator can retract an incorrect relation. "
                                 "Preserve valid counterevidence and describe unresolved disputes.",
                        details={"target": target, "conflicts": rows},
                    )
                reports[target] = action.reports
            elif action.kind == "PARTIAL":
                if isinstance(action, PendingPartial):
                    mapped = {}
                    for i, ref in enumerate(action.reports):
                        matches = [target for (mid, target) in current
                                   if mid == ref and target in delivered.get(ref, ())]
                        if len(matches) != 1:
                            raise ReferenceIssue(
                                "RCA", "REPORT_NOT_CITED_OR_DELIVERED", f"reports[{i}]", ref,
                                guidance="Use a delivered current report with one exact target.",
                            )
                        mapped.setdefault(matches[0], []).append(ref)
                    action = PartialAction.model_validate({
                        **action.model_dump(), "reports": mapped,
                    })
                for i, ref in enumerate(action.hypotheses):
                    field = f"hypotheses[{i}]"
                    mechanisms[ref] = hypothesis(ref, field).mechanism
                reports = dict(sorted(action.reports.items()))
            direct = {}
            for i, ref in enumerate(getattr(action, "basis", ())):
                field = f"basis[{i}]"
                citations.append(bind_basis(ref, field))
                if ref.startswith("E"):
                    direct[ref] = field
            if complete:
                for i, location in enumerate(action.locations):
                    field = f"locations[{i}]"
                    located, sources = bind_location(location, field)
                    for j, ref in enumerate(location.references):
                        if ref.startswith("E"):
                            direct.setdefault(ref, f"{field}.references[{j}]")
                    field += ".device"
                    if located.device.upper() not in {name.upper() for name in subject.fault_targets}:
                        raise ReferenceIssue(
                            "RCA", "LOCATION_OUTSIDE_MECHANISM_FAULT_TARGETS", field,
                            located.device, guidance=(
                                "Select a device targeted by this hypothesis: "
                                + ", ".join(subject.fault_targets) if subject.fault_targets
                                else "This hypothesis has no fault targets. Review its targets "
                                     "before submitting a location."
                            ),
                        )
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
                remaining = {item.symptom_id for item in case.task.goal.symptoms}
                for i, item in enumerate(action.explained_symptoms):
                    field = f"explained_symptoms[{i}].symptom"
                    if item.symptom not in remaining:
                        raise ReferenceIssue(
                            "RCA", "INVALID_SYMPTOM", field, item.symptom,
                            guidance="Use each task symptom once. Remaining symptom IDs: "
                                     + (", ".join(sorted(remaining)) or "none"),
                        )
                    remaining.remove(item.symptom)
                if action.decisive_counterevidence:
                    field = "decisive_counterevidence"
                    raise ContractViolation("RCA_DECISIVE_CONTRADICTION")
                if action.relation_refs:
                    supplied = action.relation_refs
                    ids = state.relation_ids()
                    action = action.model_copy(update={
                        "relation_refs": tuple(ids.get(ref, ref) for ref in action.relation_refs),
                    })
                    valid = {edge.ref for edge in state.current_relations(material)} & received
                    for i, ref in enumerate(action.relation_refs):
                        field = f"relation_refs[{i}]"
                        if ref not in valid:
                            raise ReferenceIssue(
                                "RCA", "RELATION_NOT_CURRENT_OR_DELIVERED", field,
                                supplied[i], guidance="Use a current delivered relation.",
                            )
            field = "reports"
            adopted = [(ref, target) for target, refs in reports.items() for ref in refs]
            paths = report_paths(action.reports) if action.kind == "PARTIAL" else {}
            if len(adopted) > 16 or len(set(adopted)) != len(adopted):
                repeats = []
                for target, refs in reports.items():
                    seen = set()
                    for i, ref in enumerate(refs):
                        if ref in seen:
                            repeats.append(f"{paths.get(target, 'reports')}[{i}] ({ref})")
                        seen.add(ref)
                guidance = f"Selected {len(adopted)} REPORT entries. Use at most 16."
                if repeats:
                    guidance += " Remove repeated entries: " + ", ".join(repeats)
                raise ReferenceIssue("RCA", "INVALID_REPORT_SELECTION", field, "",
                                     guidance=guidance)
            for target, refs in reports.items():
                path = paths.get(target, "reports")
                for i, ref in enumerate(refs):
                    field = f"{path}[{i}]"
                    if citation := adopt_report(ref, target):
                        citations.append(citation)
            if action.kind == "PARTIAL" and not citations:
                field = "basis"
                raise ContractViolation("PARTIAL_SUBSTANTIVE_BASIS_REQUIRED")
            if not content_verified:
                require_content(received_span, direct, result_ref=result_ref, lookup=lookup)
        except (PermissionDenied, ContractViolation) as error:
            if isinstance(error, RawOutputError) or str(error).startswith("EVIDENCE_ARCHIVE_INTEGRITY"):
                raise
            reject_result(error, field, result_ref, action, current, delivered, report_guidance)

        return result_snapshot(
            case_id, actor, action, locations, mechanisms, reports, structures, citations, current, adopted,
        )

    return bind


def _snapshot_check(tx, case, actor, candidate, index, topology_basis):
    """Validate saved evidence and its original dependencies without rebinding revisions."""
    ref = candidate["ref"]
    saved = candidate["snapshot"]

    def invalid(code):
        raise ReferenceIssue("RESULT", code, f"references[{index}]", "",
                             guidance="Review the saved Result and its evidence.",
                             details={"repair": "Result", "result_ref": ref})

    try:
        result = RCAResult(result_id=ref, **saved["result"])
        bindings = {key: SourceBinding.model_validate(value) for key, value in saved["bindings"].items()}
    except (KeyError, TypeError, ValueError, ValidationError):
        invalid("INVALID_STRUCTURE")
    try:
        proposal = candidate["proposal"]
        expected = {
            "decision": proposal["kind"],
            "summary": proposal.get("reason") if proposal["kind"] == "ABSTAIN" else proposal["summary"],
            "limitations": tuple(proposal.get("limitations", ())),
            "unresolved": tuple(proposal.get("unresolved", ())),
            "follow_up": None if proposal["kind"] == "CONCLUDE" else proposal.get("follow_up"),
            "locations": tuple(proposal.get("locations", ())),
            "output_selections": tuple(proposal.get("output_selections", ())),
            "contributions": tuple(proposal.get("explained_symptoms", ())),
            "relation_refs": tuple(proposal.get("relation_refs", ())),
        }
        actual = result.model_dump(mode="json")
        if any(actual[key] != (list(value) if isinstance(value, tuple) else value)
               for key, value in expected.items()):
            invalid("SOURCE_IDENTITY_CHANGED")
    except (KeyError, TypeError):
        invalid("INVALID_STRUCTURE")
    case_id = case.case_id
    events = tx.diagnosis_events(case_id)
    end = next((i for i, event in enumerate(events)
                if event.get("kind") == "result_proposed" and event.get("ref") == ref), None)
    if end is None:
        invalid("INVALID_STRUCTURE")
    original = load_task_graph(tx, case_id, actor, events=events[:end])
    state = load_task_graph(tx, case_id, actor)
    task_id = tx.instances(case_id)[actor]["task_id"]
    cognition = tx.cognition_events(case_id, task_id)
    lookup = validation_sources(tx, case_id)
    for key, frozen in bindings.items():
        if key != frozen.span.span_id:
            invalid("SOURCE_IDENTITY_CHANGED")
        source, span = lookup(key)
        if not matches_binding(case_id, key, frozen, source, span):
            invalid("SOURCE_IDENTITY_CHANGED")
    if any(key not in bindings for item in result.basis_bindings for key in item.source_refs):
        invalid("SOURCE_IDENTITY_CHANGED")
    structure_version = _structure_version(tx, state, topology_basis)
    if any(structure_version(pin.ref) != pin.version for pin in result.topology_dependencies):
        invalid("SOURCE_IDENTITY_CHANGED")
    original_reports = current_reports(
        tx, case_id, actor, original, topology_version=structure_version,
    )
    adopted = [(report, target) for target, refs in result.reports.items() for report in refs]
    try:
        pins = {key: source.model_dump(mode="json", exclude={"citation_receipt_ids"})
                for key, source in bindings.items()}
        fingerprint = sha256(dumps([
            case_id, actor, candidate["proposal"], result.mechanisms, pins,
            [item.model_dump(mode="json") for item in result.basis_bindings],
            sorted((pin.ref, pin.version) for pin in result.topology_dependencies),
            [original_reports[report, target] for report, target in adopted],
        ], sort_keys=True).encode()).hexdigest()
    except KeyError:
        invalid("SOURCE_IDENTITY_CHANGED")
    if fingerprint != candidate.get("fingerprint"):
        invalid("SOURCE_IDENTITY_CHANGED")
    used = set(result.relation_refs)
    for item in result.basis_bindings:
        if item.reference.startswith("claim:"):
            key, _, version = item.reference.rpartition("@")
            try:
                ancestry = trace(original, BoundRef(ref=key, version=int(version)),
                                 historical=True, include_refutations=False)
            except (ValueError, DomainError):
                invalid("INVALID_STRUCTURE")
            used.update(edge.ref for edge in ancestry.relations)
    reports = {row["message_id"]: row for row in formal_reports(tx, case_id, receiver=actor)}
    for target, refs in result.reports.items():
        for report_ref in refs:
            report = reports.get(report_ref)
            if not report or report["hypothesis"] != target:
                invalid("SOURCE_IDENTITY_CHANGED")
            for proof in report["claim_basis"].values():
                if "relations" not in proof:
                    invalid("INVALID_STRUCTURE")
                used.update(proof["relations"])
    if state.retracted.intersection(used):
        invalid("BASIS_RETRACTED")

    def material(pin):
        if topology_ref(pin):
            return structure_version(pin)
        try:
            return lookup(pin)[1].span_id if pin.startswith("E") else None
        except DomainError:
            return None

    current = current_reports(tx, case_id, actor, state, topology_version=structure_version)
    for target in result.mechanisms if result.decision == "CONCLUDE" else ():
        subject = state.hypothesis(canonical_ref(target))
        if not subject or target != f"{subject.ref}@{subject.version}":
            raise ReferenceIssue("HYPOTHESIS", "VERSION_NOT_CURRENT_OR_DELIVERED",
                                 f"references[{index}]", ref,
                                 guidance="Select a Result for the current verified hypothesis version.")
        require_selected_reports(target, result.reports.get(target, ()), "reports",
                                 current=current, delivered=dict(delivered_messages(tx, case_id, actor)))
        if any(active_refutations(state, target, material, cognition)):
            invalid("CONTESTED_MECHANISM")
    return result, bindings


def _revalidate(candidate, bind, index, *, tx=None, case=None, actor=None, topology_basis=None):
    ref = candidate["ref"]
    if candidate.get("snapshot"):
        return _snapshot_check(tx, case, actor, candidate, index, topology_basis)
    try:
        proposal = candidate["proposal"]
        if isinstance(proposal, dict) and "alternative_hypotheses" in proposal:
            action = _LegacyConclude.model_validate(proposal)
        else:
            action = TERMINAL_PROPOSAL.validate_python(proposal)
    except ValidationError as error:
        raise ReferenceIssue(
            "RESULT", "INVALID_STRUCTURE", f"references[{index}]", "",
            guidance="Resubmit each RCA separately with save_diagnosis and select the new Results.",
            details={"repair": "Result", "result_ref": ref},
        ) from error
    saved = candidate.get("snapshot")
    _, fingerprint, snapshot, bindings = bind(action, ref, content_verified=bool(saved))
    if candidate.get("fingerprint") != fingerprint:
        raise ReferenceIssue(
            "RESULT", "SOURCE_IDENTITY_CHANGED", f"references[{index}]", "",
            guidance="Sources for this saved Result changed or were not pinned. Submit a current Result.",
            details={"repair": "Result", "result_ref": ref},
        )
    if not saved:
        return RCAResult(result_id=ref, **snapshot), bindings
    try:
        result = RCAResult(result_id=ref, **saved["result"])
        frozen = {key: SourceBinding.model_validate(value) for key, value in saved["bindings"].items()}
        current = RCAResult(result_id=ref, **snapshot)
        def identity(rows):
            return {key: source.model_dump(exclude={"citation_receipt_ids"})
                    for key, source in rows.items()}
        if result != current or identity(frozen) != identity(bindings):
            raise ValueError("saved snapshot differs from current binding")
    except (KeyError, TypeError, ValueError, ValidationError) as error:
        raise ReferenceIssue(
            "RESULT", "SOURCE_IDENTITY_CHANGED", f"references[{index}]", "",
            guidance="Saved Result binding changed. Submit a current Result.",
            details={"repair": "Result", "result_ref": ref},
        ) from error
    return result, frozen


def valid_saved_results(tx, case, actor, rows, *, topology_basis, check_output):
    """Check individual snapshots without deciding which to select or combining them."""
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    task_id = tx.instances(case.case_id)[actor]["task_id"]
    for index, candidate in enumerate(rows):
        if candidate["actor"] != actor or candidate["task_id"] != task_id:
            continue
        try:
            result, _ = _revalidate(candidate, bind, index, tx=tx, case=case, actor=actor,
                                    topology_basis=topology_basis)
        except DomainError:
            continue
        yield result


def _saved_causes(tx, case, actor):
    task = tx.instances(case.case_id)[actor]["task_id"]
    return [row for row in tx.diagnosis_events(case.case_id)
            if row["kind"] == "result_proposed" and row["actor"] == actor
            and row["task_id"] == task and row["proposal"]["kind"] == "CONCLUDE"]


def recover_saved_results(tx, case, actor, reason, *, topology_basis, check_output=None):
    """Only committed owner CONCLUDEs can contribute to a stopped Case."""
    refs = [row["ref"] for row in _saved_causes(tx, case, actor)]
    if not refs:
        return None, {}
    excluded = {}
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    result = select_results(tx, case, actor, reversed(refs), bind=bind, revalidate=_revalidate,
                            topology_basis=topology_basis, reason=reason, recovery_exclusions=excluded)
    return result, excluded


def admit_finish(tx, case_id, actor, result_ids, *, topology_basis=None, check_output=None,
                 reason=None, unresolved=(), excluded=None):
    """Revalidate each selected Result and its joint coverage on the terminal snapshot."""
    case = _active_case(tx, case_id, actor)
    bind = _result_binder(tx, case, actor, topology_basis, check_output)
    result = select_results(tx, case, actor, result_ids, bind=bind, revalidate=_revalidate,
                            topology_basis=topology_basis, reason=reason, unresolved=unresolved)
    # Keep the native selection exact. Ask for omitted IDs rather than rewriting the signed call.
    selected = {pin for row in result.results for pin in row.mechanisms}
    missing = []
    for row in reversed(_saved_causes(tx, case, actor)):
        ref = row["ref"]
        if ref in result_ids:
            continue
        try:
            item, _ = _revalidate(row, bind, 0, tx=tx, case=case, actor=actor, topology_basis=topology_basis)
        except DomainError as error:
            if excluded is not None:
                excluded[ref] = str(error)
            continue
        if not selected.intersection(item.mechanisms):
            missing.append(ref)
            selected.update(item.mechanisms)
    if missing:
        raise ReferenceIssue("FINISH", "MISSING_RESULTS", "references", "",
                             guidance="Include all valid saved causes. Missing: " + ", ".join(missing))
    return result
