"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256
from json import dumps


from anthill.case.policies.fault_targets import ensure_decision_fault_target, ensure_hypothesis_fault_targets
from anthill.case.orchestration.cognition import topology_ref
from anthill.case.orchestration.report_admission import (
    delivered_report_refs, report_fingerprint, report_is_current, require_independent_reports,
)
from anthill.case.presentation import scoring_line
from anthill.case.references import ReferenceIssue, canonical_ref, resolve_evidence
from anthill.contracts.case import CaseRecord
from anthill.contracts.cognition import BoundRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
)
from anthill.contracts.diagnosis import (
    DiagnosisBasisBinding,
    DiagnosisDecisionProposal,
    DiagnosisResult,
    FaultAnchor,
    FaultAnchorBinding,
    ResponseAnchor,
    SymptomExplanation,
)
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceQuote, EvidenceSpan
from anthill.contracts.network import READ_CLI, STATIC_REPLAY_CONFIGURATION
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import AbstainAction, ConcludeAction, DiagnosisTurn, PartialAction
from anthill.network.capabilities import READ_DEVICE_CONFIG


def evidence_version(
    epochs: ContextEpochs,
    evidence: Iterable[EvidenceRecord],
) -> str:
    snapshot = (
        epochs.model_dump(mode="json"),
        sorted((row.evidence_id, row.version.model_dump_json()) for row in evidence),
    )
    return "sha256:" + sha256(dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise ContractViolation(f"{code}: {detail}")


def validate_conclusion_selection(proposal: DiagnosisDecisionProposal) -> None:
    refuted = {
        alternative.hypothesis_ref for alternative in proposal.alternatives
        if alternative.disposition == "REFUTED"
    }
    rejected = sorted(refuted.intersection(proposal.selected_hypotheses))
    _require(
        not rejected,
        "SELECTED_HYPOTHESIS_REFUTED",
        f"Selected hypotheses also marked REFUTED: {rejected}. "
        "Continue investigating a supported alternative or use ABSTAIN if evidence is exhausted.",
    )


def bind_fault_anchor(
    anchor: FaultAnchor,
    row: EvidenceRecord,
    source: ObservationRecord,
    field: str,
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
) -> FaultAnchorBinding:
    """Bind source identity from Evidence already resolved for this diagnosis."""
    if source.device.casefold() != anchor.device.casefold():
        raise ReferenceIssue(
            "CONFIGURATION_ANCHOR", "DEVICE_MISMATCH",
            f"{field}.device", row.evidence_id,
            guidance="Use evidence from the device named in this anchor.",
        )
    if anchor.kind == "CONFIGURATION":
        replay_config = (
            source.operation == READ_CLI
            and source.payload.get("command_family") == STATIC_REPLAY_CONFIGURATION
        )
        if not (
            (row.origin is EvidenceOrigin.EXPLICIT_CONFIG and row.source_span is not None)
            or source.operation == READ_DEVICE_CONFIG
            or replay_config
            or (source.operation == READ_CLI
                and source.payload.get("command_family") == "running_config_daemon")
        ):
            raise ReferenceIssue("CONFIGURATION_ANCHOR", "WRONG_SOURCE", f"{field}.evidence_ref", row.evidence_id)
        if replay_config:
            _require(anchor.span_ref, "CONFIGURATION_ANCHOR_SPAN_REQUIRED", f"{field}.span_ref")
            if isinstance(projection := source.payload.get("capture_projection"), dict):
                interface = projection.get("interface")
                if anchor.fault_port is not None:
                    _require(
                        isinstance(interface, str)
                        and interface.casefold() == anchor.fault_port.casefold(),
                        "CONFIGURATION_ANCHOR_INTERFACE_MISMATCH", f"{field}.fault_port",
                    )
    span = None
    if anchor.span_ref is not None:
        span_field = f"{field}.span_ref"
        reference = (
            anchor.span_ref.source
            if isinstance(anchor.span_ref, EvidenceQuote)
            else anchor.span_ref
        )
        if resolve_span is None:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", span_field, reference)
        span, origin = resolve_span(anchor.span_ref, span_field)
        if origin.observation_id != source.observation_id or span.stream != "stdout":
            raise ReferenceIssue("EVIDENCE_SPAN", "RANGE_MISMATCH", span_field, reference)
    return bind_source(row, source, span)


def bind_source(
    row: EvidenceRecord, source: ObservationRecord, span: EvidenceSpan | None = None,
) -> FaultAnchorBinding:
    return FaultAnchorBinding(
        evidence_id=row.evidence_id,
        observation_id=source.observation_id,
        subject_key=row.subject_key,
        origin=row.origin,
        operation=source.operation,
        version=row.version,
        config_path=row.source_span,
        source_config_digest=row.source_config_digest,
        stdout_digest=next((ref.digest for ref in source.raw_output_refs
                            if ref.stream == "stdout"), None),
        span=span,
    )


def bind_decision_basis(
    projector, reference: str, field: str, *, allow_claim: bool = True,
) -> DiagnosisBasisBinding:
    """Bind direct citations through the same material and version gates as cognition."""
    session = projector.session
    state = session.epistemic
    pending = [(reference, None)]
    claims: dict[str, BoundRef] = {}
    sources: dict[str, FaultAnchorBinding] = {}
    observations = {row.observation_id: row for row in session.committed_observations}
    while pending:
        ref, version = pending.pop()
        direct = version is None
        key = canonical_ref(ref)
        if allow_claim and (claim := state.claims.get(key)) is not None:
            if direct:
                session.bind_cognition_version(ref, field, claim.version, "CLAIM")
            elif version != claim.version:
                raise ReferenceIssue("CLAIM", "STALE", field, reference)
            if key in claims:
                continue
            pin = claims[key] = BoundRef(ref=key, version=claim.version)
            pending.extend((row.source.ref, row.source.version)
                           for row in state.relations.values() if row.target == pin)
            pending.extend((source.ref, source.version)
                           for row in state.claim_evaluations.values() if row.subject == pin
                           for source in row.basis)
            continue
        if not direct and topology_ref(ref):
            if projector.cognition_material(ref, field) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, reference)
            continue
        if not direct and ref.startswith("receipt:") and ref == version:
            window = next((
                event["payload"] for event in session.trace.events
                if event["kind"] == "evidence_window_delivered"
                and event["payload"].get("substantive") is True
                and ref == f"receipt:{event['payload'].get('receipt_id')}"
            ), {})
            if not (span_ref := window.get("evidence_ref")):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            ref = version = span_ref
        if ref.startswith("span:") and session.access is not None:
            span, source = session.access.resolve_span(ref, field, delivered=direct)
            if not session.permits_general_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            if not direct and version != span.span_id:
                raise ReferenceIssue("EVIDENCE_SPAN", "STALE", field, ref)
            row = session.resolve_general_evidence(
                f"ev:{source.observation_id}:raw-cli", field, require_delivery=False,
            )
            sources[ref] = bind_source(row, source, span)
        elif ref.startswith("ev:"):
            pin = projector.cognition_material(ref, field, delivered=direct)
            if not direct and pin != version:
                raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
            row = session.resolve_general_evidence(ref, field, require_delivery=direct)
            if not row.fact:
                raise ReferenceIssue("EVIDENCE", "WRONG_TYPE", field, ref)
            sources[ref] = bind_source(row, observations[row.observation_id])
        else:
            raise ReferenceIssue("DIAGNOSIS_BASIS", "WRONG_TYPE", field, ref)
    if not sources:
        raise ReferenceIssue(
            "CLAIM", "NO_EVIDENCE_BASIS", field, reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return DiagnosisBasisBinding(
        reference=reference, claims=tuple(claims.values()), sources=tuple(sources.values()),
    )


def admit_conclusion(
    case: CaseRecord,
    turn: DiagnosisTurn,
    context: ContextPack,
    evidence: Mapping[str, EvidenceRecord],
    observations: Mapping[str, ObservationRecord],
    *,
    is_active: Callable[[str], bool] = lambda _: True,
    permitted: Callable[[ObservationRecord], bool] = lambda _: True,
    delivered: Callable[[str], bool] = lambda _: True,
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
    resolve_basis: Callable[[str, str], DiagnosisBasisBinding] | None = None,
) -> DiagnosisResult:
    """Accept current evidence references without judging the agent's causal interpretation."""
    proposal = turn.decision_proposal
    _require(proposal is not None, "MISSING_DECISION_PROPOSAL")
    assert proposal is not None
    hypotheses = {row.ref: row for row in context.epistemic_state.hypotheses}
    selected = set(proposal.selected_hypotheses)
    _require(
        selected and len(selected) == len(proposal.selected_hypotheses)
        and selected <= hypotheses.keys(),
        "UNKNOWN_SELECTED_HYPOTHESIS", str(sorted(selected - hypotheses.keys())),
    )
    chosen = tuple(hypotheses[ref] for ref in proposal.selected_hypotheses)
    for row in chosen:
        ensure_hypothesis_fault_targets(case.task, row.fault_targets, hypothesis_id=row.ref)
    expected = {row.symptom_id for row in case.task.goal.symptoms}
    _require(
        set(proposal.explained_symptoms) == expected,
        "RCA_UNEXPLAINED_SYMPTOMS",
        f"Expected symptom refs: {sorted(expected)}. Use partial diagnosis for material gaps.",
    )
    current: dict[str, EvidenceRecord] = {}

    def resolve(ref: str, field: str):
        row = evidence.get(ref)
        row, source = resolve_evidence(
            case.case_id, field, ref, row, observations.get(row.observation_id) if row else None,
            active=context.target_epochs.config_epoch is not None and is_active(ref),
            epochs=context.target_epochs, strict_epochs=True, permitted=permitted,
            delivered=delivered(ref),
        )
        current[ref] = row
        return row, source

    validate_conclusion_selection(proposal)
    judgments = [
        ("causal_adequacy", proposal.causal_adequacy),
        *((f"alternatives[{i}]", row) for i, row in enumerate(proposal.alternatives)),
        *((f"contradictions[{i}]", row) for i, row in enumerate(proposal.contradictions)),
    ]
    cited_evidence = set()
    basis_bindings = []

    def cite(ref: str, field: str) -> None:
        if resolve_basis is None:
            resolve(ref, field)
            cited_evidence.add(ref)
            return
        binding = resolve_basis(ref, field)
        basis_bindings.append(binding)
        for source in binding.sources:
            current[source.evidence_id] = evidence[source.evidence_id]
            cited_evidence.add(source.evidence_id)

    for field, judgment in judgments:
        if judgment is not None:
            for index, ref in enumerate(judgment.evidence_refs):
                cite(ref, f"action.{field}.evidence_refs[{index}]")
    for index, alternative in enumerate(proposal.alternatives):
        if alternative.anchor_evidence_ref:
            cite(alternative.anchor_evidence_ref, f"action.alternatives[{index}].anchor_evidence_ref")
    anchors = {anchor.hypothesis_ref: anchor for anchor in proposal.anchors}
    anchor_counts: dict[str, int] = {}
    for anchor in proposal.anchors:
        anchor_counts[anchor.hypothesis_ref] = anchor_counts.get(anchor.hypothesis_ref, 0) + 1
    missing = sorted(selected - anchors.keys())
    duplicate = sorted(ref for ref, count in anchor_counts.items() if count > 1)
    unexpected = sorted(anchors.keys() - selected)
    details = [
        f"selected_hypotheses {list(proposal.selected_hypotheses)} "
        "requires exactly one anchor per hypothesis"
    ]
    if missing:
        details.append(f"missing anchor for {missing}")
    if duplicate:
        details.append(f"duplicate anchors for {duplicate}")
    if unexpected:
        details.append(f"anchors for unselected hypotheses {unexpected}")
    if missing:
        remaining = [ref for ref in proposal.selected_hypotheses if ref not in missing]
        if remaining:
            details.append(f"Either select only {remaining} or provide an anchor for each")
        else:
            details.append("Provide an anchor for each selected hypothesis")
    _require(
        not (missing or duplicate or unexpected),
        "C3_MISSING_OR_DUPLICATE_FAULT_ANCHOR",
        ". ".join(details) + ".",
    )
    anchor_evidence = {anchor.evidence_ref for anchor in proposal.anchors}
    bindings = {}
    for index, anchor in enumerate(proposal.anchors):
        field = f"action.anchors[{index}].evidence_ref"
        ensure_decision_fault_target(case.task, anchor.device.upper())
        row, source = resolve(anchor.evidence_ref, field)
        bindings[anchor.hypothesis_ref] = bind_fault_anchor(
            anchor, row, source, f"action.anchors[{index}]", resolve_span,
        )
        subject = hypotheses[anchor.hypothesis_ref]
        _require(
            anchor.device.upper() in {device.upper() for device in subject.fault_targets},
            "RCA_ANCHOR_OUTSIDE_MECHANISM_FAULT_TARGETS", f"action.anchors[{index}].device",
        )
        if case.task.output_spec is not None and case.task.output_spec.fault_reasons_by_locator:
            scoring_line(anchor, case.task.output_spec, f"action.anchors[{index}]")
    used_evidence = cited_evidence | anchor_evidence
    return DiagnosisResult(
        case_id=case.case_id,
        case_revision=case.revision + 1,
        proposal=proposal.model_copy(update={"anchors": tuple(
            anchor.model_copy(update={"span_ref": bindings[anchor.hypothesis_ref].span.span_id})
            if isinstance(anchor.span_ref, EvidenceQuote) else anchor for anchor in proposal.anchors
        )}),
        localization={
            row.ref: anchors[row.ref].localization
            for row in chosen
        },
        mechanisms={row.ref: row.mechanism for row in chosen},
        configuration_sources={
            ref: binding.config_path for ref, binding in bindings.items()
            if anchors[ref].kind == "CONFIGURATION" and binding.config_path is not None
        },
        anchor_bindings=bindings,
        fault_reasons={
            anchor.hypothesis_ref: reason
            for anchor in anchors.values()
            if (reason := anchor.fault_reason or (
                {"bgp_import": "import-policy", "bgp_export": "export-policy"}.get(
                    str(record.fact.get("stage"))
                )
                if (record := evidence.get(anchor.evidence_ref)) is not None
                and record.fact.get("kind") == "route_map_sequence" else None
            ))
        },
        evidence_versions={ref: current[ref].version for ref in sorted(used_evidence)},
        evidence_ids=tuple(sorted(used_evidence)),
        basis_bindings=tuple(basis_bindings),
        config_epoch=context.target_epochs.config_epoch,
    )


def bind_response_anchor(projector, anchor: ResponseAnchor, hypothesis: str, field: str):
    """Resolve one selected source and verify that it actually covers the stated anchor."""
    session = projector.session
    citation = bind_decision_basis(projector, anchor.evidence, f"{field}.evidence", allow_claim=False)
    [binding] = citation.sources
    source = next(row for row in session.committed_observations
                  if row.observation_id == binding.observation_id)
    row = session.ledger.get(binding.evidence_id)
    assert row is not None
    normalized = FaultAnchor(
        hypothesis_ref=hypothesis, kind=anchor.kind, device=anchor.device,
        localization=f"{anchor.object} / {anchor.entry}"[:1600],
        evidence_ref=binding.evidence_id, span_ref=binding.span.span_id if binding.span else None,
        contribution=anchor.entry, destination=anchor.destination,
        fault_port=anchor.fault_port, fault_reason=anchor.fault_reason,
    )
    bind_fault_anchor(
        normalized, row, source, field,
        (lambda *_: (binding.span, source)) if binding.span else None,
    )

    config = (
        row.origin is EvidenceOrigin.EXPLICIT_CONFIG or source.operation == READ_DEVICE_CONFIG
        or source.payload.get("command_family") in {
            STATIC_REPLAY_CONFIGURATION, "running_config_daemon",
        }
    )
    if anchor.kind == "NON_CONFIGURATION" and config:
        raise ReferenceIssue("FAULT_ANCHOR", "WRONG_SOURCE", f"{field}.kind", anchor.evidence,
                             guidance="Use CONFIGURATION for a configuration source.")
    if anchor.kind == "CONFIGURATION":
        if binding.span:
            assert session.store is not None
            span = binding.span
            window = session.store.read_raw_output(
                session.case, span.observation_id, span.stream,
                byte_range=(span.start_byte, span.end_byte),
            )
            if sha256(window.data).hexdigest() != span.slice_digest:
                raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
            lines = window.data.decode("utf-8", errors="replace").splitlines()
            projection = source.payload.get("capture_projection")
            scoped = projection.get("interface") if isinstance(projection, dict) else None
            matching = 0
            block = None
            for line in lines:
                if line and not line[0].isspace():
                    block = line.strip()
                if line.strip() != anchor.entry:
                    continue
                name = anchor.object.casefold()
                # A source projection identifies a single interface. For an unscoped
                # capture, require the actual block header within the delivered range.
                if (isinstance(scoped, str) and name in {scoped.casefold(), f"interface {scoped.casefold()}"}
                    or block is not None and name in {block.casefold(), *block.casefold().split()[1:]}
                ):
                    matching += 1
            if matching != 1:
                raise ReferenceIssue(
                    "CONFIGURATION_ANCHOR", "RANGE_MISMATCH", f"{field}.entry", anchor.evidence,
                    guidance="Choose an exact, unique configuration line inside the delivered object scope.",
                )
        elif (
            binding.config_path is None
            or anchor.entry not in binding.config_path.blocks
            or not any(anchor.object.casefold() in {block.casefold(), *block.casefold().split()[1:]}
                       for block in binding.config_path.blocks)
        ):
            raise ReferenceIssue(
                "CONFIGURATION_ANCHOR", "RANGE_MISMATCH", f"{field}.entry", anchor.evidence,
                guidance="Choose an exact configuration entry and object established by this source.",
            )
    return normalized, binding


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

    def error(field, code, message, *, blocked=False, reference=None):
        errors.append({
            "field": field, "code": code, "message": message, "blocked": blocked,
            **({"reference": reference} if reference else {}),
        })

    def check(field, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ReferenceIssue as exc:
            error(exc.field, exc.code, exc.guidance, reference=exc.ref,
                  blocked=exc.code.endswith("OUTSIDE_SCOPE"))
        except PermissionDenied as exc:
            error(field, str(exc).partition(":")[0], str(exc), blocked=True)
        except ContractViolation as exc:
            code = str(exc).partition(":")[0]
            if code == "DECISION_ANCHOR_ARCHIVE_INTEGRITY":
                raise
            error(field, code, str(exc), blocked=code in {
                "RCA_CONTESTED_MECHANISM", "RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
            })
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
            bound = check(f"{field}[{index}]", bind_decision_basis, projector, ref, f"{field}[{index}]")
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
    limitations = action.limitations if not complete else ()
    unresolved = action.unresolved if not complete else ()
    summary = action.reason if isinstance(action, AbstainAction) else action.summary
    if complete or partial:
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
                field, bind_response_anchor, projector, item.anchor, canonical_ref(item.hypothesis), field,
            )
            if output is not None and output.fault_reasons_by_locator:
                check(field, scoring_line, item.anchor, output, field)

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
            for report_index, ref in enumerate(item.reports):
                if ref in adopted:
                    error(f"{path}.reports[{report_index}]", "RCA_DUPLICATE_REPORT_REFERENCE",
                          "Adopt an independent report only once.", reference=ref)
                adopted.add(ref)
            check(
                f"{path}.reports", require_independent_reports, session, (subject.ref,), item.reports,
                projector.cognition_material, state=state,
            )
            reports_by_hypothesis[subject.ref] = item.reports
        report_refs = tuple(dict.fromkeys(ref for item in action.selected for ref in item.reports))

        expected = {row.symptom_id for row in case.task.goal.symptoms}
        seen_symptoms, explained = set(), set()
        for index, item in enumerate(action.explained_symptoms):
            path = f"explained_symptoms[{index}]"
            if isinstance(item, str):
                if len(expected) != 1:
                    error(path, "RCA_SYMPTOM_ID_REQUIRED",
                          "Identify each symptom explicitly when the task has multiple symptoms.")
                    continue
                item = SymptomExplanation(symptom=next(iter(expected)), explanation=item)
            if item.symptom not in expected or item.symptom in seen_symptoms:
                error(f"{path}.symptom", "RCA_INVALID_SYMPTOM",
                      "Use each Task symptom ID exactly once.", reference=item.symptom)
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
        if expected - seen_symptoms:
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
                bound = check(f"{path}.anchor_evidence_ref", bind_decision_basis,
                              projector, row.anchor_evidence_ref, f"{path}.anchor_evidence_ref")
                if bound:
                    basis_bindings.append(bound)
        for index, row in enumerate(action.contradictions):
            path = f"contradictions[{index}]"
            if row.disposition == "DECISIVE":
                error(f"{path}.disposition", "RCA_DECISIVE_CONTRADICTION",
                      "A decisive unresolved contradiction blocks complete diagnosis.", blocked=True)
            basis_bindings.extend(citations(row.evidence_refs, f"{path}.evidence_refs"))
    elif partial:
        for index, ref in enumerate(action.hypotheses):
            if subject := hypothesis(ref, f"hypotheses[{index}]"):
                chosen[subject.ref] = subject
        report_refs = action.reports
        delivered = delivered_report_refs(session.trace.events)
        records = {row.report_ref: row for row in session.completed_reports.values() if row.report_ref}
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

    if errors:
        first = errors[0]
        return None, {
            "stage": "HOST_ADMISSION", "action": "respond", "code": first["code"],
            "field_path": first["field"], "reason": first["message"], "committed": False,
            "outcome": "BLOCKED" if any(item["blocked"] for item in errors) else "RECOVERABLE_ERROR",
            "errors": errors, "unchecked": unchecked,
        }
    reports = {row.report_ref: row for row in session.completed_reports.values()}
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
        basis_bindings=tuple(basis_bindings), evidence_ids=tuple(sorted(versions)),
        evidence_versions=versions, config_epoch=session.epochs.config_epoch,
    )
    if complete and validate_conclusion is not None:
        validate_conclusion(result)
    return result, None
