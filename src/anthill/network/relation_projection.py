"""Validate committed structural knowledge at use time."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import islice
from typing import TYPE_CHECKING, Protocol

from pydantic import JsonValue, ValidationError

from anthill.contracts.claims import AtomicClaim, ObjectRef
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    ObjectType,
    ObservationStatus,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord, observation_version_scope
from anthill.contracts.relations import (
    RELATION_SPECS,
    NetworkRelation,
    NetworkRelationType,
    RelationOrigin,
    RelationSemanticKey,
    object_fingerprint,
)
from anthill.contracts.scoping import (
    CandidateDisposition,
    PremiseStatus,
    RelationApplicability,
    RelationComposition,
    RelationPremise,
    RelationSource,
    ScopingResult,
    StructuralRelationGroup,
    result_candidates,
)
from anthill.contracts.scoping_discovery import DiscoveryRecord
from anthill.evidence.applicability import (
    EvidenceApplicability,
    JointEvidenceKind,
    assess_applicability_detail,
    assess_bundle_compatibility,
)
from anthill.evidence.interpreter import RAW_CLI_PARSER_VERSION
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind, source_observation_ids
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.derivation import policy_binding_relation, unresolved_neighbor
from anthill.network.frr import READ_DEVICE_CONFIG, READ_LLDP_NEIGHBORS
from anthill.verification.args import RelationExistsArgs

if TYPE_CHECKING:
    from anthill.case.inventory import AttestedInventory
    from anthill.network.context import NetworkContextView

CURRENT = RelationApplicability.CURRENT
STALE = RelationApplicability.STALE
INVALIDATED = RelationApplicability.INVALIDATED
SUPERSEDED = RelationApplicability.SUPERSEDED
LLDP = NetworkRelationType.NEIGHBOR_REPORTED
BINDING = NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER


class RelationEvidence(Protocol):
    def get(self, evidence_id: str) -> EvidenceRecord | None: ...

    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]: ...


@dataclass(frozen=True, slots=True)
class ProjectedRelation:
    source: RelationSource
    key: RelationSemanticKey
    left: ObjectRef
    right: ObjectRef
    evidence: tuple[EvidenceRecord, ...]
    record: NetworkRelation | None = None
    observation: ObservationRecord | None = None

    trusted: bool = False


@dataclass(frozen=True, slots=True)
class ProjectedGroup:
    summary: StructuralRelationGroup
    rows: tuple[ProjectedRelation, ...]


@dataclass(frozen=True, slots=True)
class RelationProjection:
    groups: tuple[ProjectedGroup, ...]
    discoveries: tuple[DiscoveryRecord, ...] = ()
    historical_discoveries: tuple[DiscoveryRecord, ...] = ()

    def detail(self, ref: str, offset: int = 0) -> StructuralRelationGroup | None:
        for group in self.groups:
            selected = next(
                (row.source for row in group.rows if row.source.record_ref == ref), None
            )
            if selected is not None:
                return summarize_group(
                    group.rows,
                    group.summary.conflicting_relation_refs,
                    group.summary.compositions,
                    requested={ref},
                    offset=offset,
                    selected_authority=selected.authority_refs,
                ).model_copy(deep=True)
        return None

    def topology_groups(
        self, *, mode: str, device: str | None, relation_type: str | None,
        historical: bool, offset: int, relation_ref: str | None,
    ) -> tuple[StructuralRelationGroup, ...]:
        def matches(group: ProjectedGroup) -> bool:
            left, right = group.summary.source_object, group.summary.target_object
            if device and not any(
                endpoint.identity.get(key, "").upper() == device
                for endpoint in (left, right) for key in ("device", "reported_device")
            ):
                return False
            kind = group.summary.relation_type
            spec = RELATION_SPECS.get(kind)
            if mode == "GET_NEIGHBORS" and kind not in {
                "NEIGHBOR_REPORTED", "PHYSICAL_LINK", "REPORTED_CONNECTIVITY",
            }:
                return False
            if mode == "GET_DEPENDENCIES" and (
                (spec is None or spec.kind.value != "CONFIG_DEPENDENCY")
                and kind not in {"BGP_PEER_ON_DEVICE", "VRRP_INSTANCE_ON_INTERFACE",
                                 "VLAN_CONFIGURED_ON_INTERFACE"}
            ):
                return False
            return relation_type is None or kind == relation_type

        if relation_ref:
            detail = self.detail(relation_ref, offset)
            return (detail,) if detail else ()
        output = []
        for group in islice((group for group in self.groups if matches(group) and (
            historical or any(row.source.applicability is CURRENT for row in group.rows)
        )), offset, offset + 13):
            rows = group.rows if historical else tuple(
                row for row in group.rows if row.source.applicability is CURRENT
            )
            output.append(summarize_group(
                rows, group.summary.conflicting_relation_refs, group.summary.compositions,
            ))
        return tuple(output)

    def inventory(
        self,
        *,
        device: str | None,
        relation_type: str | None,
        offset: int,
    ) -> tuple[dict[str, JsonValue], ...]:
        matches = (
            group
            for group in self.groups
            if (relation_type is None or group.summary.relation_type == relation_type.upper())
            and (
                device is None
                or any(
                    endpoint.identity.get("device", "").casefold() == device.casefold()
                    or endpoint.identity.get("reported_device", "").casefold() == device.casefold()
                    for endpoint in (group.summary.source_object, group.summary.target_object)
                )
            )
        )
        return tuple(
            {
                "relation_type": group.summary.relation_type,
                "record_ref": group.summary.sources[0].record_ref,
                "source_object": group.summary.source_object.model_dump(mode="json"),
                "target_object": group.summary.target_object.model_dump(mode="json"),
                "record_count": group.summary.record_count,
                "historical_count": group.summary.historical_count,
            }
            for group in islice(matches, offset, offset + 13)
        )


def object_within_devices(endpoint: ObjectRef, devices: frozenset[str]) -> bool:
    return all(
        value.upper() in devices for key, value in endpoint.identity.items()
        if key in {"device", "reported_device", "reporter", "source_device", "target_device"}
    )


def project_relations(
    *,
    view: NetworkContextView,
    results: Sequence[ScopingResult],
    observations: Sequence[ObservationRecord],
    spans: Sequence[EvidenceSpan],
    ledger: RelationEvidence,
    capabilities: CapabilityRegistry,
    epochs: ContextEpochs,
    inventories: Sequence[AttestedInventory] = (),
    findings: Sequence[tuple[AtomicClaim, VerificationFinding]] = (),
    permits: Callable[[ObservationRecord], bool] | None = None,
    devices: frozenset[str] | None = None,
    invalidations: Callable[[str], Sequence[EvidenceInvalidation]] | None = None,
    evaluated_at: datetime | None = None,
) -> RelationProjection:
    case_id = view.case_id
    now = evaluated_at or datetime.now(UTC)
    by_observation = {row.observation_id: row for row in observations if row.case_id == case_id}
    by_span = {span.span_id: span.observation_id for span in spans}
    active = {row.evidence_id: row for row in ledger.active_for_case(case_id)}
    aliases: dict[tuple[str, str, str, str], dict[tuple[str, str], set[str]]] = {}
    for inventory in inventories:
        if (
            epochs.config_epoch is None
            or inventory.config_epoch != epochs.config_epoch
            or (
                epochs.config_epoch.startswith("clab:")
                and not epochs.config_epoch.startswith(f"clab:{inventory.lab_name}:")
            )
        ):
            continue
        for alias in inventory.endpoint_aliases:
            if (alias.valid_from and now < alias.valid_from) or (
                alias.valid_until and now >= alias.valid_until
            ):
                continue
            alias_root = by_observation.get(alias.observation_id)
            if (
                alias_root is None
                or alias_root.operation != READ_LLDP_NEIGHBORS
                or alias_root.payload.get("config_epoch") != inventory.config_epoch
                or alias_root.device.upper() != alias.reporter
            ):
                continue
            key = (
                alias.observation_id,
                alias.reporter,
                alias.reported_device.upper(),
                alias.reported_interface,
            )
            targets = aliases.setdefault(key, {})
            targets.setdefault((alias.device, alias.interface), set()).add(inventory.source_ref)

    def evidence_status(
        record: EvidenceRecord,
        *,
        config_only: bool,
        exploratory: bool = False,
    ) -> tuple[RelationApplicability, str | None]:
        if record.evidence_id not in active:
            events = invalidations(record.evidence_id) if invalidations else ()
            if any(event.kind is InvalidationKind.RELIABILITY for event in events):
                return INVALIDATED, "SOURCE_UNRELIABLE"
            if any(event.kind is InvalidationKind.SUPERSEDED for event in events):
                return SUPERSEDED, "SOURCE_REPLACED"
            return INVALIDATED, "SOURCE_INACTIVE"
        if record.fact.get("kind") == "raw_cli":
            root = by_observation.get(record.observation_id)
            if (
                root is None or root.case_id != case_id
                or root.operation != record.fact.get("source_operation", record.capability)
                or root.request is None or not root.matches_request(root.request)
                or root.device.upper() != str(record.fact.get("device", "")).upper()
                or root.raw_archive_status != "AVAILABLE"
                or not any(ref.stream == "stdout" and ref.captured_bytes for ref in root.raw_output_refs)
                or record.fact.get("raw_output_refs") != [
                    ref.model_dump(mode="json") for ref in root.raw_output_refs
                ]
                or record.version.observed_at != root.collected_at
            ):
                return INVALIDATED, "RAW_SOURCE_UNAVAILABLE"
            if record.parser_version != RAW_CLI_PARSER_VERSION:
                return STALE, "RAW_CAPTURE_VERSION_UNSUPPORTED"
            if (record.version.config_epoch, record.version.state_epoch) != (
                root.payload.get("config_epoch"), root.payload.get("state_epoch")
            ):
                return STALE, "RAW_SOURCE_VERSION_MISMATCH"
            return _observation_status(root, epochs)
        if record.capability is None:
            if exploratory:
                return _observation_status(by_observation.get(record.observation_id), epochs)
            return STALE, "CAPABILITY_UNKNOWN"
        try:
            capability = capabilities.get(record.capability)
        except UnsupportedCapability:
            if exploratory:
                return _observation_status(by_observation.get(record.observation_id), epochs)
            return STALE, "CAPABILITY_UNAVAILABLE"
        evaluation = EvaluationContext(
            config_epoch=epochs.config_epoch,
            state_epoch=epochs.state_epoch,
            checker_model_version="structural-projection",
            semantic_model_version=capability.semantic_model_version,
        )
        status, reason = assess_applicability_detail(
            record,
            evaluation,
            case_id=case_id,
            subject_key=record.subject_key,
            parser_version=capability.parser_version,
            config_only=config_only,
        )
        return (CURRENT if status is EvidenceApplicability.APPLICABLE else STALE, reason)

    def source_material(
        evidence_refs: Sequence[str],
        observation_refs: Sequence[str],
    ) -> tuple[tuple[EvidenceRecord, ...], tuple[str, ...]] | None:
        evidence = tuple(
            row
            for ref in evidence_refs
            if (row := active.get(ref) or ledger.get(ref)) is not None and row.case_id == case_id
        )
        roots = tuple(sorted(source_observation_ids(evidence) | set(observation_refs)))
        if permits and any(
            (root := by_observation.get(ref)) is None or not permits(root) for ref in roots
        ):
            return None
        return evidence, roots

    def lifecycle(
        evidence: tuple[EvidenceRecord, ...],
        roots: tuple[str, ...],
        anchor: VersionAnchor | None,
        *,
        config_only: bool,
        missing: bool,
        exploratory: bool = False,
    ) -> tuple[RelationApplicability, tuple[str, ...]]:
        checks = [
            evidence_status(row, config_only=config_only, exploratory=exploratory)
            for row in evidence
        ]
        if missing:
            checks.append((INVALIDATED, "SOURCE_UNAVAILABLE"))
        evidence_roots = source_observation_ids(evidence)
        for ref in roots:
            if ref not in evidence_roots:
                root = by_observation.get(ref)
                checks.append(_observation_status(root, epochs))
        if anchor is not None:
            if (
                epochs.config_epoch
                and anchor.config_epoch
                and epochs.config_epoch != anchor.config_epoch
            ) or (
                not config_only
                and epochs.state_epoch
                and anchor.state_epoch
                and epochs.state_epoch != anchor.state_epoch
            ):
                checks.append((STALE, "RELATION_VERSION_MISMATCH"))
        if not checks:
            return STALE, ("NO_VERSIONED_OBSERVATION",)
        for status in (INVALIDATED, SUPERSEDED, STALE, CURRENT):
            if any(result is status for result, _ in checks):
                return status, tuple(dict.fromkeys(reason for _, reason in checks if reason))
        raise AssertionError("unrecognized relation applicability")

    def project_endpoint(endpoint: ObjectRef) -> tuple[ObjectRef, tuple[str, ...], bool]:
        if endpoint.object_type is not ObjectType.INTERFACE:
            return endpoint, (), False
        identity = endpoint.identity
        targets = aliases.get(
            (
                identity.get("observation", ""),
                identity.get("reporter", ""),
                identity.get("reported_device", "").upper(),
                identity.get("name", ""),
            ),
            {},
        )
        if len(targets) != 1:
            return (
                endpoint,
                tuple(sorted({ref for refs in targets.values() for ref in refs})),
                (len(targets) > 1),
            )
        (device, interface), refs = next(iter(targets.items()))
        return (
            ObjectRef(
                object_type=ObjectType.INTERFACE,
                identity={"device": device, "name": interface},
            ),
            tuple(sorted(refs)),
            False,
        )

    def make_row(
        kind: str,
        left: ObjectRef,
        right: ObjectRef,
        source: RelationSource,
        evidence: tuple[EvidenceRecord, ...],
        record: NetworkRelation | None = None,
        observation: ObservationRecord | None = None,
    ) -> ProjectedRelation:
        canonical_left, left_refs, left_conflict = project_endpoint(left)
        canonical_right, right_refs, right_conflict = project_endpoint(right)
        if canonical_left == canonical_right:
            canonical_left, canonical_right = left, right
            left_conflict = True
        inconsistent = left_conflict or right_conflict
        spec = next((spec for key, spec in RELATION_SPECS.items() if key.value == kind), None)
        if spec is not None and not spec.directed:
            canonical_left, canonical_right = sorted(
                (canonical_left, canonical_right),
                key=object_fingerprint,
            )
        trusted = _is_trusted(kind, source, evidence, record)
        return ProjectedRelation(
            source.model_copy(
                update={
                    "alias_refs": tuple(dict.fromkeys((*left_refs, *right_refs))),
                    "reasons": (*source.reasons, *(("IDENTITY_CONFLICT",) if inconsistent else ())),
                }
            ),
            (kind, object_fingerprint(canonical_left), object_fingerprint(canonical_right)),
            canonical_left,
            canonical_right,
            evidence,
            record=record,
            observation=observation,
            trusted=trusted,
        )

    rows: list[ProjectedRelation] = []
    for relation in view.relations:
        if relation.case_id != case_id:
            continue
        declared = relation.origin in (RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED)
        refs = (
            ()
            if declared
            else tuple(ref for ref in relation.source_refs if not ref.startswith("observation:"))
        )
        raw = tuple(
            ref.removeprefix("observation:")
            for ref in relation.source_refs
            if ref.startswith("observation:")
        )
        material = source_material(refs, raw)
        if material is None:
            continue
        evidence, roots = material
        kind = relation.relation_type
        right = relation.target_object
        root = by_observation.get(roots[0]) if len(roots) == 1 else None
        is_legacy_lldp = kind is NetworkRelationType.PHYSICAL_LINK and (
            (root is not None and root.operation == READ_LLDP_NEIGHBORS)
            or any(row.capability == READ_LLDP_NEIGHBORS for row in evidence)
        )
        if is_legacy_lldp:
            # Older stores kept the local endpoint first, despite the old symmetric type.
            if root is None or "name" not in right.identity:
                continue
            kind, right = LLDP, unresolved_neighbor(right, root)
        status, reasons = lifecycle(
            evidence,
            roots,
            relation.version_anchor,
            config_only=kind in (BINDING, NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE),
            missing=len(evidence) != len(refs),
        )
        rows.append(
            make_row(
                kind.value,
                relation.source_object,
                right,
                RelationSource(
                    record_ref=relation.relation_id,
                    origin=relation.origin,
                    applicability=status,
                    reasons=reasons,
                    observation_refs=roots,
                    evidence_refs=refs,
                    version_anchor=relation.version_anchor,
                    declared_source_refs=relation.source_refs if declared else (),
                ),
                evidence,
                relation,
                root,
            )
        )

    for result in results:
        for ref, candidate in result_candidates(result):
            if any(span not in by_span for span in candidate.span_refs):
                continue
            material = source_material(
                candidate.evidence_refs,
                tuple(by_span[span] for span in candidate.span_refs),
            )
            if material is None or len(material[0]) != len(candidate.evidence_refs):
                continue
            evidence, roots = material
            status, reasons = lifecycle(
                evidence,
                roots,
                None,
                config_only=candidate.relation_type == BINDING.value,
                missing=False,
                exploratory=True,
            )
            root = by_observation.get(roots[0]) if len(roots) == 1 else None
            anchor = _raw_anchor(root) if root is not None else None
            left, right = candidate.source_object, candidate.target_object
            if candidate.relation_type == LLDP.value:
                # An LLDP candidate cannot turn its reading of a remote name into canonical
                # identity. An attestation for its exact report can resolve it in this view.
                root = by_observation.get(roots[0]) if len(roots) == 1 else None
                if (
                    root is None
                    or root.operation != READ_LLDP_NEIGHBORS
                    or left.identity.get("device") != root.device.upper()
                    or left.object_type is not ObjectType.INTERFACE
                    or right.object_type is not ObjectType.INTERFACE
                    or not right.identity.get("name")
                    or not (right.identity.get("reported_device") or right.identity.get("device"))
                ):
                    reasons = (*reasons, "LLDP_REPORT_SCOPE_UNRESOLVED")
                else:
                    right = unresolved_neighbor(right, root)
            rows.append(
                make_row(
                    candidate.relation_type,
                    left,
                    right,
                    RelationSource(
                        record_ref=ref,
                        origin=RelationOrigin.AGENT_PROPOSED,
                        applicability=status,
                        reasons=reasons,
                        observation_refs=roots,
                        evidence_refs=candidate.evidence_refs,
                        span_refs=candidate.span_refs,
                        delegation_id=result.delegation_id,
                        case_revision=result.case_revision,
                        candidate=candidate,
                        version_anchor=anchor,
                        disposition=CandidateDisposition.UNVERIFIED,
                    ),
                    evidence,
                    observation=root,
                )
            )

    if devices is not None:
        rows = [
            row for row in rows
            if all(object_within_devices(endpoint, devices) for endpoint in (
                row.left, row.right,
                *((row.source.candidate.source_object, row.source.candidate.target_object)
                  if row.source.candidate else ()),
            ))
        ]

    usable_evidence = (
        row
        for row in active.values()
        if row.capability == READ_DEVICE_CONFIG
        and row.fact.get("kind") in ("route_map_sequence", "prefix_list")
        and (
            permits is None
            or ((root := by_observation.get(row.observation_id)) is not None and permits(root))
        )
        and evidence_status(row, config_only=True)[0] is CURRENT
    )
    determinations: dict[
        RelationSemanticKey, list[tuple[VerificationFinding, tuple[EvidenceRecord, ...]]]
    ] = defaultdict(list)
    for claim, finding in findings:
        if (
            claim.predicate is not PredicateName.RELATION_EXISTS
            or finding.checker_identity != "core.route-map-bound-to-peer.v1"
            or finding.evaluation.target_time is not None
            or (
                epochs.config_epoch is not None
                and finding.evaluation.config_epoch != epochs.config_epoch
            )
        ):
            continue
        try:
            args = RelationExistsArgs.model_validate(claim.args)
        except ValidationError:
            continue
        material = source_material(finding.evidence_refs, ())
        if material is None:
            continue
        evidence, _ = material
        if (
            not evidence
            or len(evidence) != len(finding.evidence_refs)
            or any(evidence_status(row, config_only=True)[0] is not CURRENT for row in evidence)
        ):
            continue
        key = (BINDING.value, object_fingerprint(args.policy), object_fingerprint(claim.subject))
        determinations[key].append((finding, evidence))
    reverse_reads: dict[str, list[ObservationRecord]] = defaultdict(list)
    for observation in by_observation.values():
        if observation.operation == READ_LLDP_NEIGHBORS and (not permits or permits(observation)):
            reverse_reads[observation.device.upper()].append(observation)
    lldp_evidence: dict[str, list[EvidenceRecord]] = defaultdict(list)
    for record in active.values():
        if (
            record.capability == READ_LLDP_NEIGHBORS
            and evidence_status(
                record,
                config_only=False,
            )[0]
            is CURRENT
        ):
            lldp_evidence[record.observation_id].append(record)
    return _organize(rows, usable_evidence, determinations, reverse_reads, lldp_evidence)


def _raw_anchor(root: ObservationRecord) -> VersionAnchor:
    def epoch(key: str) -> str | None:
        value = root.payload.get(key)
        return value if isinstance(value, str) and value else None

    return VersionAnchor(
        observed_at=root.collected_at,
        config_epoch=epoch("config_epoch"),
        state_epoch=epoch("state_epoch"),
        version_scope=observation_version_scope(root),
        collection_started_at=root.collection_started_at,
        collection_ended_at=root.collection_ended_at,
    )


def _observation_status(
    root: ObservationRecord | None,
    epochs: ContextEpochs,
) -> tuple[RelationApplicability, str | None]:
    if root is None:
        return INVALIDATED, "OBSERVATION_UNAVAILABLE"
    if root.status is not ObservationStatus.SUCCEEDED and not (
        root.raw_archive_status == "AVAILABLE"
        and root.exit_code == 0
        and root.query_dispatched is not False
    ):
        return INVALIDATED, "OBSERVATION_UNUSABLE"
    anchor = _raw_anchor(root)
    if all(
        (
            epochs.config_epoch,
            epochs.state_epoch,
            anchor.config_epoch,
            anchor.state_epoch,
        )
    ) and (anchor.config_epoch, anchor.state_epoch) == (epochs.config_epoch, epochs.state_epoch):
        return CURRENT, None
    return STALE, "OBSERVATION_VERSION_UNALIGNED"


def _binding_slot(row: ProjectedRelation) -> tuple[str, ...] | None:
    if (
        row.key[0] != BINDING.value
        or row.left.object_type is not ObjectType.ROUTING_POLICY
        or row.right.object_type is not ObjectType.BGP_PEER
    ):
        return None
    policy, peer = row.left.identity, row.right.identity
    common = tuple(peer.get(key, "") for key in ("device", "vrf", "afi_safi"))
    if (
        not all(common)
        or not peer.get("peer")
        or not policy.get("policy_name")
        or common != tuple(policy.get(key, "") for key in ("device", "vrf", "afi_safi"))
        or policy.get("stage") not in ("bgp_import", "bgp_export")
    ):
        return None
    return (*common, peer["peer"], policy["stage"])


def _joint(
    left: ProjectedRelation,
    right: ProjectedRelation,
    kind: JointEvidenceKind,
) -> bool:
    bundle = (*left.evidence, *right.evidence)
    if not left.evidence or not right.evidence:
        return False
    if kind is JointEvidenceKind.CROSS_DEVICE_TRANSIENT and (
        any(row.version.version_scope is None for row in bundle)
        or len({row.version.version_scope for row in bundle}) != 2
    ):
        return False
    return assess_bundle_compatibility(bundle, kind=kind) is EvidenceApplicability.APPLICABLE


def _substitution_applies(candidate: ProjectedRelation, trusted: ProjectedRelation) -> bool:
    if candidate.source.applicability is not CURRENT:
        return False
    if (
        "IDENTITY_CONFLICT" in candidate.source.reasons
        or "IDENTITY_CONFLICT" in trusted.source.reasons
    ):
        return False
    if candidate.key[0] == BINDING.value:
        return _binding_slot(candidate) is not None and (
            _joint(candidate, trusted, JointEvidenceKind.CONFIG_SNAPSHOT)
            or _same_config_capture(candidate, trusted)
        )
    if candidate.key[0] != LLDP.value:
        return False
    left, right = candidate.source.version_anchor, trusted.source.version_anchor
    return (
        left is not None
        and right is not None
        and left.version_scope == right.version_scope
        and _common_observation_time(left, right)
    )


def _same_config_capture(left: ProjectedRelation, right: ProjectedRelation) -> bool:
    first, second = left.observation, right.observation
    if first is None or second is None or first.request is None or second.request is None:
        return False
    if (
        first.operation != READ_DEVICE_CONFIG
        or second.operation != READ_DEVICE_CONFIG
        or first.device != second.device
        or first.device != left.right.identity.get("device")
        or first.request.args != second.request.args
        or first.request.scope != second.request.scope
    ):
        return False
    a = first.payload.get("config_epoch")
    if a is None or a != second.payload.get("config_epoch"):
        return False
    digests = [
        next(
            (
                ref.digest
                for ref in observation.raw_output_refs
                if ref.stream == "stdout" and ref.capture_complete is True and not ref.truncated
            ),
            None,
        )
        for observation in (first, second)
    ]
    return digests[0] is not None and digests[0] == digests[1]


def _common_observation_time(left: VersionAnchor, right: VersionAnchor) -> bool:
    if left.observed_at == right.observed_at:
        return True
    starts: list[datetime] = []
    ends: list[datetime] = []
    for anchor in (left, right):
        if anchor.collection_started_at is None or anchor.collection_ended_at is None:
            return False
        starts.append(anchor.collection_started_at)
        ends.append(anchor.collection_ended_at)
    return max(starts) <= min(ends)


def _organize(
    rows: Sequence[ProjectedRelation],
    config_evidence: Iterable[EvidenceRecord],
    determinations: dict[
        RelationSemanticKey, list[tuple[VerificationFinding, tuple[EvidenceRecord, ...]]]
    ],
    reverse_reads: dict[str, list[ObservationRecord]],
    lldp_evidence: dict[str, list[EvidenceRecord]],
) -> RelationProjection:
    by_key: dict[RelationSemanticKey, list[ProjectedRelation]] = defaultdict(list)
    bindings: dict[tuple[str, ...], list[ProjectedRelation]] = defaultdict(list)
    candidate_revisions = {
        row.source.record_ref: row.source.case_revision or 0
        for row in rows
        if row.source.candidate is not None
    }
    revisions = {
        candidate.revises
        for row in rows
        if (candidate := row.source.candidate) is not None
        and row.source.applicability is CURRENT
        and candidate.revises is not None
        and candidate_revisions.get(candidate.revises, row.source.case_revision or 0)
        < (row.source.case_revision or 0)
    }
    for row in rows:
        by_key[row.key].append(row)
        if row.trusted and (slot := _binding_slot(row)) is not None:
            bindings[slot].append(row)
    config: dict[str, list[EvidenceRecord]] = defaultdict(list)
    for evidence in config_evidence:
        config[evidence.observation_id].append(evidence)
    groups: list[ProjectedGroup] = []
    for key, members in by_key.items():
        trusted = tuple(row for row in members if row.trusted)
        alternatives = [
            alternative
            for row in members
            if (slot := _binding_slot(row)) is not None
            for alternative in bindings[slot]
            if alternative.key != key
            and (
                row.trusted
                and _joint(row, alternative, JointEvidenceKind.CONFIG_SNAPSHOT)
                or row.source.candidate is not None
                and _substitution_applies(row, alternative)
            )
        ]
        conflicts = tuple(dict.fromkeys(row.source.record_ref for row in alternatives))
        findings = determinations.get(key, ())
        projected: list[ProjectedRelation] = []
        for row in members:
            if row.source.candidate is None:
                projected.append(row)
                continue
            if row.source.record_ref in revisions and row.source.applicability is CURRENT:
                projected.append(
                    _update_source(
                        row,
                        applicability=SUPERSEDED,
                        reasons=(*row.source.reasons, "CANDIDATE_REVISED"),
                    )
                )
                continue
            support = tuple(
                positive for positive in trusted if _substitution_applies(row, positive)
            )
            opposition = tuple(
                negative for negative in alternatives if _substitution_applies(row, negative)
            )
            applicable_findings = tuple(
                finding
                for finding, evidence in findings
                if row.source.applicability is CURRENT
                and row.evidence
                and assess_bundle_compatibility(
                    (*row.evidence, *evidence),
                    kind=JointEvidenceKind.CONFIG_SNAPSHOT,
                )
                is EvidenceApplicability.APPLICABLE
            )
            finding_truths = {
                finding.predicate_truth
                for finding in applicable_findings
                if (
                    finding.predicate_truth is TruthValue.TRUE
                    and finding.positive_evidence_refs
                    or finding.predicate_truth is TruthValue.FALSE
                    and finding.negative_evidence_refs
                    or finding.predicate_truth is TruthValue.INCONSISTENT
                )
            }
            confirmed = bool(support) or TruthValue.TRUE in finding_truths
            contradicted = bool(opposition) or TruthValue.FALSE in finding_truths
            disputed = TruthValue.INCONSISTENT in finding_truths or (
                confirmed and (contradicted or bool(conflicts))
            )
            disposition = CandidateDisposition.UNVERIFIED
            premise_status = PremiseStatus.UNKNOWN
            if disputed:
                disposition = CandidateDisposition.DISPUTED
            elif contradicted:
                disposition, premise_status = (
                    CandidateDisposition.CONTRADICTED,
                    PremiseStatus.REFUTED,
                )
            elif confirmed:
                disposition, premise_status = (
                    CandidateDisposition.CONFIRMED,
                    PremiseStatus.SATISFIED,
                )
            relation_refs = tuple(
                dict.fromkeys(item.source.record_ref for item in (*opposition, *support))
            )
            premises = ()
            if key[0] == BINDING.value:
                premises = (
                    RelationPremise(
                        requirement="This policy occupies the peer and direction binding slot",
                        status=premise_status,
                        relation_refs=relation_refs[:4],
                        finding_refs=tuple(
                            finding.finding_id for finding in applicable_findings[:4]
                        ),
                        evidence_refs=tuple(
                            dict.fromkeys(
                                ref
                                for finding in applicable_findings
                                for ref in (
                                    *finding.positive_evidence_refs,
                                    *finding.negative_evidence_refs,
                                )
                            )
                        )[:4],
                    ),
                )
            projected.append(
                _update_source(
                    row,
                    disposition=disposition,
                    authority_refs=relation_refs,
                    required_premises=premises,
                )
            )
        compositions = _compositions(
            key,
            trusted,
            by_key,
            config,
            conflicts,
            reverse_reads,
            lldp_evidence,
        )
        summary = summarize_group(projected, conflicts, compositions)
        groups.append(
            ProjectedGroup(
                summary.model_copy(
                    update={
                        # Preserve complete references for authorized expansion.
                        "conflicting_relation_refs": conflicts,
                        "compositions": compositions,
                        "omitted_conflicts": 0,
                        "omitted_compositions": 0,
                    }
                ),
                tuple(projected),
            )
        )
    return RelationProjection(tuple(groups))


def _update_source(row: ProjectedRelation, **fields: object) -> ProjectedRelation:
    return replace(row, source=row.source.model_copy(update=fields))


def _is_trusted(
    kind: str,
    source: RelationSource,
    evidence: Sequence[EvidenceRecord],
    record: NetworkRelation | None,
) -> bool:
    if (
        record is None
        or source.origin is not RelationOrigin.OBSERVATION_DERIVED
        or source.applicability is not CURRENT
        or not evidence
        or any(row.fact.get("kind") == "raw_cli" for row in evidence)
    ):
        return False
    if kind == BINDING.value:
        return any(policy_binding_relation(row) == record for row in evidence)
    if kind == LLDP.value:
        return any(
            row.capability == READ_LLDP_NEIGHBORS and row.origin is EvidenceOrigin.OBSERVED_STATE
            for row in evidence
        )
    return True


def _compositions(
    key: RelationSemanticKey,
    trusted: Sequence[ProjectedRelation],
    groups: dict[RelationSemanticKey, list[ProjectedRelation]],
    config: dict[str, list[EvidenceRecord]],
    conflicts: tuple[str, ...],
    reverse_reads: dict[str, list[ObservationRecord]],
    lldp_evidence: dict[str, list[EvidenceRecord]],
) -> tuple[RelationComposition, ...]:
    if not trusted:
        return ()
    if key[0] == LLDP.value:
        opposite = groups.get((key[0], key[2], key[1]), ())
        current = next(
            (
                (left, right)
                for left in trusted
                for right in opposite
                if right.trusted
                and _joint(left, right, JointEvidenceKind.CROSS_DEVICE_TRANSIENT)
                and set(left.source.observation_refs).isdisjoint(right.source.observation_refs)
            ),
            None,
        )
        support = current or (trusted[0],)
        refs = tuple(row.source.record_ref for row in support)
        return (
            RelationComposition(
                kind="RECIPROCAL_LLDP_REPORTS",
                supporting_relation_refs=refs,
                required_premises=(
                    RelationPremise(
                        requirement="Current report from the local interface",
                        status=PremiseStatus.SATISFIED,
                        relation_refs=refs[:1],
                    ),
                    _reverse_premise(support[0], refs[1:], reverse_reads, lldp_evidence),
                ),
            ),
        )
    if key[0] != BINDING.value:
        return ()
    compositions = tuple(
        {
            (
                composition.prefix_list,
                composition.route_map_sequence,
                composition.required_premises[0].status,
            ): composition
            for row in trusted
            for composition in _config_compositions(row, config, conflicts)
        }.values()
    )

    if compositions:
        return compositions
    binding_ref = trusted[0].source.record_ref
    return (
        RelationComposition(
            kind="BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE",
            supporting_relation_refs=(binding_ref,),
            required_premises=(
                RelationPremise(
                    requirement="Uncontested explicit BGP policy binding",
                    status=PremiseStatus.UNKNOWN if conflicts else PremiseStatus.SATISFIED,
                    relation_refs=(binding_ref, *conflicts[:4]),
                ),
                RelationPremise(
                    requirement="An explicit prefix-list reference in the bound policy snapshot",
                    status=PremiseStatus.UNKNOWN,
                    reason="CONFIG_REFERENCE_UNAVAILABLE",
                ),
            ),
        ),
    )


def _reverse_premise(
    local: ProjectedRelation,
    reciprocal_refs: tuple[str, ...],
    reads: dict[str, list[ObservationRecord]],
    evidence: dict[str, list[EvidenceRecord]],
) -> RelationPremise:
    requirement = "Reverse report with resolved endpoints and joint applicability"
    target = local.right.identity
    device, interface = target.get("device"), target.get("name")
    reverse = reads.get(device or "", ())
    if not device or not interface:
        reason = "REVERSE_ENDPOINT_UNRESOLVED"
    elif not reverse:
        reason = "REVERSE_QUERY_NOT_OBSERVED"
    elif all(row.status is not ObservationStatus.SUCCEEDED for row in reverse):
        reason = "REVERSE_QUERY_FAILED"
    else:
        # Complete, jointly applicable tables can show absence of a report on a port.
        # This premise measures the report coverage, not the underlying network link.
        statuses: list[tuple[EvidenceRecord, bool]] = []
        for observation in reverse:
            for record in evidence.get(observation.observation_id, ()):
                entries = record.fact.get("adjacencies")
                if (
                    record.coverage.completeness is CoverageCompleteness.COMPLETE
                    and isinstance(entries, list)
                    and all(isinstance(entry, dict) for entry in entries)
                    and record.version.version_scope is not None
                    and all(
                        row.version.version_scope is not None
                        and row.version.version_scope != record.version.version_scope
                        for row in local.evidence
                    )
                    and assess_bundle_compatibility(
                        (*local.evidence, record),
                        kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT,
                    )
                    is EvidenceApplicability.APPLICABLE
                ):
                    statuses.append(
                        (
                            record,
                            any(entry.get("local_interface") == interface for entry in entries),
                        )
                    )
        absent = next((record for record, listed in statuses if not listed), None)
        present = any(listed for _, listed in statuses)
        if absent is not None:
            contested = bool(reciprocal_refs) or present
            return RelationPremise(
                requirement=requirement,
                status=PremiseStatus.UNKNOWN if contested else PremiseStatus.REFUTED,
                reason=(
                    "REVERSE_TABLE_REPORTS_CONFLICT"
                    if contested
                    else "REVERSE_INTERFACE_NOT_LISTED_IN_APPLICABLE_TABLE"
                ),
                relation_refs=reciprocal_refs,
                observation_refs=(absent.observation_id,),
                evidence_refs=(absent.evidence_id,),
            )
        if reciprocal_refs:
            return RelationPremise(
                requirement=requirement,
                status=PremiseStatus.SATISFIED,
                relation_refs=reciprocal_refs,
            )
        reason = "REVERSE_SCOPE_TIME_OR_ENDPOINT_MATCH_UNCONFIRMED"
    return RelationPremise(
        requirement=requirement,
        status=PremiseStatus.UNKNOWN,
        reason=reason,
        observation_refs=tuple(row.observation_id for row in reverse[-4:]),
    )


def _config_compositions(
    binding: ProjectedRelation,
    config: dict[str, list[EvidenceRecord]],
    conflicts: tuple[str, ...],
) -> Iterable[RelationComposition]:
    for evidence in binding.evidence:
        for sequence in config.get(evidence.observation_id, ()):
            fact = sequence.fact
            match = fact.get("match")
            identity = binding.left.identity
            if not (
                fact.get("kind") == "route_map_sequence"
                and sequence.origin is EvidenceOrigin.EXPLICIT_CONFIG
                and sequence.source_span is not None
                and fact.get("route_map") == identity.get("policy_name")
                and all(
                    fact.get(k) == identity.get(k) for k in ("device", "vrf", "afi_safi", "stage")
                )
                and isinstance(match, dict)
                and match.get("kind") == "PREFIX_LIST_REF"
                and isinstance(name := match.get("name"), str)
                and isinstance(number := fact.get("sequence"), int)
                and assess_bundle_compatibility(
                    (evidence, sequence),
                    kind=JointEvidenceKind.CONFIG_SNAPSHOT,
                )
                is EvidenceApplicability.APPLICABLE
            ):
                continue
            refs = (binding.source.record_ref,)
            definition = next(
                (
                    row.evidence_id
                    for row in config[evidence.observation_id]
                    if row.fact.get("kind") == "prefix_list"
                    and row.fact.get("name") == name
                    and row.fact.get("device") == identity.get("device")
                    and row.fact.get("afi_safi") == identity.get("afi_safi")
                    and row.origin is EvidenceOrigin.EXPLICIT_CONFIG
                    and row.source_span is not None
                    and assess_bundle_compatibility(
                        (evidence, sequence, row),
                        kind=JointEvidenceKind.CONFIG_SNAPSHOT,
                    )
                    is EvidenceApplicability.APPLICABLE
                ),
                None,
            )
            yield RelationComposition(
                kind="BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE",
                supporting_relation_refs=refs,
                prefix_list=name,
                route_map_sequence=number,
                required_premises=(
                    RelationPremise(
                        requirement="Uncontested explicit BGP policy binding",
                        status=PremiseStatus.UNKNOWN if conflicts else PremiseStatus.SATISFIED,
                        relation_refs=(*refs, *conflicts[:4]),
                    ),
                    RelationPremise(
                        requirement="Explicit route-map sequence references the prefix-list",
                        status=PremiseStatus.SATISFIED,
                        evidence_refs=(sequence.evidence_id,),
                    ),
                    RelationPremise(
                        requirement="Prefix-list definition in the same configuration snapshot",
                        status=PremiseStatus.SATISFIED if definition else PremiseStatus.UNKNOWN,
                        evidence_refs=(definition,) if definition else (),
                    ),
                ),
            )


def summarize_group(
    rows: Sequence[ProjectedRelation],
    conflicts: tuple[str, ...],
    compositions: tuple[RelationComposition, ...],
    *,
    requested: Collection[str] = (),
    offset: int = 0,
    limit: int = 4,
    selected_authority: tuple[str, ...] | None = None,
) -> StructuralRelationGroup:
    ordered = sorted(
        rows,
        key=lambda row: (
            row.source.record_ref not in requested if selected_authority is not None else False,
            row.source.disposition
            not in (CandidateDisposition.CONTRADICTED, CandidateDisposition.DISPUTED),
            row.source.record_ref not in requested,
            row.source.applicability is not CURRENT,
            row.source.disposition is CandidateDisposition.CONFIRMED,
            not row.trusted,
        ),
    )
    first = rows[0]
    return StructuralRelationGroup(
        relation_type=first.key[0],
        source_object=first.left,
        target_object=first.right,
        sources=tuple(
            row.source.model_copy(
                update={
                    "authority_refs": row.source.authority_refs[:4],
                    "omitted_authority_refs": max(0, len(row.source.authority_refs) - 4),
                }
            )
            for row in ordered[offset : offset + limit]
        ),
        record_count=len(rows),
        root_observation_count=len({ref for row in rows for ref in row.source.observation_refs}),
        current_root_observation_count=len(
            {
                ref
                for row in rows
                if row.source.applicability is CURRENT
                for ref in row.source.observation_refs
            }
        ),
        historical_count=sum(row.source.applicability is not CURRENT for row in rows),
        omitted_adverse_sources=sum(
            row.source.disposition
            in (CandidateDisposition.CONTRADICTED, CandidateDisposition.DISPUTED)
            for row in ordered[offset + limit :]
        ),
        conflicting_relation_refs=conflicts[offset : offset + limit],
        omitted_conflicts=max(0, len(conflicts) - (offset + limit)),
        compositions=compositions[offset : offset + limit],
        omitted_compositions=max(0, len(compositions) - (offset + limit)),
        selected_authority_refs=(selected_authority or ())[offset : offset + limit],
        omitted_selected_authority_refs=max(0, len(selected_authority or ()) - offset - limit),
    )
