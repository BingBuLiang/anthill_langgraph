"""Resolve and bind lawful sources to Result citations under the Case transaction."""

from collections import defaultdict
from datetime import UTC, datetime
from functools import lru_cache

from anthill.case.decision_basis import bind_decision_basis, bind_source
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.anchors import capture_for, verify_slice
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.evidence.read_reuse import observation_fresh
from anthill.host.epochs import current_epochs
from anthill.host.evidence_access import authorized_stdout
from anthill.host.history import delivery_receipt, material_delivered


def evidence_source(tx, case_id, ref, *, epochs=None, verify_archive=True, read_capture=None):
    """Resolve a current immutable stdout range. A source ID alone confers no delivery."""
    span = tx.span(case_id, ref)
    if not span or span.stream != "stdout" or span.span_id != ref:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    source = tx.observation(case_id, span.observation_id)
    if not authorized_stdout(tx.get(case_id),source):
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    if not source.matches_epochs(current_epochs(tx, case_id)) or (
        epochs and not source.matches_epochs(epochs)
    ):
        raise ContractViolation("EVIDENCE_VERSION_MISMATCH")
    if not observation_fresh(source, datetime.now(UTC)):
        raise ContractViolation("EVIDENCE_OBSERVATION_EXPIRED")
    raw = capture_for(source, span)
    if verify_archive:
        if read_capture is None:
            archive = tx.raw_outputs(case_id)
            data = archive.read_range(
                raw.digest, raw.captured_bytes, span.start_byte, span.end_byte
            ).data
        else:
            data = read_capture(raw.digest, raw.captured_bytes)[span.start_byte:span.end_byte]
        verify_slice(span, data)
    return source, span


def source_is_current(tx, case_id, pin, *, lookup=None):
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
    tx,
    case_id,
    actor,
    epochs,
    state,
    bind_version,
    *,
    topology_version=lambda ref: None,
    validation=None,
):
    lookup, read_capture = (
        validation if validation is not None else validation_sources(tx, case_id, epochs)
    )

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
        receipt = delivery_receipt(tx, case_id, reader, reference)
        if not receipt or version not in (None, reference) or reference not in received(reader):
            if producer:
                raise ReferenceIssue(
                    "CLAIM",
                    "SOURCE_NOT_DELIVERED",
                    field,
                    "",
                    guidance="The Claim source lacks a confirmed delivery to its original producer.",
                )
            raise ReferenceIssue(
                "DIAGNOSIS_BASIS",
                "NOT_DELIVERED",
                field,
                reference,
                guidance="Use a source actually delivered for this citation.",
            )
        if producer and receipt not in receipts:
            raise ContractViolation("INVALID_CITATION_RECEIPT")
        binding = bind_source(*lookup(reference)).model_copy(update={"citation_actors": (reader,)})
        return reference, binding, (receipt,)

    adopted = {}

    def bind_basis(reference, field):
        if reference not in adopted:
            adopted[reference] = bind_decision_basis(
                reference,
                field,
                state=state,
                bind_version=bind_version,
                bind_source=bind_reference,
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
            issue(
                "DEVICE_REQUIRED",
                "device",
                "Name the fault device when the usable sources are not unique.",
            )
        key = next(iter(rows)) if device is None else device.casefold()
        if key not in rows:
            issue("DEVICE_MISMATCH", "device", "Use a device identified by the cited sources.")
        material = rows[key]
        config = [(source, leaf) for source, leaf in material if is_configuration_source(source)]
        if location.fault_kind == "OPERATIONAL":
            eligible = len(config) < len(material)
        else:
            config = [
                (source, leaf)
                for source, leaf in config
                if epochs.config_epoch and leaf.version.config_epoch == epochs.config_epoch
            ]
            eligible = bool(config)
        if not eligible:
            issue(
                "WRONG_SOURCE",
                "references",
                "Cite current material of the selected fault type on this device.",
            )

        if location.fault_kind == "MISSING":
            # Completeness is checked for one actual reader and source, not a union of
            # different captures or access rights. An adopted Claim is not a raw grant.
            views = defaultdict(list)
            captured = {}
            for source, leaf in config:
                for reader in leaf.citation_actors:
                    view = (source.observation_id, leaf.span.blob_digest, reader)
                    views[view].append(leaf.span)
                    captured[view] = source
            if not any(
                complete_configuration_coverage(
                    captured[view],
                    spans,
                    epochs.config_epoch,
                    read_capture,
                )
                for view, spans in views.items()
            ):
                issue(
                    "SCOPE_INCOMPLETE",
                    "references",
                    "Cite confirmed spans covering one proven complete configuration capture.",
                )

        return location.model_copy(update={"device": material[0][0].device}), bounds

    return bind_basis, bind_location
