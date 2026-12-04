"""Admit one Scoping cognition delta against the current authorized view."""

from collections.abc import Callable, Collection
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from anthill.case.context import add_context_needs
from anthill.case.evidence_access import EvidenceAccess
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scopes import ContextNeedProposal
from anthill.contracts.scoping_discovery import (
    DiscoveryBasis,
    DiscoveryKind,
    DiscoveryNeedProposal,
    DiscoveryRecord,
    DiscoverySource,
    DiscoveryUpdate,
)
from anthill.evidence.ledger import source_observation_ids
from anthill.verification.objects import validate_object

if TYPE_CHECKING:
    from anthill.case.orchestration.session import DiagnosisSession
    from anthill.case.sqlite_store import DomainTransaction


def _ref(prefix: str, *identity: object) -> str:
    encoded = dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{prefix}:{sha256(encoded.encode()).hexdigest()[:32]}"


def _identity(proposed: ObjectRef) -> ObjectRef:
    # Optional namespacing dimensions distinguish overlapping administrative domains.
    qualifiers = {
        ObjectType.VLAN: ("bridge_domain",),
        ObjectType.VRRP_INSTANCE: ("vrf",),
        ObjectType.BGP_PEER: ("instance",),
    }.get(proposed.object_type, ())
    primary = {key: value for key, value in proposed.identity.items() if key not in qualifiers}
    validated = validate_object(ObjectRef(object_type=proposed.object_type, identity=primary))
    identity = {
        name: str(value) for name, value in validated.model_dump(mode="json").items()
        if name in primary and value is not None
    }
    identity["device"] = identity["device"].upper()
    identity.update({key: proposed.identity[key] for key in qualifiers if key in proposed.identity})
    return ObjectRef(object_type=proposed.object_type, identity=identity)


