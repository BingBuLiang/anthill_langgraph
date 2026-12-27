"""Resolve and bind lawful sources to Result citations under the Case transaction."""

from hashlib import sha256
from json import dumps

from anthill.case.result import (
    Citation,
    DiagnosisDecision,
    freeze_result_sources,
    merge_source,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.observations import ObservationOrigin
from anthill.evidence.sources import bind_source, validation_sources
from anthill.host.history import delivery_receipt
from anthill.reasoning.provenance import bind_decision_basis


def response_sources(
    tx,
    case_id,
    actor,
    state,
    bind_version,
    *,
    topology_version=lambda ref: None,
    validation=None,
):
    lookup = validation if validation is not None else validation_sources(tx, case_id)

    def bind_reference(reference, version, receipts, field, *, producer=None):
        reader = actor
        if producer:
            reader = producer.instance_handle
            party = tx.instances(case_id).get(reader)
            if not party or party["capability"] != producer.role:
                raise ContractViolation("INVALID_CITATION_PRODUCER")
        receipt = delivery_receipt(tx, case_id, reader, reference)
        # Only Evidence leaves reach this point. Claim versions are bound separately.
        if (not reference.startswith("E") or version not in (None, reference)
                or not tx.span(case_id, reference) or (producer and receipts and not receipt)):
            if producer:
                raise ReferenceIssue(
                    "CLAIM",
                    "SOURCE_NOT_DELIVERED",
                    field,
                    "",
                    guidance="Check the Claim source and any recorded delivery to its producer.",
                )
            raise ReferenceIssue(
                "DIAGNOSIS_BASIS",
                "NOT_DELIVERED",
                field,
                reference,
                guidance="Use a valid Evidence ID or a delivered grounded Claim version.",
            )
        if producer and receipts and receipts != (receipt,):
            raise ContractViolation("INVALID_CITATION_RECEIPT")
        # Never backfill an earlier Claim edge with a later inspection.
        ids = receipts if producer else ((receipt,) if receipt else ())
        return bind_source(*lookup(reference)).model_copy(
            update={"citation_actors": (reader,), "citation_receipt_ids": ids}
        )

    adopted = {}

    def bind_basis(reference, field):
        if reference not in adopted:
            claims, pending = bind_decision_basis(
                reference,
                field,
                state=state,
                bind_version=bind_version,
                topology_version=topology_version,
            )
            sources = {}
            for ref, version, grounded, receipts, producer in pending:
                binding = bind_reference(ref, version, receipts, field, producer=producer)
                source = binding.model_copy(update={"claims": grounded})
                sources[ref] = merge_source(sources.get(ref), source)
            adopted[reference] = Citation(reference, tuple(sources.values()), claims)
        return adopted[reference]

    def bind_location(location, field):
        device = location.device
        bounds = tuple(
            bind_basis(ref, f"{field}.references[{i}]") for i, ref in enumerate(location.references)
        )
        rows = {}
        for leaf in (leaf for binding in bounds for leaf in binding.sources):
            observation, _ = lookup(leaf.span.span_id)
            if observation.status == "SUCCEEDED":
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
        required = "observed state" if location.fault_kind == "OPERATIONAL" else "configuration evidence"
        if key not in rows:
            devices = ", ".join(group[0][0].device for group in rows.values()) or "none"
            issue(
                "DEVICE_MISMATCH", "device",
                f"{field}.sources contains no successful observation from '{device}'. "
                f"Observed devices: {devices}. If '{device}' is the fault device, cite {required} "
                f"from it in {field}.sources for {location.fault_kind}, directly or via a delivered Claim. "
                f"Otherwise correct {field}.device.",
            )
        material = rows[key]
        config = [(source, leaf) for source, leaf in material if is_configuration_source(source)]
        if location.fault_kind == "OPERATIONAL":
            eligible = any(source.origin is ObservationOrigin.OBSERVED_STATE for source, _ in material)
        else:
            eligible = bool(config)
        if not eligible:
            issue(
                "WRONG_SOURCE",
                "references",
                f"{field}.sources includes observations from '{material[0][0].device}' but no "
                f"{required} from that device. For {location.fault_kind}, cite {required} "
                f"from this device directly or via a delivered Claim in {field}.sources.",
            )

        return location.model_copy(update={"device": material[0][0].device}), bounds

    return bind_basis, bind_location


def result_snapshot(case_id, actor, action, locations, mechanisms, reports, structures, citations, current, adopted):
    complete = action.kind == "CONCLUDE"
    sources, index = freeze_result_sources(citations)
    if sources:
        limitation = ("Evidence records observations at their collection times; "
                      "the current configuration and state are not established by these observations.")
        action = action.model_copy(update={"limitations": tuple(dict.fromkeys((*action.limitations, limitation)))})
    proposal = action.model_dump(mode="json")
    if complete:
        proposal["locations"] = [row.model_dump(mode="json") for row in locations]
    # Later inspection may add a receipt without changing the cited source.
    pins = {key: source.model_dump(mode="json", exclude={"citation_receipt_ids"})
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
        relation_refs=action.relation_refs if complete else (), basis_bindings=index,
        limitations=action.limitations, unresolved=action.unresolved,
        follow_up=None if complete else action.follow_up,
    )
    return proposal, fingerprint, snapshot, sources
