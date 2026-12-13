"""Resolve exact evidence and verify operator-facing anchors under the Case transaction."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

from anthill.case.decision_basis import bind_decision_basis
from anthill.case.result_contract import FaultAnchor
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.ctbench.output import scoring_locators
from anthill.evidence.anchors import bind_missing_entry, cited_lines
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.decision_basis import bind_source
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.observation_records import observation_fresh
from anthill.evidence.references import ReferenceIssue, evidence_pin, resolve_evidence
from anthill.evidence.status import EvidenceOrigin
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.config_scope import (
    is_configuration_source,
    match_config_entry,
)


def current_epochs(tx, case_id):
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] in {"initialized", "runtime_epochs"}:
            return ContextEpochs(
                config_epoch=event.get("config_epoch"), state_epoch=event.get("state_epoch")
            )
    return ContextEpochs()


def evidence_source(tx, case_id, ref, *, epochs=None, verify_archive=True):
    """Resolve only successful, authorized, active substantive findings or exact stdout spans."""
    epochs = epochs if epochs is not None else current_epochs(tx, case_id)
    case = tx.get(case_id)
    identity, separator, version = ref.partition("@")
    span = tx.span(case_id, identity) if identity.startswith("span:") else None
    if span:
        if separator or span.stream != "stdout":
            raise ContractViolation("EVIDENCE_SPAN_INVALID")
        identity = f"ev:{span.observation_id}:raw-cli"
    records = {row.evidence_id: row for row in tx.evidence(case_id)}
    evidence = records.get(identity)
    source = tx.observation(case_id, evidence.observation_id) if evidence else None

    def allowed(observation):
        if observation.request is None:
            return False
        ReadPermissionPolicy.for_task(case.task).check(case.task, observation.request)
        return observation.matches_request(observation.request)

    evidence, source = resolve_evidence(
        case_id,
        "references",
        identity,
        evidence,
        source,
        epochs=epochs,
        strict_epochs=True,
        permitted=allowed,
    )
    if not observation_fresh(source, datetime.now(UTC)):
        raise ContractViolation("EVIDENCE_OBSERVATION_EXPIRED")
    if separator and version != evidence_pin(evidence):
        raise ContractViolation("EVIDENCE_VERSION_MISMATCH")
    if span:
        if not capture_within_projection(source):
            raise ContractViolation("EVIDENCE_ARCHIVE_OUTSIDE_PROJECTION")
        raw = next((item for item in source.raw_output_refs if item.stream == span.stream), None)
        if (
            raw is None
            or raw.digest != span.blob_digest
            or span.end_byte > raw.captured_bytes
            or source.raw_archive_status != "AVAILABLE"
        ):
            raise ContractViolation("EVIDENCE_ARCHIVE_UNAVAILABLE")
        if verify_archive:
            window = tx.raw_outputs(case_id).read_range(
                raw.digest,
                raw.captured_bytes,
                span.start_byte,
                span.end_byte,
                account=lambda _: None,
            )
            if sha256(window.data).hexdigest() != span.slice_digest:
                raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    elif not evidence.fact or evidence.fact.get("kind") == "raw_cli":
        raise ContractViolation("EVIDENCE_SUBSTANTIVE_BASIS_REQUIRED")
    return evidence, source, span


def material_delivered(tx, case_id, actor):
    """Host-confirmed model input, never a mere tool execution or queued projection."""
    delivered = set()
    for event in tx.diagnosis_events(case_id):
        if event.get("actor") != actor:
            continue
        if event["kind"] == "material_delivered":
            delivered.update(event["refs"])
        elif event["kind"] == "delivery":
            for sequence in event["confirmed"]:
                delivered.update(pin for pin in event["references"].get(str(sequence), ())
                                 if pin.startswith(("claim:", "hyp:", "topology:")))
    return delivered


def source_is_current(tx, case_id, pin):
    if not (pin.startswith("span:") or pin.startswith("ev:") and "@" in pin):
        return False
    try:
        evidence_source(tx, case_id, pin)
    except DomainError:
        return False
    return True


def response_sources(tx, case_id, actor, epochs, state, bind_version, *, topology_version=lambda ref: None):
    case = tx.get(case_id)
    received = material_delivered(tx, case_id, actor)

    names = tx.material_index(case_id)

    def bind_reference(reference, version, receipts, field, *, verify_archive=True, producer=None):
        # A shared Claim carries the original citation, not a grant to read its raw source.
        delivered = received
        if producer:
            party = tx.instances(case_id).get(producer.instance_handle)
            if not party or party["capability"] != producer.role:
                raise ContractViolation("INVALID_CITATION_PRODUCER")
            delivered = material_delivered(tx,case_id,producer.instance_handle)
        reference = names.get(reference, reference)
        candidates = [
            pin
            for pin in delivered
            if pin == reference or pin.startswith("ev:") and pin.partition("@")[0] == reference
        ]
        if version is not None:
            expected = reference if reference == version else f"{reference}@{version}"
            candidates = [pin for pin in candidates if pin == expected]
        if len(candidates) != 1:
            raise ContractViolation("DIAGNOSIS_BASIS_NOT_DELIVERED")
        evidence, observation, span = evidence_source(
            tx,
            case_id,
            candidates[0],
            epochs=epochs,
            verify_archive=verify_archive,
        )
        if producer and span and span.receipt_id not in receipts:
            raise ContractViolation("INVALID_CITATION_RECEIPT")
        binding = bind_source(evidence, observation, span)
        return span.span_id if span else evidence.evidence_id, binding, receipts

    def bind_basis(reference, field):
        return bind_decision_basis(
            reference, field, state=state, bind_version=bind_version, bind_source=bind_reference,
            topology_version=topology_version,
        )

    def bind_anchor(anchor, hypothesis, field):
        _, binding, _ = bind_reference(
            anchor.evidence, None, (), field, verify_archive=anchor.fault_kind != "MISSING"
        )
        source = tx.observation(case_id, binding.observation_id)
        if source is None or source.device.casefold() != anchor.device.casefold():
            raise ContractViolation("CONFIGURATION_ANCHOR_DEVICE_MISMATCH")
        config = is_configuration_source(source, binding.origin is EvidenceOrigin.EXPLICIT_CONFIG)
        if config != (anchor.kind == "CONFIGURATION"):
            raise ContractViolation("CONFIGURATION_ANCHOR_WRONG_SOURCE")
        if config and (
            not epochs.config_epoch or binding.version.config_epoch != epochs.config_epoch
        ):
            raise ContractViolation("CONFIGURATION_ANCHOR_STALE")

        def issue(code, attribute, *_, guidance):
            return ReferenceIssue(
                "CONFIGURATION_ANCHOR",
                code,
                f"{field}.{attribute}",
                anchor.evidence,
                guidance=guidance,
            )

        span = binding.span
        raw = next((item for item in source.raw_output_refs if item.stream == "stdout"), None)
        scope_name, scope_range, contribution = anchor.object, None, anchor.entry
        if anchor.fault_kind == "MISSING":
            windows = (
                item
                for ref in received
                if ref.startswith("span:") and (item := tx.span(case_id, ref)) is not None
            )
            scope, interface = bind_missing_entry(
                anchor,
                binding,
                source,
                field,
                config_epoch=epochs.config_epoch,
                delivered_spans=windows,
                read_capture=lambda digest, size: tx.raw_outputs(case_id).read_capture(
                    digest,
                    size,
                    account=lambda _: None,
                ),
            )
            scope_name, scope_range = scope.path, (scope.start, scope.end)
            spec = anchor.expected_spec
            assert spec is not None
            contribution = f"Explicit {spec.match} absent: {' '.join(spec.tokens)}"
        else:
            lines = None
            if span is not None:
                assert raw is not None
                raw_store = tx.raw_outputs(case_id)

                def window(start, end):
                    return replace(
                        raw_store.read_range(
                            raw.digest, raw.captured_bytes, start, end, account=lambda _: None
                        ),
                        ref=raw,
                    )

                lines = cited_lines(span, window)
            interface = match_config_entry(
                anchor,
                source,
                config=config,
                lines=lines,
                blocks=binding.config_path.blocks if binding.config_path else (),
                issue=issue,
            )
        assert contribution is not None
        fault_port = anchor.fault_port
        output = case.task.output_spec
        if output is not None and output.fault_reasons_by_locator:
            locators = scoring_locators(output, anchor.fault_reason)
            if interface and (
                locators.keys() == {"fault-port"} or "fault-port" in locators and fault_port
            ):
                if fault_port and fault_port.casefold() != interface.casefold():
                    raise ContractViolation("CTBENCH_ANSWER_FIELDS")
                fault_port = interface
        return FaultAnchor(
            hypothesis_ref=hypothesis,
            kind=anchor.kind,
            device=source.device,
            localization=f"{scope_name} / {contribution}"[:1600],
            evidence_ref=binding.evidence_id,
            span_ref=span.span_id if span else None,
            contribution=contribution[:1600],
            destination=anchor.destination,
            fault_port=fault_port,
            fault_reason=anchor.fault_reason,
            fault_kind=anchor.fault_kind,
            expected_spec=anchor.expected_spec,
        ), binding.model_copy(
            update={
                "anchor_object": scope_name,
                "anchor_entry": anchor.entry,
                "fault_kind": anchor.fault_kind,
                "expected_spec": anchor.expected_spec,
                "scope_range": scope_range,
            }
        )

    return bind_basis, bind_anchor
