"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Callable, Iterable
from hashlib import sha256
from json import dumps

from anthill.evidence.references import evidence_pin
from anthill.topology.versions import topology_ref
from anthill.reasoning.reports import report_is_current
from anthill.host.report_authority import require_selected_reports
from anthill.communication.delivery import delivered_report_refs, report_fingerprint
from anthill.reasoning.fault_targets import (
    ensure_decision_fault_target,
    ensure_hypothesis_fault_targets,
)
from anthill.ctbench.scoring import scoring_line, scoring_locators
from anthill.evidence.references import ReferenceIssue
from anthill.reasoning.versions import canonical_ref
from anthill.contracts.cognition import BoundRef
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import (
    DiagnosisBasisBinding,
    DiagnosisDecisionProposal,
    DiagnosisResult,
    FaultAnchor,
    FaultAnchorBinding,
    ResponseAnchor,
    SymptomExplanation,
)
from anthill.contracts.enums import EvidenceOrigin, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.communication.messages import VerificationReport
from anthill.contracts.network import STATIC_REPLAY_CONFIGURATION
from anthill.contracts.observations import ObservationRecord
from anthill.agents.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisTurn,
    PartialAction,
)
from anthill.network.capabilities import READ_DEVICE_CONFIG
from anthill.network.config_scope import captured_config_view, configuration_coverage
from anthill.network.raw_outputs import RawOutputError


