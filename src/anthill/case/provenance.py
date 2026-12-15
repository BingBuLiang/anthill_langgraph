"""Resolve and bind lawful sources to Result citations under the Case transaction."""

from collections import defaultdict
from functools import cache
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
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.evidence.sources import bind_source, validation_sources
from anthill.host.history import delivery_receipt, material_delivered
from anthill.reasoning.provenance import bind_decision_basis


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

    @cache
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
        return bind_source(*lookup(reference)).model_copy(
            update={"citation_actors": (reader,), "citation_receipt_ids": (receipt,)}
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
            observation = tx.observation(case_id, leaf.span.observation_id)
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


def result_snapshot(case_id, actor, action, locations, mechanisms, reports, structures, citations, current, adopted):
    complete = action.kind == "CONCLUDE"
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