def commit_discovery_update(
    session: "DiagnosisSession",
    update: DiscoveryUpdate,
    *,
    access: EvidenceAccess | None,
    delivered_evidence: Collection[str],
    visible: Collection[DiscoveryRecord],
    devices: Collection[str],
    permits: Callable[[ObservationRecord], bool],
    delegation_id: str,
) -> dict[str, JsonValue]:
    if session.store is None:
        raise ContractViolation("DISCOVERY_STORE_UNAVAILABLE")
    view = session.network_context
    context = session.case_context
    existing = {row.ref: row for row in view.discoveries}
    available = {row.ref: row for row in visible}
    objects = {
        row.object_refs[0]: row.objects[0] for row in visible if row.kind == "OBJECT"
    }
    staged: dict[str, DiscoveryRecord] = {}
    aliases: dict[str, str] = {}
    revised = {row.revises for row in view.discoveries if row.revises is not None}
    root_index = {row.observation_id: row for row in session.committed_observations}
    active = {row.evidence_id: row for row in session.ledger.active_for_case(view.case_id)}
    sources: dict[str, DiscoverySource] = {}
    new_needs: list[str] = []

    def bind(alias: str | None, ref: str, field: str) -> None:
        if alias is None:
            return
        if not alias.startswith("local:") or alias == "local:" or alias in aliases:
            raise ContractViolation(f"DISCOVERY_INVALID_LOCAL_REF at {field}")
        aliases[alias] = ref

    def source(ref: str, field: str) -> DiscoverySource:
        if ref in sources:
            return sources[ref]
        record = active.get(ref)
        if record is not None and ref in delivered_evidence and record.fact.get("kind") != "raw_cli":
            roots = tuple(sorted(source_observation_ids((record,))))
            result = DiscoverySource(ref=ref, observation_refs=roots)
        elif access is not None and ref.startswith("span:"):
            try:
                span, root = access.resolve_span(ref, field, delivered=True)
            except (ContractViolation, PermissionDenied, UnsupportedCapability):
                raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}") from None
            result = DiscoverySource(
                ref=ref, observation_refs=(root.observation_id,), digest=span.slice_digest,
            )
        elif access is not None and (window := access.confirmed_stdout_receipt(ref)) is not None:
            coordinates = (window.start, window.end)
            result = DiscoverySource(
                ref=_ref("window", view.case_id, *window.locator, window.slice_digest),
                observation_refs=(window.observation_id,), digest=window.slice_digest,
                blob_digest=window.blob_digest, byte_range=coordinates,
            )
        else:
            raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}")
        for observation_ref in result.observation_refs:
            root = root_index.get(observation_ref)
            if (
                root is None or root.status is not ObservationStatus.SUCCEEDED or not permits(root)
                or root.payload.get("config_epoch") != session.epochs.config_epoch
                or root.payload.get("state_epoch") != session.epochs.state_epoch
            ):
                raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}")
        sources[ref] = result
        return result

    def basis(refs: Collection[str], field: str) -> tuple[DiscoverySource, ...]:
        materials = (source(ref, field) for ref in refs)
        canonical = {item.ref: item for item in materials}
        return tuple(canonical[ref] for ref in sorted(canonical))

    def object_refs(refs: Collection[str], field: str) -> tuple[str, ...]:
        canonical = tuple(dict.fromkeys(aliases.get(ref, ref) for ref in refs))
        if any(ref not in objects for ref in canonical):
            raise ContractViolation(f"DISCOVERY_OBJECT_REF_UNAVAILABLE at {field}")
        return canonical

    def antecedents(refs: Collection[str], field: str) -> tuple[DiscoveryRecord, ...]:
        canonical = tuple(dict.fromkeys(aliases.get(ref, ref) for ref in refs))
        for ref in canonical:
            if ref in revised or ref not in available or available[ref].withdrawn:
                raise ContractViolation(f"DISCOVERY_REF_UNAVAILABLE at {field}")
        return tuple(available[ref] for ref in canonical)

    def write(
        kind: DiscoveryKind, refs: tuple[str, ...], materials: tuple[DiscoverySource, ...],
        content: dict[str, JsonValue], field: str, proposal: DiscoveryBasis | None = None,
    ) -> str:
        anchors = tuple(objects[ref] for ref in refs)
        owner_devices = {anchor.identity["device"] for anchor in anchors}
        source_devices = {
            root_index[root].device.upper() for item in materials for root in item.observation_refs
        }
        if (
            not source_devices or not source_devices <= set(devices)
            or (owner_devices and not owner_devices.intersection(source_devices))
            or (kind in {"OBJECT", "ATTRIBUTE"} and source_devices != owner_devices)
        ):
            raise ContractViolation(f"DISCOVERY_SOURCE_OBJECT_MISMATCH at {field}")
        replaces = proposal.revises if proposal else None
        withdrawn = bool(proposal and proposal.withdraw)
        if proposal is not None:
            if proposal.polarity == "SCOPED_ABSENCE" and not (
                proposal.coverage_domain
                and all(
                    (record := active.get(item.ref)) is not None
                    and record.coverage.can_prove_absence(proposal.coverage_domain)
                    for item in materials
                )
            ):
                raise ContractViolation(f"DISCOVERY_ABSENCE_REQUIRES_SEMANTIC_COVERAGE at {field}")
            content.update(
                derivation=proposal.derivation, polarity=proposal.polarity,
                coverage_domain=proposal.coverage_domain, revision_reason=proposal.revision_reason,
            )
        ref = _ref(
            "discovery", view.case_id, kind, refs, content,
            [item.model_dump(mode="json") for item in materials],
            session.epochs.config_epoch, session.epochs.state_epoch, replaces, withdrawn,
        )
        if ref in existing or ref in staged:
            return ref
        if replaces:
            old = available.get(replaces)
            if (
                old is None or replaces in revised or old.kind != kind
                or old.object_refs != refs
                or (kind == "ATTRIBUTE" and old.content.get("name") != content.get("name"))
                or (kind == "RELATION" and old.content.get("relation_type") != content.get("relation_type"))
            ):
                raise ContractViolation(f"DISCOVERY_REVISION_TARGET_UNAVAILABLE at {field}")
            revised.add(replaces)
        row = DiscoveryRecord(
            ref=ref, kind=kind, object_refs=refs, objects=anchors, sources=materials, content=content,
            config_epoch=session.epochs.config_epoch, state_epoch=session.epochs.state_epoch,
            revision=view.revision + 1, delegation_id=delegation_id, revises=replaces,
            withdrawn=withdrawn, provenance="AGENT_PROPOSED", authority="EXPLORATORY",
        )
        staged[ref] = available[ref] = row
        return ref

    for index, item in enumerate(update.objects):
        field = f"objects[{index}]"
        try:
            identity = _identity(item.identity)
        except (ContractViolation, ValidationError) as exc:
            raise ContractViolation(f"DISCOVERY_INVALID_IDENTITY at {field}: {exc}") from None
        if identity.identity["device"] not in devices:
            raise ContractViolation(f"DISCOVERY_OBJECT_OUTSIDE_SCOPE at {field}")
        ref = _ref("obj", view.case_id, identity.model_dump(mode="json"))
        bind(item.ref, ref, field)
        objects[ref] = identity
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        write("OBJECT", (ref,), materials, {}, field)
        for number, attribute in enumerate(item.attributes):
            path = f"{field}.attributes[{number}]"
            write(
                "ATTRIBUTE", (ref,), basis(attribute.basis_refs, f"{path}.basis_refs"),
                {"name": attribute.name, "value": attribute.value, "modality": attribute.modality},
                path, attribute,
            )

    for index, item in enumerate(update.relations):
        field = f"relations[{index}]"
        refs = object_refs((item.source, item.target), field)
        spec = RELATION_SPECS[item.relation_type]
        if (
            len(refs) != 2 or objects[refs[0]].object_type not in spec.source_types
            or objects[refs[1]].object_type not in spec.target_types
        ):
            raise ContractViolation(f"DISCOVERY_RELATION_ENDPOINTS_INVALID at {field}")
        if not spec.directed:
            refs = tuple(sorted(refs))
        ref = write(
            "RELATION", refs, basis(item.basis_refs, f"{field}.basis_refs"),
            {"relation_type": item.relation_type.value, "modality": item.modality}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.candidates):
        field = f"candidates[{index}]"
        ref = write(
            "CANDIDATE", object_refs(item.object_refs, field), basis(item.basis_refs, f"{field}.basis_refs"),
            {"statement": item.statement, "uncertainty": item.uncertainty}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.leads):
        field = f"leads[{index}]"
        related = antecedents(item.discovery_refs, field)
        ref = write(
            "LEAD", object_refs(item.object_refs, field), basis(item.basis_refs, f"{field}.basis_refs"),
            {"statement": item.statement, "discovery_refs": [row.ref for row in related]}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.context_need_updates):
        field = f"context_need_updates[{index}]"
        if isinstance(item, DiscoveryNeedProposal):
            if any(not 0 <= number < len(session.case.task.goal.symptoms)
                   for number in item.related_symptom_indices):
                raise ContractViolation(f"DISCOVERY_NEED_SYMPTOM_UNAVAILABLE at {field}")
            anchors = object_refs(item.object_refs, field)
            hints = tuple(objects[ref].identity["device"] for ref in anchors)
            if any(hint.upper() in session.inventory.devices - set(devices)
                   for hint in item.related_object_hints):
                raise ContractViolation(f"DISCOVERY_NEED_OUTSIDE_SCOPE at {field}")
            proposal = ContextNeedProposal.model_validate({
                **item.model_dump(exclude={"ref", "object_refs"}),
                "related_object_hints": tuple(dict.fromkeys((*hints, *item.related_object_hints))),
            })
            addition = add_context_needs(context, (proposal,), source_refs=anchors)
            context = addition.context
            new_needs.extend(addition.added)
            bind(item.ref, (addition.added or addition.skipped)[0], field)
            continue
        need_ref = aliases.get(item.need_ref, item.need_ref)
        need = next((row for row in context.needs if row.need_id == need_ref), None)
        if need is None or need.terminal or (
            need.related_object_hints
            and any(hint.upper() in session.inventory.devices - set(devices)
                    for hint in need.related_object_hints)
        ):
            raise ContractViolation(f"DISCOVERY_NEED_UNAVAILABLE at {field}")
        related = antecedents(item.discovery_refs, field)
        if any(row.kind in {"LEAD", "NEED_ANSWER"} for row in related):
            raise ContractViolation(f"DISCOVERY_NEED_REQUIRES_STRUCTURE at {field}")
        refs = tuple(dict.fromkeys(ref for row in related for ref in row.object_refs))
        target_devices = {
            hint.upper() for hint in need.related_object_hints
            if hint.upper() in session.inventory.devices
        }
        answer_devices = {objects[ref].identity["device"] for ref in refs}
        if target_devices and (
            not target_devices.intersection(answer_devices)
            or (item.completeness == "ANSWERED" and not target_devices <= answer_devices)
        ):
            raise ContractViolation(f"DISCOVERY_NEED_TARGET_MISMATCH at {field}")
        by_ref = {item.ref: item for row in related for item in row.sources}
        write(
            "NEED_ANSWER", refs, tuple(by_ref[key] for key in sorted(by_ref)),
            {"need_ref": need.need_id, "answer": item.answer, "completeness": item.completeness,
             "discovery_refs": [row.ref for row in related]}, field,
        )

    mapping: dict[str, JsonValue] = dict(aliases)
    if not staged and not new_needs:
        return {"status": "NO_CHANGE", "refs": mapping, "network_revision": view.revision}

    def persist(tx: "DomainTransaction") -> None:
        if tx.get(view.case_id) != session.case or tx.network_view(view.case_id).revision != view.revision:
            raise ContractViolation("DISCOVERY_CONTEXT_CHANGED")
        all_sources = {item.ref: item for row in staged.values() for item in row.sources}
        session.require_current_read_context(
            tx, tuple(ref for ref in all_sources if ref.startswith("ev:")),
        )
        for item in all_sources.values():
            if item.ref.startswith("span:"):
                span = tx.span(view.case_id, item.ref)
                if span is None or span.slice_digest != item.digest:
                    raise ContractViolation("DISCOVERY_SPAN_CHANGED")
            if item.blob_digest is not None:
                root = tx.observation(view.case_id, item.observation_refs[0])
                if root is None or not any(
                    raw.stream == "stdout" and raw.digest == item.blob_digest
                    and item.byte_range is not None and item.byte_range[1] <= raw.captured_bytes
                    for raw in root.raw_output_refs
                ):
                    raise ContractViolation("DISCOVERY_WINDOW_CHANGED")
        tx.append_topology_discoveries(view.case_id, tuple(staged.values()), expected_revision=view.revision)
        if new_needs:
            tx.replace_context(context, session.case_context.revision)

    revision = view.revision + bool(staged)
    receipt: dict[str, JsonValue] = {
        "status": "COMMITTED", "refs": mapping, "committed_refs": list(staged),
        "new_need_refs": list(new_needs), "network_revision": revision,
    }
    session.trace.append(
        "scoping_discovery_committed", {**receipt, "delegation_id": delegation_id}, commit=persist,
    )
    session.network_context = view.model_copy(update={
        "revision": revision, "discoveries": (*view.discoveries, *staged.values()),
    })
    session.case_context = context
    return receipt
