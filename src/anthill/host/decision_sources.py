"""Resolve and bind lawful sources to Result citations under the Case transaction."""

from collections import defaultdict
from functools import lru_cache
from datetime import UTC, datetime
from hashlib import sha256

from anthill.case.decision_basis import bind_decision_basis
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.evidence.epochs import current_epochs
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.capture import capture_within_projection, is_configuration_source
from anthill.evidence.decision_basis import bind_source
from anthill.evidence.observation_records import observation_fresh
from anthill.evidence.references import ReferenceIssue, evidence_pin, resolve_evidence
from anthill.evidence.status import EvidenceOrigin
from anthill.host.history import material_delivered
from anthill.host.permissions import ReadPermissionPolicy


def evidence_source(tx, case_id, ref, *, epochs=None, verify_archive=True, read_capture=None):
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
            data = (
                read_capture(raw.digest, raw.captured_bytes)[span.start_byte:span.end_byte]
                if read_capture is not None else tx.raw_outputs(case_id).read_range(
                    raw.digest, raw.captured_bytes, span.start_byte, span.end_byte,
                    account=lambda _: None,
                ).data
            )
            if sha256(data).hexdigest() != span.slice_digest:
                raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    elif not evidence.fact or evidence.fact.get("kind") == "raw_cli":
        raise ContractViolation("EVIDENCE_SUBSTANTIVE_BASIS_REQUIRED")
    return evidence, source, span


def source_is_current(tx, case_id, pin, *, lookup=None):
    if not (pin.startswith("span:") or pin.startswith("ev:") and "@" in pin):
        return False
    try:
        lookup(pin) if lookup is not None else evidence_source(tx, case_id, pin)
    except DomainError:
        return False
    return True


def validation_sources(tx, case_id, epochs):
    """Reuse verified bytes within a Result check, never across transactions."""
    @lru_cache(maxsize=8)
    def read_capture(digest, size):
        return tx.raw_outputs(case_id).read_capture(digest, size, account=lambda _: None)

    @lru_cache(maxsize=128)
    def lookup(pin):
        return evidence_source(tx, case_id, pin, epochs=epochs, read_capture=read_capture)

    return lookup, read_capture


def response_sources(
    tx, case_id, actor, epochs, state, bind_version, *, topology_version=lambda ref: None,
    validation=None,
):
    lookup, read_capture = validation if validation is not None else validation_sources(tx, case_id, epochs)
    names = tx.material_index(case_id)

    @lru_cache(maxsize=None)
    def received(reader):
        return material_delivered(tx, case_id, reader)

    def bind_reference(reference, version, receipts, field, *, producer=None):
        reader = actor
        if producer:
            reader = producer.instance_handle
            party = tx.instances(case_id).get(reader)
            if not party or party["capability"] != producer.role:
                raise ContractViolation("INVALID_CITATION_PRODUCER")
        reference = names.get(reference, reference)
        candidates = [
            pin for pin in received(reader)
            if pin == reference or (pin.startswith("ev:") and pin.partition("@")[0] == reference)
        ]
        if version is not None:
            expected = reference if reference == version else f"{reference}@{version}"
            candidates = [pin for pin in candidates if pin == expected]
        if len(candidates) != 1:
            if producer:
                raise ReferenceIssue(
                    "CLAIM", "SOURCE_NOT_DELIVERED", field, "",
                    guidance="The Claim source lacks a confirmed delivery to its original producer.",
                )
            raise ReferenceIssue(
                "DIAGNOSIS_BASIS", "NOT_DELIVERED", field, reference,
                guidance="Use a source actually delivered for this citation.",
            )
        evidence, observation, span = lookup(candidates[0])
        if producer and span and span.receipt_id not in receipts:
            raise ContractViolation("INVALID_CITATION_RECEIPT")
        binding = bind_source(evidence, observation, span).model_copy(update={"citation_actors": (reader,)})
        return candidates[0], binding, receipts

    adopted = {}

    def bind_basis(reference, field):
        if reference not in adopted:
            adopted[reference] = bind_decision_basis(
                reference, field, state=state, bind_version=bind_version, bind_source=bind_reference,
                topology_version=topology_version,
            )
        return adopted[reference]

    def bind_location(location, field):
        device = location.device
        bounds = tuple(
            bind_basis(ref, f"{field}.references[{i}]") for i, ref in enumerate(location.references)
        )
        rows = {}
        for leaf in (leaf for binding in bounds for leaf in binding.sources):
            observation = tx.observation(case_id, leaf.observation_id)
            if observation.payload.get("cli_status") not in {"COMMAND_ERROR", "EMPTY_OUTPUT"}:
                rows.setdefault(observation.device.casefold(), []).append((observation, leaf))

        def issue(code, key, guidance):
            raise ReferenceIssue("FAULT_LOCATION", code, f"{field}.{key}", "", guidance=guidance)

        if device is None and len(rows) != 1:
            issue("DEVICE_REQUIRED", "device", "Name the fault device when the usable sources are not unique.")
        key = next(iter(rows)) if device is None else device.casefold()
        if key not in rows:
            issue("DEVICE_MISMATCH", "device", "Use a device identified by the cited sources.")
        material = rows[key]
        config = [
            (source, leaf) for source, leaf in material
            if is_configuration_source(source, leaf.origin is EvidenceOrigin.EXPLICIT_CONFIG)
        ]
        if location.fault_kind == "OPERATIONAL":
            eligible = len(config) < len(material)
        else:
            config = [(source, leaf) for source, leaf in config if epochs.config_epoch
                      and leaf.version.config_epoch == epochs.config_epoch]
            eligible = bool(config)
        if not eligible:
            issue("WRONG_SOURCE", "references", "Cite current material of the selected fault type on this device.")

        if location.fault_kind == "MISSING":
            # Completeness is checked for one actual reader and source, not a union of
            # different captures or access rights. An adopted Claim is not a raw grant.
            views = defaultdict(list)
            captured = {}
            for source, leaf in config:
                if leaf.span is None:
                    continue
                for reader in leaf.citation_actors:
                    view = (source.observation_id, leaf.span.blob_digest, reader)
                    views[view].append(leaf.span)
                    captured[view] = source
            if not any(complete_configuration_coverage(
                captured[view], spans, epochs.config_epoch, read_capture,
            ) for view, spans in views.items()):
                issue("SCOPE_INCOMPLETE", "references",
                      "Cite confirmed spans covering one proven complete configuration capture.")

        return location.model_copy(update={"device": material[0][0].device}), bounds

    return bind_basis, bind_location
