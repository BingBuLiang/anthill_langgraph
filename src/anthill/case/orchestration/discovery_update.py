"""Admit one Scoping cognition delta against the current authorized view."""

import re
from collections.abc import Callable, Collection
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from anthill.case.context import add_context_needs
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.need_evaluation import NeedEvaluationContext, evaluate_context_need
from anthill.case.references import ReferenceIssue
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scopes import ContextNeedKind, ContextNeedProposal
from anthill.contracts.scoping_discovery import (
    LOCAL_DISCOVERY_IDENTITIES,
    DiscoveryBasis,
    DiscoveryKind,
    DiscoveryNeedProposal,
    DiscoveryRecord,
    DiscoverySource,
    DiscoveryUpdate,
)
from anthill.evidence.ledger import source_observation_ids
from anthill.verification.objects import IncompleteObjectIdentity, validate_object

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
    deferred_aliases: dict[str, str] = {}
    deferred: list[JsonValue] = []
    revised = {row.revises for row in view.discoveries if row.revises is not None}
    root_index = {row.observation_id: row for row in session.committed_observations}
    active = {row.evidence_id: row for row in session.ledger.active_for_case(view.case_id)}
    sources: dict[str, DiscoverySource] = {}
    new_needs: list[str] = []

    def check_alias(alias: str | None, field: str) -> None:
        if alias is None:
            return
        if (
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", alias) or alias == "current_goal"
            or alias in aliases or alias in deferred_aliases
        ):
            raise ContractViolation(f"DISCOVERY_INVALID_LOCAL_REF at {field}.ref")

    def bind(alias: str | None, ref: str, field: str) -> None:
        check_alias(alias, field)
        if alias is not None:
            aliases[alias] = ref

    def defer(field: str, alias: str | None, kind: str, **reason: JsonValue) -> None:
        check_alias(alias, field)
        if alias is not None:
            deferred_aliases[alias] = kind
        deferred.append({"path": field, **({"ref": alias} if alias else {}), **reason})

    def current_root(root: ObservationRecord | None) -> bool:
        return (
            root is not None and root.case_id == view.case_id
            and root.status is ObservationStatus.SUCCEEDED and permits(root)
            and root.payload.get("config_epoch") == session.epochs.config_epoch
            and root.payload.get("state_epoch") == session.epochs.state_epoch
        )

    def source(ref: str, field: str) -> DiscoverySource:
        if ref in sources:
            return sources[ref]
        record = active.get(ref) if ref.startswith("ev:") else None
        try:
            if record is not None and ref in delivered_evidence and record.fact.get("kind") != "raw_cli":
                roots = tuple(sorted(source_observation_ids((record,))))
                result = DiscoverySource(ref=ref, observation_refs=roots)
                if isinstance(digest := record.fact.get("archive_digest"), str):
                    if (
                        access is None or not access.projection_is_current(record)
                        or not access.permits_discovery_window(record.observation_id, digest)
                    ):
                        raise ContractViolation("DISCOVERY_CAPTURE_UNAVAILABLE")
                    result = DiscoverySource(
                        ref=ref, observation_refs=roots, blob_digest=digest, stream="stdout",
                    )
            elif access is not None and ref.startswith("span:"):
                span, root = access.resolve_span(ref, field, delivered=True)
                if not access.permits_discovery_window(root.observation_id, span.blob_digest):
                    raise ContractViolation("DISCOVERY_CAPTURE_UNAVAILABLE")
                result = DiscoverySource(
                    ref=ref, observation_refs=(root.observation_id,), digest=span.slice_digest,
                )
            elif access is not None and ref.startswith("obs:") and current_root(root_index.get(ref)):
                raw, ranges = access.discovery_delivery(ref)
                if not ranges:
                    raise ContractViolation("DISCOVERY_DELIVERY_UNAVAILABLE")
                result = DiscoverySource(
                    ref=ref, observation_refs=(ref,), blob_digest=raw.digest,
                    stream="stdout", delivered_ranges=ranges,
                )
            else:
                raise ContractViolation("DISCOVERY_REFERENCE_UNAVAILABLE")
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}") from None
        if not all(current_root(root_index.get(ref)) for ref in result.observation_refs):
            raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}")
        sources[ref] = result
        return result

    def basis(refs: Collection[str], field: str) -> tuple[DiscoverySource, ...]:
        materials = (source(ref, f"{field}[{i}]") for i, ref in enumerate(refs))
        return tuple(sorted(set(materials), key=lambda item: item.ref))

    def source_devices_for(materials: tuple[DiscoverySource, ...]) -> set[str]:
        return {
            root_index[root].device.upper() for item in materials for root in item.observation_refs
        }

    def infer_family(proposed: ObjectRef, materials: tuple[DiscoverySource, ...]) -> str | None:
        identity = proposed.identity
        number = identity["vrid"].lstrip("0")
        if "vrf" in identity or len(number) > 3 or not number.isascii() or not number.isdecimal():
            return None
        vrid = int(number)
        families: set[str] = set()
        for material in materials:
            record = active.get(material.ref)
            if record is None:
                continue
            root = root_index[record.observation_id]
            if root.operation != "READ_VRRP_STATUS" or root.device.upper() != identity["device"].upper():
                continue
            instances = record.fact.get("instances")
            if isinstance(instances, list):
                families.update(
                    family for entry in instances
                    if isinstance(entry, dict) and entry.get("interface") == identity["interface"]
                    and entry.get("vrid") == vrid
                    and isinstance(family := entry.get("family"), str)
                    and family in {"ipv4", "ipv6"}
                )
        return next(iter(families)) if len(families) == 1 else None

    def object_refs(refs: Collection[str], field: str) -> tuple[str, ...]:
        canonical = tuple(dict.fromkeys(aliases.get(ref, ref) for ref in refs))
        if any(ref not in objects for ref in canonical):
            raise ContractViolation(
                f"DISCOVERY_OBJECT_REF_UNAVAILABLE at {field}: "
                "Use a current obj: ID or an object alias declared in this update."
            )
        return canonical

    def antecedents(refs: Collection[str], field: str) -> tuple[DiscoveryRecord, ...]:
        rows = {}
        for index, ref in enumerate(refs):
            target = aliases.get(ref, ref)
            path = f"{field}.discovery_refs[{index}]"
            if target in objects:
                raise ReferenceIssue("DISCOVERY_REF", "OBJECT_NOT_RECORD", path, ref)
            if target in revised or target not in available or available[target].withdrawn:
                raise ContractViolation(f"DISCOVERY_REF_UNAVAILABLE at {path}")
            rows[target] = available[target]
        return tuple(rows.values())

    def record_sources(related: Collection[DiscoveryRecord]) -> tuple[DiscoverySource, ...]:
        # Preserve different confirmed ranges for the same observation.
        unique = dict.fromkeys(item for row in related for item in row.sources)
        return tuple(sorted(unique, key=lambda item: (item.ref, item.delivered_ranges)))

    def blockers(refs: Collection[str], *kinds: str) -> list[JsonValue]:
        return list(dict.fromkeys(ref for ref in refs if deferred_aliases.get(ref) in kinds))

    def write(
        kind: DiscoveryKind, refs: tuple[str, ...], materials: tuple[DiscoverySource, ...],
        content: dict[str, JsonValue], field: str, proposal: DiscoveryBasis | None = None,
    ) -> str:
        anchors = tuple(objects[ref] for ref in refs)
        owner_devices = {anchor.identity["device"] for anchor in anchors}
        source_devices = source_devices_for(materials)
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
            [
                item.model_dump(
                    mode="json", exclude={"stream", "delivered_ranges"} if not item.stream else None,
                )
                for item in materials
            ],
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
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        proposed = ObjectRef(object_type=item.object_type, identity=item.identity)
        owner_devices = source_devices_for(materials)
        if "device" not in proposed.identity and proposed.object_type in LOCAL_DISCOVERY_IDENTITIES:
            if len(owner_devices) == 1:
                proposed = proposed.model_copy(update={"identity": {
                    **proposed.identity, "device": next(iter(owner_devices)),
                }})
        declared_device = proposed.identity.get("device")
        if declared_device is not None:
            if declared_device.upper() not in devices:
                raise ContractViolation(f"DISCOVERY_OBJECT_OUTSIDE_SCOPE at {field}")
            if owner_devices != {declared_device.upper()}:
                raise ContractViolation(f"DISCOVERY_SOURCE_OBJECT_MISMATCH at {field}")
        try:
            try:
                identity = _identity(proposed)
            except IncompleteObjectIdentity as exc:
                family = (
                    infer_family(proposed, materials)
                    if proposed.object_type is ObjectType.VRRP_INSTANCE
                    and exc.missing_keys == {"family"}
                    else None
                )
                if family is None:
                    raise exc from None
                identity = _identity(proposed.model_copy(update={
                    "identity": {**proposed.identity, "family": family},
                }))
        except IncompleteObjectIdentity as exc:
            for number, attribute in enumerate(item.attributes):
                path = f"{field}.attributes[{number}]"
                attribute_materials = (
                    basis(attribute.basis_refs, f"{path}.basis_refs") if attribute.basis_refs else materials
                )
                if declared_device and source_devices_for(attribute_materials) != {declared_device.upper()}:
                    raise ContractViolation(f"DISCOVERY_SOURCE_OBJECT_MISMATCH at {path}") from None
            missing_keys: list[JsonValue] = [key for key in sorted(exc.missing_keys)]
            defer(field, item.ref, "OBJECT", code="DISCOVERY_IDENTITY_INCOMPLETE",
                  missing_keys=missing_keys,
                  next_step="Resubmit with the listed identity keys from already delivered evidence.")
            continue
        except (ContractViolation, ValidationError) as exc:
            raise ContractViolation(f"DISCOVERY_INVALID_IDENTITY at {field}: {exc}") from None
        ref = _ref("obj", view.case_id, identity.model_dump(mode="json"))
        bind(item.ref, ref, field)
        objects[ref] = identity
        write("OBJECT", (ref,), materials, {}, field)
        for number, attribute in enumerate(item.attributes):
            path = f"{field}.attributes[{number}]"
            write(
                "ATTRIBUTE", (ref,), (
                    basis(attribute.basis_refs, f"{path}.basis_refs") if attribute.basis_refs else materials
                ),
                {"name": attribute.name, "value": attribute.value, "modality": attribute.modality},
                path, attribute,
            )

    for index, item in enumerate(update.relations):
        field = f"relations[{index}]"
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        for key in ("source", "target"):
            ref = getattr(item, key)
            if ref not in deferred_aliases and aliases.get(ref, ref) not in objects:
                raise ContractViolation(f"DISCOVERY_OBJECT_REF_UNAVAILABLE at {field}.{key}")
        blocked = blockers((item.source, item.target), "OBJECT")
        if blocked:
            object_refs([ref for ref in (item.source, item.target) if ref not in blocked], field)
            defer(field, item.ref, "DISCOVERY",
                  code="DISCOVERY_DEPENDENCY_DEFERRED", blocked_by=blocked)
            continue
        refs = object_refs((item.source, item.target), field)
        spec = RELATION_SPECS[item.relation_type]
        if (
            len(refs) != 2 or objects[refs[0]].object_type not in spec.source_types
            or objects[refs[1]].object_type not in spec.target_types
        ):
            actual = ", ".join(objects[ref].object_type.value for ref in refs)
            raise ContractViolation(
                f"DISCOVERY_RELATION_ENDPOINTS_INVALID at {field}: "
                f"{item.relation_type.value} requires two distinct endpoints "
                f"({spec.endpoint_signature()}). Received {actual}. "
                "Reference applicable objects of those types or keep the relationship open."
            )
        if not spec.directed:
            refs = tuple(sorted(refs))
        ref = write(
            "RELATION", refs, materials,
            {"relation_type": item.relation_type.value, "modality": item.modality}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.candidates):
        field = f"candidates[{index}]"
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        blocked = blockers(item.object_refs, "OBJECT")
        refs = object_refs(tuple(ref for ref in item.object_refs if ref not in blocked), field)
        if blocked:
            defer(field, item.ref, "DISCOVERY",
                  code="DISCOVERY_DEPENDENCY_DEFERRED", blocked_by=blocked)
            continue
        ref = write(
            "CANDIDATE", refs, materials,
            {"statement": item.statement, "uncertainty": item.uncertainty}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.leads):
        field = f"leads[{index}]"
        materials = basis(item.basis_refs, f"{field}.basis_refs") if item.basis_refs else ()
        explicit_refs = item.object_refs or ()
        blocked_objects = blockers(explicit_refs, "OBJECT")
        blocked_discoveries = blockers(item.discovery_refs, "DISCOVERY", "LEAD")
        related = antecedents(
            [ref for ref in item.discovery_refs if ref not in blocked_discoveries], field,
        )
        refs = object_refs(
            [ref for ref in explicit_refs if ref not in blocked_objects], f"{field}.object_refs",
        )
        if blocked_objects or blocked_discoveries:
            defer(field, item.ref, "LEAD", code="DISCOVERY_DEPENDENCY_DEFERRED",
                  blocked_by=blocked_objects + blocked_discoveries)
            continue
        refs = refs or object_refs(
            tuple(ref for row in related for ref in row.object_refs), f"{field}.discovery_refs",
        )
        materials = materials or record_sources(related)
        if not 1 <= len(refs) <= 8 or not materials:
            missing = "basis_refs" if not materials else "object_refs"
            raise ContractViolation(
                f"DISCOVERY_LEAD_REQUIRES_ANCHORS_AND_SOURCES at {field}.{missing}: "
                "Supply basis_refs with one to eight valid object_refs, or use discovery_refs "
                "that determine applicable anchors and sources."
            )
        ref = write(
            "LEAD", refs, materials,
            {"statement": item.statement, "discovery_refs": [row.ref for row in related]}, field, item,
        )
        bind(item.ref, ref, field)

    for index, item in enumerate(update.context_need_updates):
        field = f"context_need_updates[{index}]"
        if isinstance(item, DiscoveryNeedProposal):
            symptom_count = len(session.case.task.goal.symptoms)
            indices = item.related_symptom_indices or ((0,) if symptom_count == 1 else ())
            if not indices or any(number >= symptom_count for number in indices):
                raise ContractViolation(f"DISCOVERY_NEED_SYMPTOM_UNAVAILABLE at {field}.related_symptom_indices")
            blocked = blockers(item.object_refs, "OBJECT")
            anchors = object_refs([ref for ref in item.object_refs if ref not in blocked], field)
            if any(hint.upper() in session.inventory.devices - set(devices)
                   for hint in item.related_object_hints):
                raise ContractViolation(f"DISCOVERY_NEED_OUTSIDE_SCOPE at {field}")
            if blocked:
                defer(field, item.ref, "NEED",
                      code="DISCOVERY_DEPENDENCY_DEFERRED", blocked_by=blocked)
                continue
            hints = tuple(objects[ref].identity["device"] for ref in anchors)
            if not hints and len(devices) == 1:
                hints = tuple(devices)
            proposal = ContextNeedProposal.model_validate({
                **item.model_dump(exclude={"ref", "object_refs"}),
                "related_symptom_indices": indices,
                "related_object_hints": tuple(dict.fromkeys((*hints, *item.related_object_hints))),
            })
            addition = add_context_needs(context, (proposal,), source_refs=anchors)
            context = addition.context
            new_needs.extend(addition.added)
            bind(item.ref, (addition.added or addition.skipped)[0], field)
            continue
        need_ref = aliases.get(item.need_ref, item.need_ref)
        need = next((row for row in context.needs if row.need_id == need_ref), None)
        blocked_need = blockers((item.need_ref,), "NEED")
        if not blocked_need and (need is None or need.terminal or (
            need.related_object_hints
            and any(hint.upper() in session.inventory.devices - set(devices)
                    for hint in need.related_object_hints)
        )):
            raise ContractViolation(f"DISCOVERY_NEED_UNAVAILABLE at {field}")
        blocked_refs = blockers(item.discovery_refs, "DISCOVERY")
        if blockers(item.discovery_refs, "LEAD"):
            raise ContractViolation(f"DISCOVERY_NEED_REQUIRES_STRUCTURE at {field}")
        related = antecedents([ref for ref in item.discovery_refs if ref not in blocked_refs], field)
        if any(row.kind in {"LEAD", "NEED_ANSWER"} for row in related):
            raise ContractViolation(f"DISCOVERY_NEED_REQUIRES_STRUCTURE at {field}")
        if blocked_need or blocked_refs:
            defer(field, None, "NEED_ANSWER", code="DISCOVERY_DEPENDENCY_DEFERRED",
                  blocked_by=blocked_need + blocked_refs)
            continue
        assert need is not None
        if need.kind is ContextNeedKind.INTENT_CLARIFICATION:
            raise ContractViolation(
                f"DISCOVERY_NEED_REQUIRES_USER_INTENT at {field}.need_ref"
            )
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
        targets = {ref for ref in need.source_refs if ref.startswith("obj:")}
        if targets and (
            not targets.intersection(refs) or (item.completeness == "ANSWERED" and not targets <= set(refs))
        ):
            raise ContractViolation(f"DISCOVERY_NEED_TARGET_MISMATCH at {field}")
        materials = record_sources(related)
        completeness = item.completeness
        if completeness == "ANSWERED":
            assessment = evaluate_context_need(
                need, network_view=view, ledger=session.ledger, inventory=session.inventory,
                context=NeedEvaluationContext(
                    config_epoch=session.epochs.config_epoch, state_epoch=session.epochs.state_epoch,
                ),
            )
            if not assessment.sufficient or not set(assessment.supporting_refs) <= {
                source.ref for source in materials
            }:
                completeness = "PARTIAL"
        write(
            "NEED_ANSWER", refs, materials,
            {"need_ref": need.need_id, "answer": item.answer, "completeness": completeness,
             "discovery_refs": [row.ref for row in related]}, field,
        )

    mapping: dict[str, JsonValue] = dict(aliases)
    repair = {"deferred": deferred} if deferred else {}
    if not staged and not new_needs:
        return {"status": "NEEDS_CORRECTION" if deferred else "NO_CHANGE",
                "refs": mapping, "network_revision": view.revision, **repair}

    all_sources = record_sources(staged.values())

    def persist(tx: "DomainTransaction") -> None:
        if tx.get(view.case_id) != session.case or tx.network_view(view.case_id).revision != view.revision:
            raise ContractViolation("DISCOVERY_CONTEXT_CHANGED")
        evidence = tuple({item.ref for item in all_sources if item.ref.startswith("ev:")})
        session.require_current_read_context(tx, evidence)
        if any(tx.invalidations(view.case_id, ref) for ref in evidence):
            raise ContractViolation("DISCOVERY_EVIDENCE_CHANGED")
        for item in all_sources:
            for ref in item.observation_refs:
                if tx.observation(view.case_id, ref) != root_index[ref]:
                    raise ContractViolation("DISCOVERY_SOURCE_CHANGED")
            digest = item.blob_digest
            ranges = item.delivered_ranges or ((item.byte_range,) if item.byte_range else ())
            if item.ref.startswith("span:"):
                span = tx.span(view.case_id, item.ref)
                if (
                    span is None or span.slice_digest != item.digest or span.stream != "stdout"
                    or item.observation_refs != (span.observation_id,)
                ):
                    raise ContractViolation("DISCOVERY_SPAN_CHANGED")
                digest, ranges = span.blob_digest, ((span.start_byte, span.end_byte),)
            if digest is not None:
                origin = item.observation_refs[0]
                if tx.invalidations(view.case_id, f"ev:{origin}:raw-cli") or not any(
                    raw.stream == (item.stream or "stdout") and raw.digest == digest
                    and (ranges or item.ref.startswith("ev:"))
                    and all(0 <= start < end <= raw.captured_bytes for start, end in ranges)
                    for raw in root_index[origin].raw_output_refs
                ):
                    raise ContractViolation("DISCOVERY_WINDOW_CHANGED")
        tx.append_topology_discoveries(view.case_id, tuple(staged.values()), expected_revision=view.revision)
        if new_needs:
            tx.replace_context(context, session.case_context.revision)

    revision = view.revision + bool(staged)
    receipt: dict[str, JsonValue] = {
        "status": "PARTIAL" if deferred else "COMMITTED", "refs": mapping, "committed_refs": list(staged),
        "new_need_refs": list(new_needs), "network_revision": revision, **repair,
    }
    session.trace.append(
        "scoping_discovery_committed", {**receipt, "delegation_id": delegation_id}, commit=persist,
    )
    session.network_context = view.model_copy(update={
        "revision": revision, "discoveries": (*view.discoveries, *staged.values()),
    })
    session.case_context = context
    return receipt
