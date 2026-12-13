"""Bind material capabilities to the actual response subject and read snapshot."""

from collections.abc import Callable
from functools import partial

from anthill.reasoning.diagnosis import (
    FaultAnchor,
    ResponseAnchor,
)
from anthill.evidence.status import EvidenceOrigin
from anthill.evidence.observation_records import ObservationRecord
from anthill.ctbench.scoring import scoring_locators
from anthill.evidence.anchors import bind_missing_entry, cited_lines
from anthill.evidence.decision_basis import bind_material
from anthill.evidence.references import ReferenceIssue
from anthill.network.config_scope import is_configuration_source, match_config_entry
from anthill.reasoning.decision_basis import bind_decision_basis


def response_sources(projector):
    """Bind all citations in one response to a common observation index."""
    session = projector.session
    observations = {row.observation_id: row for row in session.committed_observations}
    source = partial(
        bind_material, observations=observations, events=lambda: session.trace.events,
        access=session.access, permits=lambda row: session.permits_relation_source(row),
        resolve_evidence=session.resolve_general_evidence, material=projector.cognition_material,
    )
    basis = partial(
        bind_decision_basis, state=session.epistemic, bind_version=session.bind_cognition_version,
        material=projector.cognition_material, bind_source=source,
    )
    return basis, partial(bind_response_anchor, session, observations, basis)


def bind_response_anchor(
    session, observations: dict[str, ObservationRecord], basis: Callable,
    anchor: ResponseAnchor, hypothesis: str, field: str,
):
    """Resolve one selected source and verify that it actually covers the stated anchor."""
    citation = basis(anchor.evidence, f"{field}.evidence", allow_claim=False)
    [binding] = citation.sources
    source = observations[binding.observation_id]
    if source.device.casefold() != anchor.device.casefold():
        raise ReferenceIssue(
            "CONFIGURATION_ANCHOR", "DEVICE_MISMATCH", f"{field}.device", anchor.evidence,
            guidance="Select evidence from the device named in this anchor.",
        )
    config = is_configuration_source(source, binding.origin is EvidenceOrigin.EXPLICIT_CONFIG)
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
        scope, interface, receipts = bind_missing_entry(
            anchor, binding, source, field, config_epoch=session.epochs.config_epoch,
            access=session.access, read_capture=lambda digest, length: session.store.raw_outputs(
                session.case.case_id,
            ).read_capture(digest, length, account=lambda _: None),
        )
        binding = binding.model_copy(update={"citation_receipt_ids": receipts})
        scope_name = scope.path
        scope_range = (scope.start, scope.end)
        spec = anchor.expected_spec
        assert spec is not None
        contribution = f"Explicit {spec.match} absent: {' '.join(spec.tokens)}"
    else:
        lines = None
        if span := binding.span:
            assert session.store is not None
            lines = cited_lines(span, lambda start, end: session.store.read_raw_output(
                session.case, span.observation_id, span.stream, byte_range=(start, end),
            ))

        def issue(code, attr, ref, *, guidance):
            return ReferenceIssue("CONFIGURATION_ANCHOR", code, f"{field}.{attr}", ref, guidance=guidance)

        interface = match_config_entry(
            anchor, source, config=config, lines=lines,
            blocks=binding.config_path.blocks if binding.config_path else (), issue=issue,
        )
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
