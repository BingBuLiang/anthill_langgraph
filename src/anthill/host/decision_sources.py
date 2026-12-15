"""Resolve and bind lawful sources to Result citations under the Case transaction."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, lru_cache

from anthill.case.result import ResultBasisBinding, SourceBinding
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.anchors import stdout_source, verify_source
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.host.epochs import current_epochs
from anthill.host.evidence_access import authorized_stdout
from anthill.host.history import delivery_receipt, material_delivered
from anthill.reasoning.provenance import claim_ancestry
from anthill.reasoning.records import BoundRef


def evidence_source(tx, case_id, ref, *, epochs=None, verify_archive=True, read_capture=None):
    """Resolve a current immutable stdout range. A source ID alone confers no delivery."""
    source, span = stdout_source(tx, case_id, ref)
    if not authorized_stdout(tx.get(case_id), source):
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    if not source.matches_epochs(current_epochs(tx, case_id)) or (
        epochs and not source.matches_epochs(epochs)
    ):
        raise ContractViolation("EVIDENCE_VERSION_MISMATCH")
    verify_source(tx, case_id, source, span, verify_archive=verify_archive, read_capture=read_capture)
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


@dataclass(frozen=True)
class Citation:
    reference: str
    sources: tuple[SourceBinding, ...]
    claims: tuple[BoundRef, ...] = ()


def merge_source(previous, source):
    if previous is None:
        return source
    return source.model_copy(update={
        field: tuple(dict.fromkeys((*getattr(previous, field), *getattr(source, field))))
        for field in ("citation_receipt_ids", "citation_actors", "claims")
    })


def bind_decision_basis(
    reference: str,
    field: str,
    *,
    state,
    bind_version: Callable,
    bind_source: Callable,
    topology_version: Callable = lambda ref: None,
) -> Citation:
    """Resolve current exact Claim and Evidence citations."""
    claims = ()
    pending = [(reference, None, (), (), None)]
    sources: dict[str, SourceBinding] = {}
    if claim := state.claims.get(canonical_ref(reference)):
        bind_version(reference, field, claim.version, "CLAIM")
        ancestry = claim_ancestry(state, BoundRef(ref=claim.ref, version=claim.version),
                                  topology_version, field, reference)
        claims = ancestry.claims
        pending = [
            (r.source.ref, r.source.version, (r.target,), r.citation_receipt_ids, r.producer)
            for r in ancestry.relations
            if r.source in ancestry.evidence
        ]
    for ref, version, source_claims, cited_receipts, producer in pending:
        source_key, binding, cited_receipts = bind_source(
            ref, version, cited_receipts, field, producer=producer
        )
        sources[source_key] = merge_source(sources.get(source_key), binding.model_copy(
            update={"citation_receipt_ids": tuple(cited_receipts), "claims": source_claims}
        ))
    if not sources:
        raise ReferenceIssue(
            "CLAIM",
            "NO_EVIDENCE_BASIS",
            field,
            reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return Citation(
        reference=reference,
        claims=claims,
        sources=tuple(sources.values()),
    )


def freeze_result_sources(bindings: list[Citation]):
    """Freeze each exact source once and index Claim/basis citations into it."""
    sources: dict[str, SourceBinding] = {}
    indexes: dict[str, ResultBasisBinding] = {}
    for binding in bindings:
        keys = []
        for source in binding.sources:
            key = source.span.span_id
            keys.append(key)
            sources[key] = merge_source(sources.get(key), source)
        prior = indexes.get(binding.reference)
        indexes[binding.reference] = ResultBasisBinding(
            reference=binding.reference,
            claims=tuple(dict.fromkeys((*(prior.claims if prior else ()), *binding.claims))),
            source_refs=tuple(dict.fromkeys((*(prior.source_refs if prior else ()), *keys))),
        )
    for reference, index in indexes.items():
        if reference.startswith("E"):
            claims = tuple(dict.fromkeys(
                pin for key in index.source_refs for pin in sources[key].claims
            ))
            if claims:
                indexes[reference] = index.model_copy(update={"claims": claims})
    return sources, tuple(indexes.values())


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        operation=source.operation, version=source.version, span=span,
    )