def evidence_version(
    epochs: ContextEpochs,
    evidence: Iterable[EvidenceRecord],
) -> str:
    snapshot = (
        epochs.model_dump(mode="json"),
        sorted((row.evidence_id, row.version.model_dump_json()) for row in evidence),
    )
    return "sha256:" + sha256(dumps(snapshot, sort_keys=True).encode()).hexdigest()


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
    report: VerificationReport | None = None,
) -> DiagnosisBasisBinding:
    """Bind direct citations or the frozen material of an already admitted REPORT."""
    session = projector.session
    state = session.epistemic
    claims = {pin.ref: pin for pin in report.claims} if report else {}
    report_sources = {}
    if report:
        for claim, refs in report.claim_sources.items():
            for ref in refs:
                report_sources.setdefault(ref, []).append(claims[claim])
        pending = [
            (pin.ref, pin.version, tuple(report_sources.get(pin.ref, ())), report.material_receipts.get(pin.ref, ()))
            for pin in report.material
        ]
    else:
        pending = [(reference, None, (), ())]
    sources: dict[str, FaultAnchorBinding] = {}
    observations = {row.observation_id: row for row in session.committed_observations}
    while pending:
        ref, version, source_claims, cited_receipts = pending.pop()
        direct = version is None
        key = canonical_ref(ref)
        if report is None and allow_claim and (claim := state.claims.get(key)) is not None:
            if direct:
                session.bind_cognition_version(ref, field, claim.version, "CLAIM")
            elif version != claim.version:
                raise ReferenceIssue("CLAIM", "STALE", field, reference)
            if key in claims:
                continue
            pin = claims[key] = BoundRef(ref=key, version=claim.version)
            pending.extend((row.source.ref, row.source.version, (pin,), row.citation_receipt_ids)
                           for row in state.relations.values() if row.target == pin)
            pending.extend((source.ref, source.version, (pin,), row.basis_receipts.get(source.ref, ()))
                           for row in state.claim_evaluations.values() if row.subject == pin
                           for source in row.basis)
            continue
        if not direct and topology_ref(ref):
            if report is not None:
                continue
            if projector.cognition_material(ref, field) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, reference)
            continue
        retained_from = None
        if not direct and ref.startswith("receipt:") and ref == version:
            window = next((
                event["payload"] for event in session.trace.events
                if event["kind"] == "evidence_window_delivered"
                and event["payload"].get("substantive") is True
                and ref == f"receipt:{event['payload'].get('receipt_id')}"
            ), {})
            if not (span_ref := window.get("evidence_ref")):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            retained_from = window
            ref = version = span_ref
        if ref.startswith("span:") and session.access is not None:
            span, source = session.access.resolve_span(ref, field, delivered=direct)
            if not session.permits_relation_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            if not direct and version != span.span_id:
                raise ReferenceIssue("EVIDENCE_SPAN", "STALE", field, ref)
            row = session.resolve_general_evidence(
                f"ev:{source.observation_id}:raw-cli", field, require_delivery=False,
            )
            if retained_from:
                span = span.model_copy(update={
                    "retained_by": retained_from["actor"], "receipt_id": retained_from["receipt_id"],
                })
            binding = bind_source(row, source, span)
            if direct:
                cited_receipts = session.access.span_citation_receipts(span, source)
                if not cited_receipts:
                    raise ReferenceIssue("EVIDENCE_SPAN", "NOT_DELIVERED", field, ref)
            elif retained_from and not cited_receipts:
                cited_receipts = (retained_from["receipt_id"],)
            source_key = span.span_id
        elif ref.startswith("ev:"):
            row = session.resolve_general_evidence(ref, field, strict_epochs=True, require_delivery=direct)
            if row.fact.get("kind") == "raw_cli":
                projector.cognition_material(ref, field, delivered=direct)
                raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
            if not row.fact:
                raise ReferenceIssue("EVIDENCE", "WRONG_TYPE", field, ref)
            if not direct and evidence_pin(row) != version:
                raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
            binding = bind_source(row, observations[row.observation_id])
            source_key = ref
        else:
            guidance = (
                "Put adopted REPORT: IDs in selected[].reports for complete or reports for partial. "
                "Use span:, substantive ev:, or claim: in basis."
                if ref.startswith("REPORT:") else None
            )
            raise ReferenceIssue("DIAGNOSIS_BASIS", "WRONG_TYPE", field, ref, guidance=guidance)
        previous = sources.get(source_key)
        sources[source_key] = binding.model_copy(update={
            "citation_receipt_ids": tuple(dict.fromkeys(
                (*(previous.citation_receipt_ids if previous else ()), *cited_receipts)
            )),
            "claims": tuple(dict.fromkeys((*(previous.claims if previous else ()), *source_claims))),
        })
    if not sources:
        raise ReferenceIssue(
            "CLAIM", "NO_EVIDENCE_BASIS", field, reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return DiagnosisBasisBinding(
        reference=reference, claims=tuple(claims.values()), sources=tuple(sources.values()),
    )


def _index_cited_claims(bindings: list[DiagnosisBasisBinding]) -> tuple[DiagnosisBasisBinding, ...]:
    """Index the Claims actually adopted in this decision by exact source identity."""
    by_source = {}
    for binding in bindings:
        for source in binding.sources:
            key = source.span.span_id if source.span else source.evidence_id
            by_source.setdefault(key, {}).update(dict.fromkeys(source.claims))
    indexed = {}
    for binding in bindings:
        if binding.reference.startswith(("span:", "receipt:", "ev:")):
            claims = tuple(dict.fromkeys(
                pin for source in binding.sources
                for pin in by_source[source.span.span_id if source.span else source.evidence_id]
            ))
            if claims:
                binding = binding.model_copy(update={"claims": claims})
        indexed.setdefault(binding.reference, binding)
    return tuple(indexed.values())


def config_object_matches(name: str, header: str) -> bool:
    """Accept the exact block locator and existing interface or route-map identifiers."""
    if name == header:
        return True
    family, _, identifier = header.partition(" ")
    return family in {"interface", "route-map"} and bool(identifier) and name == identifier.split()[0]


_QUALIFIED_PREFIXES = frozenset({
    ("ip", "address"), ("ip", "route"), ("ip", "route-static"), ("ipv6", "route"),
    ("ipv6", "route-static"), ("router", "bgp"), ("router", "ospf"), ("vrrp", "vrid"),
})


def bind_missing_entry(
    session, anchor: ResponseAnchor, binding: FaultAnchorBinding, source: ObservationRecord,
    field: str,
):
    """Check explicit negative existence using only the source bound to this response."""
    def issue(code, attr, guidance):
        return ReferenceIssue("CONFIGURATION_ANCHOR", code, f"{field}.{attr}",
                              anchor.evidence, guidance=guidance)

    span = binding.span
    stdout = [ref for ref in source.raw_output_refs if ref.stream == "stdout"]
    capture = captured_config_view(source)
    if (
        not session.epochs.config_epoch
        or source.payload.get("config_epoch") != session.epochs.config_epoch
    ):
        raise issue("STALE", "evidence", "Cite configuration from the proven current epoch.")
    if (
        capture is None or span is None or span.stream != "stdout"
        or len(stdout) != 1 or source.status is not ObservationStatus.SUCCEEDED
        or source.truncated or source.error_code or not binding.citation_receipt_ids
        or stdout[0].capture_complete is not True or stdout[0].truncated
        or stdout[0].captured_bytes <= 0
    ):
        raise issue("SCOPE_INCOMPLETE", "evidence",
                    "Cite one confirmed-delivered, complete stdout of a supported unfiltered "
                    "configuration view. An excerpt, empty result or failed capture is not enough.")
    blob = stdout[0]
    if span.start_byte == 0 and span.end_byte == blob.captured_bytes:
        receipts = binding.citation_receipt_ids
    else:
        access = session.access
        receipts = access.complete_stdout_receipts(source, blob) if access else ()
    if not receipts:
        raise issue("SCOPE_INCOMPLETE", "evidence",
                    "Confirmed spans leave gaps in this stdout. Complete its coverage before claiming absence.")
    assert session.store is not None
    data = session.store.raw_outputs(session.case.case_id).read_capture(
        blob.digest, blob.captured_bytes, account=lambda _: None,
    )
    if span.blob_digest != blob.digest or sha256(data[span.start_byte:span.end_byte]).hexdigest() != span.slice_digest:
        raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    for identity in receipts:
        receipt = session.access.receipts[identity]
        if sha256(data[receipt.start:receipt.end]).hexdigest() != receipt.slice_digest:
            raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    try:
        scope = configuration_coverage(data, anchor.object, capture)
    except ValueError as exc:
        code = str(exc)
        if code == "SCOPE_INCOMPLETE":
            raise issue(code, "evidence",
                        "The capture is incomplete or restricted to another view. A complete source is required.") from None
        if code in {"SCOPE_NOT_FOUND", "SCOPE_AMBIGUOUS"}:
            raise issue(code, "object", "Identify a unique existing parent view for the missing entry.") from None
        raise
    spec = anchor.expected_spec
    assert spec is not None
    tokens = spec.tokens
    if (
        any(token.lower() in {"unknown", "placeholder", "todo", "tbd"}
               for token in tokens)
        or (len(tokens) == 1 and spec.match == "ENTRY_PREFIX")
        or (
            len(tokens) == 2 and tuple(t.casefold() for t in tokens) in _QUALIFIED_PREFIXES
            and not (
                spec.match == "ENTRY_PREFIX" and scope.path == "global"
                and tokens[0] in {"ip", "ipv6"} and tokens[1] in {"route", "route-static"}
            )
        )
    ):
        raise issue("DESCRIPTOR_UNSUPPORTED", "expected_spec",
                    "Name the explicit entry or an identifying command prefix with literal tokens.")
    for entry in scope.entries or ():
        subject = entry[:len(tokens)] if spec.match == "ENTRY_PREFIX" else entry
        if subject == tokens:
            raise issue("TARGET_PRESENT", "expected_spec",
                        "The explicit target matches an entry in the cited scope; do not mark it missing.")
        if tuple(token.casefold() for token in subject) == tuple(token.casefold() for token in tokens):
            raise issue("DESCRIPTOR_UNSUPPORTED", "expected_spec",
                        "The capture has a case-variant match. Use exact CLI spelling.")
    interface = scope.path.split(" / ")[0].removeprefix("interface ") if (
        scope.path.startswith("interface ")
    ) else None
    # Interface-scoped absence cannot be relabelled as a different interface. An absent
    # interface itself is instead addressed by its exact name in the global descriptor.
    if scope.path == "global" and tokens[0] == "interface" and len(tokens) == 2:
        interface = tokens[1]
    if anchor.fault_port and interface and anchor.fault_port.casefold() != interface.casefold():
        raise issue("LOCATOR_MISMATCH", "fault_port",
                    "Use the interface identified by the configuration scope or explicit missing target.")
    return scope, interface, receipts


def bind_response_anchor(projector, anchor: ResponseAnchor, hypothesis: str, field: str):
    """Resolve one selected source and verify that it actually covers the stated anchor."""
    session = projector.session
    citation = bind_decision_basis(projector, anchor.evidence, f"{field}.evidence", allow_claim=False)
    [binding] = citation.sources
    source = next(row for row in session.committed_observations
                  if row.observation_id == binding.observation_id)
    if source.device.casefold() != anchor.device.casefold():
        raise ReferenceIssue(
            "CONFIGURATION_ANCHOR", "DEVICE_MISMATCH", f"{field}.device", anchor.evidence,
            guidance="Select evidence from the device named in this anchor.",
        )
    config = (
        binding.origin is EvidenceOrigin.EXPLICIT_CONFIG or source.operation == READ_DEVICE_CONFIG
        or source.payload.get("command_family") in {
            STATIC_REPLAY_CONFIGURATION, "running_config_daemon",
        }
    )
    command = source.payload.get("executed_command", "")
    # Filtered replay stdout is still configuration, not an operating-state source;
    # classification does not imply it is complete enough for a negative citation.
    config = config or (
        source.payload.get("source") == "CTBENCH_STATIC_REPLAY"
        and isinstance(command, str)
        and command.startswith(("display current-configuration ", "show running-config "))
    )
    if (anchor.kind == "CONFIGURATION") != config:
        raise ReferenceIssue(
            "CONFIGURATION_ANCHOR", "WRONG_SOURCE", f"{field}.evidence", anchor.evidence,
            guidance="Select a configuration source for a configuration anchor, or a state source for a state anchor.",
        )
    interface = None
    scope_range = None
    scope_name = anchor.object
    contribution = anchor.entry
    if anchor.fault_kind == "MISSING":
        scope, interface, receipts = bind_missing_entry(session, anchor, binding, source, field)
        binding = binding.model_copy(update={"citation_receipt_ids": receipts})
        scope_name = scope.path
        scope_range = (scope.start, scope.end)
        spec = anchor.expected_spec
        assert spec is not None
        contribution = f"Explicit {spec.match} absent: {' '.join(spec.tokens)}"
    elif binding.span:
        assert session.store is not None
        span = binding.span
        window = session.store.read_raw_output(
            session.case, span.observation_id, span.stream,
            byte_range=(span.start_byte, span.end_byte),
        )
        assert window.ref is not None
        if sha256(window.data).hexdigest() != span.slice_digest:
            raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
        lines = window.data.decode("utf-8", errors="replace").splitlines()
        if span.start_byte:
            prefix = session.store.read_raw_output(
                session.case, span.observation_id, span.stream,
                byte_range=(span.start_byte - 1, span.start_byte),
            )
            if prefix.data != b"\n":
                lines = lines[1:]
        if not window.data.endswith(b"\n") and (
            span.end_byte < window.ref.captured_bytes or window.ref.truncated
        ):
            lines = lines[:-1]
        projection = source.payload.get("capture_projection")
        scoped = projection.get("interface") if isinstance(projection, dict) else None
        name = anchor.object.casefold()
        if isinstance(scoped, str) and name not in {scoped.casefold(), f"interface {scoped.casefold()}"}:
            raise ReferenceIssue(
                "CONFIGURATION_ANCHOR", "RANGE_MISMATCH", f"{field}.object", anchor.evidence,
                guidance="Select the interface covered by this scoped configuration capture.",
            )
        block = ""
        matched_block = ""
        matches = 0
        for line in lines:
            if line and not line[0].isspace():
                block = line.strip()
            if line.strip() == anchor.entry and (
                not config or scoped or block and config_object_matches(name, block.casefold())
            ):
                matches += 1
                matched_block = block
        if matches != 1:
            raise ReferenceIssue(
                "CONFIGURATION_ANCHOR", "RANGE_MISMATCH", f"{field}.entry", anchor.evidence,
                guidance="Choose one exact line inside the delivered source and object scope.",
            )
        if isinstance(scoped, str):
            if anchor.fault_port and anchor.fault_port.casefold() != scoped.casefold():
                raise ReferenceIssue(
                    "CONFIGURATION_ANCHOR", "LOCATOR_MISMATCH", f"{field}.fault_port", anchor.fault_port,
                    guidance=f"Use the interface covered by this configuration capture ({scoped}).",
                )
            if config:
                interface = scoped
        elif config and matched_block.casefold().startswith("interface "):
            interface = matched_block.split()[1]
    elif config:
        blocks = binding.config_path.blocks if binding.config_path else ()
        matched = {block for block in blocks if config_object_matches(anchor.object.casefold(), block.casefold())}
        if anchor.entry not in blocks or not matched:
            raise ReferenceIssue(
                "CONFIGURATION_ANCHOR", "RANGE_MISMATCH", f"{field}.entry", anchor.evidence,
                guidance="Select a configuration entry and object covered by this normalized source.",
            )
        # Only an explicit canonical interface path proves the entry belongs to that object.
        if len(matched) == 1 and len(blocks) == 2:
            [block] = matched
            if block.casefold().startswith("interface ") and block != anchor.entry:
                interface = block.split()[1]
    assert contribution is not None
    normalized = FaultAnchor(
        hypothesis_ref=hypothesis, kind=anchor.kind, device=source.device,
        localization=f"{scope_name} / {contribution}"[:1600],
        evidence_ref=binding.evidence_id, span_ref=binding.span.span_id if binding.span else None,
        contribution=contribution[:1600], destination=anchor.destination,
        fault_port=anchor.fault_port, fault_reason=anchor.fault_reason,
        fault_kind=anchor.fault_kind, expected_spec=anchor.expected_spec,
    )
    output = session.case.task.output_spec
    if output is not None and output.fault_reasons_by_locator:
        locators = scoring_locators(output, anchor.fault_reason)
        if interface and (locators.keys() == {"fault-port"} or "fault-port" in locators and anchor.fault_port):
            if anchor.fault_port and anchor.fault_port.casefold() != interface.casefold():
                raise ReferenceIssue(
                    "CTBENCH", "ANSWER_FIELDS", f"{field}.fault_port", anchor.fault_port,
                    guidance=f"Use the interface bound by the configuration anchor ({interface}).",
                )
            if not anchor.fault_port:
                normalized = normalized.model_copy(update={"fault_port": interface})
    return normalized, binding.model_copy(update={
        "anchor_object": scope_name,
        "anchor_entry": anchor.entry, "fault_kind": anchor.fault_kind,
        "expected_spec": anchor.expected_spec, "scope_range": scope_range,
    })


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
    limitations = action.limitations
    unresolved = action.unresolved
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
                bound = check(f"{path}.anchor_evidence_ref", bind_decision_basis,
                              projector, row.anchor_evidence_ref, f"{path}.anchor_evidence_ref")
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
                if bound := check(field, bind_decision_basis, projector, ref, field, report=report):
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
        basis_bindings=_index_cited_claims(basis_bindings), evidence_ids=tuple(sorted(versions)),
        evidence_versions=versions, config_epoch=session.epochs.config_epoch,
    )
    if complete and validate_conclusion is not None:
        validate_conclusion(result)
    return result, None
