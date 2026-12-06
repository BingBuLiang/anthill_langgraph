"""Admit one Scoping cognition delta against the current authorized view."""

import re
from collections.abc import Callable, Collection
from hashlib import sha256
from ipaddress import ip_address
from json import dumps
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from anthill.case.context import add_context_needs
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.evidence_access import EvidenceQuote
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


def _vrp_vrrp_families(command: str, text: str, interface: str, vrid: int) -> set[str]:
    """Extract literal virtual addresses scoped to one interface and VRID."""
    command_parts = command.casefold().split()
    interface = interface.casefold()
    addresses = []
    matched = False
    if command_parts == ["display", "vrrp", "verbose"]:
        for line in text.splitlines():
            if header := re.fullmatch(r"\s*(\S+)\s+\|\s+Virtual Router\s+(\d+)\s*", line, re.I):
                matched = header[1].casefold() == interface and int(header[2]) == vrid
            elif matched and (vip := re.fullmatch(r"\s*Virtual IP\s*:\s*(\S+)\s*", line, re.I)):
                addresses.append(vip[1])
    elif command_parts == ["display", "current-configuration", "interface", interface]:
        for line in text.splitlines():
            if header := re.fullmatch(r"interface\s+(\S+)\s*", line, re.I):
                matched = header[1].casefold() == interface
            elif line.strip() == "#":
                matched = False
            elif matched and (vip := re.fullmatch(
                r"[ \t]+vrrp6?\s+vrid\s+(\d+)\s+virtual-ip\s+(\S+)\s*", line, re.I,
            )) and int(vip[1]) == vrid:
                addresses.append(vip[2])
    families = set()
    for address in addresses:
        try:
            families.add(f"ipv{ip_address(address).version}")
        except ValueError:
            continue
    return families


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
    sources: dict[str | EvidenceQuote, DiscoverySource] = {}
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

    def source(ref: str | EvidenceQuote, field: str) -> DiscoverySource:
        if ref in sources:
            return sources[ref]
        record = active.get(ref) if isinstance(ref, str) else None
        if record is not None and ref in delivered_evidence and record.fact.get("kind") != "raw_cli":
            roots = tuple(sorted(source_observation_ids((record,))))
            result = DiscoverySource(ref=ref, observation_refs=roots)
        elif isinstance(ref, str) and access is not None and ref.startswith("span:"):
            try:
                span, root = access.resolve_span(ref, field, delivered=True)
            except (ContractViolation, PermissionDenied, UnsupportedCapability):
                raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}") from None
            result = DiscoverySource(
                ref=ref, observation_refs=(root.observation_id,), digest=span.slice_digest,
            )
        elif isinstance(ref, EvidenceQuote) and access is not None:
            span = access.quote_span(ref, field)
            result = DiscoverySource(
                ref=span.span_id, observation_refs=(span.observation_id,), digest=span.slice_digest,
                blob_digest=span.blob_digest, byte_range=(span.start_byte, span.end_byte),
            )
        else:
            if isinstance(ref, str) and access is not None:
                observation = record.observation_id if record and record.fact.get("kind") == "raw_cli" else ref
                if current_root(root_index.get(observation)) and access.delivered_answer_receipts(observation):
                    raise ReferenceIssue("DISCOVERY_SOURCE", "QUOTE_REQUIRED", field, ref)
            raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}")
        for observation_ref in result.observation_refs:
            if not current_root(root_index.get(observation_ref)):
                raise ContractViolation(f"DISCOVERY_SOURCE_UNAVAILABLE at {field}")
        sources[ref] = result
        return result

    def basis(refs: Collection[str | EvidenceQuote], field: str) -> tuple[DiscoverySource, ...]:
        materials = (source(ref, f"{field}[{i}]") for i, ref in enumerate(refs))
        canonical = {item.ref: item for item in materials}
        return tuple(canonical[ref] for ref in sorted(canonical))

    def source_devices_for(materials: tuple[DiscoverySource, ...]) -> set[str]:
        return {
            root_index[root].device.upper() for item in materials for root in item.observation_refs
        }

    def infer_family(proposed: ObjectRef, refs: Collection[str | EvidenceQuote]) -> str | None:
        if "vrf" in proposed.identity:
            return None
        identity = proposed.identity
        number = identity["vrid"].lstrip("0")
        if len(number) > 3 or not number.isascii() or not number.isdecimal():
            return None
        vrid = int(number)
        families: set[str] = set()
        for ref in refs:
            if (record := active.get(ref)) is not None and ref in delivered_evidence:
                # This is the typed READ_VRRP_STATUS projection already admitted by source().
                root = root_index.get(record.observation_id)
                if (
                    root is not None and root.device.upper() == identity["device"].upper()
                    and root.operation == "READ_VRRP_STATUS"
                ):
                    instances = record.fact.get("instances")
                    if isinstance(instances, list):
                        families.update(
                            family for entry in instances
                            if isinstance(entry, dict) and entry.get("interface") == identity["interface"]
                            and entry.get("vrid") == vrid
                            and isinstance(family := entry.get("family"), str)
                            and family in {"ipv4", "ipv6"}
                        )
                continue
            if not isinstance(ref, EvidenceQuote):
                continue
            item = sources[ref]
            root = root_index[item.observation_refs[0]]
            raw = next(r for r in root.raw_output_refs if r.stream == "stdout")
            command = root.request.args.get("command") if root.request is not None else None
            if root.device.upper() != identity["device"].upper() or not isinstance(command, str):
                continue
            # Only inspect command families whose output can establish an exact identity.
            parts = command.casefold().split()
            if parts not in (
                ["display", "vrrp", "verbose"],
                ["display", "current-configuration", "interface", identity["interface"].casefold()],
            ):
                continue
            assert item.byte_range is not None
            start, end = item.byte_range
            data = ref.quote.encode()
            if start:
                data = data.partition(b"\n")[2]
            if (
                (end < raw.captured_bytes or not raw.capture_complete)
                and not data.endswith(b"\n")
            ):
                data = data.rpartition(b"\n")[0]
            families.update(_vrp_vrrp_families(
                command, data.decode(errors="replace"), identity["interface"], vrid,
            ))
        return next(iter(families)) if len(families) == 1 else None

    def object_refs(refs: Collection[str], field: str) -> tuple[str, ...]:
        canonical = tuple(dict.fromkeys(aliases.get(ref, ref) for ref in refs))
        if any(ref not in objects for ref in canonical):
            raise ContractViolation(f"DISCOVERY_OBJECT_REF_UNAVAILABLE at {field}")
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
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        proposed = item.identity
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
                    infer_family(proposed, item.basis_refs)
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
                attribute_materials = basis(attribute.basis_refs, f"{path}.basis_refs")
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
                "ATTRIBUTE", (ref,), basis(attribute.basis_refs, f"{path}.basis_refs"),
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
            raise ContractViolation(f"DISCOVERY_RELATION_ENDPOINTS_INVALID at {field}")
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
        materials = basis(item.basis_refs, f"{field}.basis_refs")
        blocked_objects = blockers(item.object_refs, "OBJECT")
        blocked_discoveries = blockers(item.discovery_refs, "DISCOVERY", "LEAD")
        related = antecedents(
            [ref for ref in item.discovery_refs if ref not in blocked_discoveries], field,
        )
        refs = object_refs([ref for ref in item.object_refs if ref not in blocked_objects], field)
        if blocked_objects or blocked_discoveries:
            defer(field, item.ref, "LEAD", code="DISCOVERY_DEPENDENCY_DEFERRED",
                  blocked_by=blocked_objects + blocked_discoveries)
            continue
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
        by_ref = {item.ref: item for row in related for item in row.sources}
        write(
            "NEED_ANSWER", refs, tuple(by_ref[key] for key in sorted(by_ref)),
            {"need_ref": need.need_id, "answer": item.answer, "completeness": item.completeness,
             "discovery_refs": [row.ref for row in related]}, field,
        )

    mapping: dict[str, JsonValue] = dict(aliases)
    repair = {"deferred": deferred} if deferred else {}
    if not staged and not new_needs:
        return {"status": "NEEDS_CORRECTION" if deferred else "NO_CHANGE",
                "refs": mapping, "network_revision": view.revision, **repair}

    all_sources = {item.ref: item for row in staged.values() for item in row.sources}

    def persist(tx: "DomainTransaction") -> None:
        if tx.get(view.case_id) != session.case or tx.network_view(view.case_id).revision != view.revision:
            raise ContractViolation("DISCOVERY_CONTEXT_CHANGED")
        if access is not None:
            access.commit_assessment_windows(tx, all_sources.keys())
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
        "status": "PARTIAL" if deferred else "COMMITTED", "refs": mapping, "committed_refs": list(staged),
        "new_need_refs": list(new_needs), "network_revision": revision, **repair,
    }
    session.trace.append(
        "scoping_discovery_committed", {**receipt, "delegation_id": delegation_id}, commit=persist,
    )
    session.network_context = view.model_copy(update={
        "revision": revision, "discoveries": (*view.discoveries, *staged.values()),
    })
    if access is not None:
        access.assessment_windows_committed(all_sources.keys())
    session.case_context = context
    return receipt
