"""Verify sources of actual model disclosures without recreating delivery grants."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from typing import Never

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.context_projector import require_shareable_report_wire
from anthill.case.orchestration.report_admission import report_wire
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import canonical_ref, topology_version
from anthill.contracts.communication import CommunicationSourceProof
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.diagnosis.agents.native_tools import _remove_json_trailing_commas
from anthill.evidence.ledger import InvalidationKind, source_observation_ids
from anthill.knowledge.skills import SkillSessionState, evaluate_applicability
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import RawOutputError
from anthill.network.topology_query import TopologySelection, original_report_proof


def bind_disclosed_sources(
    session: DiagnosisSession,
    payload: dict,
    results: tuple[dict, ...],
    *,
    permitted: Callable[[ObservationRecord], bool],
    relations: Callable[[], TopologySelection],
    access: EvidenceAccess | None,
    skills: SkillSessionState,
    report_material: Callable | None = None,
    archive_proofs: dict[tuple[str, str, str], tuple[int, ...]] | None = None,
    on_archive_error: Callable[[str, OutputStream, str, RawOutputError], None] | None = None,
) -> Callable[..., None]:
    """Bind Host-authored source identities from one actual request, not its receipts.

    The caller binds a response to this proof and the proof of every old batch
    actually sent with the request. This also covers prose and parameters that
    paraphrase previously disclosed material without including source IDs.
    """
    task, epochs, case_id = session.case.task, session.epochs, session.case.case_id
    raw_policy = session.allow_model_raw_output, access is not None and access.allow_text
    policy = ReadPermissionPolicy.for_task(task)
    observation_ids: set[str] = set()
    evidence_ids: set[str] = set()
    archive_ids: set[tuple[str, OutputStream, str, int | None]] = set()
    topology: dict[str, set[str]] = {}
    topology_sources: set[str] = set()
    spans: set[str] = set()
    receipts: set[str] = set()
    sent_windows: set[str] = set()
    reports: set[str] = set()
    communications: set[str] = set()
    skill_slices: set[tuple[str, str, str, str]] = set()
    known_reports = {
        item.report_ref: item for item in session.completed_reports.values() if item.report_ref
    }
    report_sources = {
        "basis_refs", "claim_versions", "material_refs", "observation_refs", "reviewed_report_refs",
    }

    def source(ref: str, *, graph_provenance: bool = False) -> bool:
        if locator := source_locator(ref):
            obs, _, _, _ = locator
            observation_ids.add(obs)
            topology_sources.add(ref)
        elif ref.startswith("obs:"):
            observation_ids.add(ref)
        elif ref.startswith("observation:"):
            observation_ids.add(ref.removeprefix("observation:"))
        elif ref.startswith("ev:"):
            evidence_ids.add(ref)
        elif ref.startswith("span:"):
            spans.add(ref)
        elif ref.startswith("receipt:"):
            if graph_provenance:
                # A Host-projected graph reference points to the producer's
                # confirmed source. Apply the same verified locator contract
                # as topology support; do not grant the recipient that Receipt.
                topology_sources.add(ref)
            else:
                receipts.add(ref.removeprefix("receipt:"))
        elif ref.startswith("REPORT:"):
            reports.add(ref)
        elif ref.startswith("communication:"):
            communications.add(ref)
        elif ref.startswith(("topology:node:", "topology:edge:")):
            key = canonical_ref(ref)
            versions = topology.setdefault(key, set())
            if key != ref:
                versions.add(ref.rsplit("@", 1)[1])
        else:
            return False
        return True

    reference_fields = {
        "id",
        "message_id",
        "communication_ref",
        "binding_refs",
        "ingress_binding_refs",
        "alias_refs",
        "after_report_ref",
        "ref",
        "version_ref",
        "source",
        "target",
        "source_ref",
        "report_ref",
        "endpoint_ref",
        "report_observation_refs",
        "address_observation_refs",
        "anchor_refs",
        "binding_refs",
        "resolves",
        "target_ref",
        "reviewed_refs",
        "observation",
        "evidence",
        "span",
        "observation_id",
        "capture_ref",
        "evidence_id",
        "evidence_ref",
        "span_id",
        "span_ref",
        "refs",
        "material_refs",
        "supports",
        "refutes",
        "basis_refs",
        "observation_ids",
        "observation_refs",
        "evidence_refs",
        "span_refs",
        "receipt_refs",
        "source_captures",
        "topology_refs",
        "report_refs",
        "reviewed_report_refs",
        "eligible_hva_report_refs",
        "full_mechanism_refutation_refs",
    }

    def scan(obj: object, *, refs: bool = False, host: bool = False, graph: bool = False) -> None:
        if isinstance(obj, (list, tuple)):
            for row in obj:
                scan(row, refs=refs, host=host, graph=graph)
        elif isinstance(obj, str):
            if refs:
                source(obj, graph_provenance=graph)
        elif isinstance(obj, dict):
            if isinstance(obs := obj.get("observation_id"), str):
                observation_ids.add(obs)
                for row in (obj, *obj.get("raw_output_refs", ())):
                    digest = row.get("blob_digest", row.get("digest"))
                    stream = row.get("stream")
                    if isinstance(digest, str) and stream in ("stdout", "stderr"):
                        archive_ids.add((obs, stream, digest, row.get("captured_bytes")))
                        if isinstance(receipt := row.get("receipt_id"), str):
                            sent_windows.add(receipt)
            if all(
                isinstance(obj.get(key), str)
                for key in ("skill_id", "section_id", "skill_version", "content_digest")
            ):
                skill_slices.add(
                    tuple(
                        obj[key]
                        for key in (
                            "skill_id",
                            "section_id",
                            "skill_version",
                            "content_digest",
                        )
                    )
                )
            scoped_report = (
                report_wire(known_reports[ref])
                if isinstance((ref := obj.get("report_ref")), str) and ref in known_reports
                else {}
            )
            exact_report = bool(scoped_report) and all(
                key in obj and obj[key] == value for key, value in scoped_report.items()
            )
            for key, item in obj.items():
                if key in {"text", "content", "invalid_refs", "requested_refs", "decisions"}:
                    continue
                # Exact producer provenance in a REPORT is governed by the
                # complete recursive REPORT disclosure gate below. The
                # receiver is not expected to own the producer's Receipt.
                if exact_report and key in report_sources:
                    continue
                scan(item, refs=key in reference_fields, host=host,
                     graph=graph or (host and key == "cognition_graph"))

    proposal = payload.get("history_assistant")
    scan((payload, *results), host=True)
    host_reports = reports.copy()
    proposal_uncertain = False

    def argument_pairs(pairs: list[tuple[str, object]]) -> dict:
        # Check all duplicate values before JSON's last-value projection.
        for key, value in pairs:
            scan({key: value})
        return dict(pairs)

    if isinstance(proposal, dict):
        for call in proposal.get("tool_calls", ()):
            raw = call.get("function", {}).get("arguments")
            if isinstance(raw, str):
                try:
                    loads(_remove_json_trailing_commas(raw), object_pairs_hook=argument_pairs)
                except (JSONDecodeError, RecursionError):
                    proposal_uncertain = True
    # Read actual source pins hidden by the compact topology Workbench, rather
    # than treating an unchanged node ID as proof for a historical attribute.
    basis = relations().citation_basis() if topology else {}
    pinned_exact = {}
    report_only = set()
    unbound = set()
    inventory_bound = False
    for key, versions in tuple(topology.items()):
        row = basis.get(key)
        if row is None or (versions and versions != {topology_version(row)}):
            unbound.add(key)
            continue
        supports = (
            *row.get("sources", ()),
            *(support for group in row.get("attribute_sources", {}).values() for support in group),

        )
        known = True
        for support in supports:
            refs = (
                *support.get("refs", ()),
                *support.get("material_refs", ()),
                *((support.get("validation") or {}).get("locators", ())),
            )
            if not refs:
                known = False
            for ref in refs:
                if ref == session.inventory.source_ref:
                    inventory_bound = True
                elif ref.startswith(("receipt:", "span:")):
                    # A producer's receipt can support already-authorized
                    # topology without becoming the receiver's raw delivery.
                    # Direct references collected from Wire stay independent.
                    topology_sources.add(ref)
                elif not source(ref):
                    known = False
        if row.get("resolution") == "UNRESOLVED":
            report_only.add(key)
            pinned_exact[key] = original_report_proof(row)
        elif row.get("binding_refs") or not supports or not known:
            pinned_exact[key] = row

    def denied() -> Never:
        raise PermissionDenied("MODEL_WIRE_HISTORY_SOURCE_UNAUTHORIZED")

    def records(tx):
        read = (lambda key: tx.observation(case_id, key)) if tx else observations.get
        evidence = (
            {
                row.evidence_id: row
                for row in tx.evidence(case_id, include_invalid=True)
                if row.evidence_id in evidence_ids
            }
            if tx and evidence_ids
            else {key: session.ledger.get(key) for key in evidence_ids}
        )
        obs_keys = (
            observation_ids | source_observation_ids(tuple(row for row in evidence.values() if row))
            | {row.observation_id for row in evidence.values() if row}
        )
        raw_evidence = {f"ev:{key}:raw-cli" for key, *_ in archive_ids}
        invalidations = tx.invalidations if tx else lambda _, key: session.ledger.invalidations(key)
        if any(
            event.kind is not InvalidationKind.SUPERSEDED
            for key in raw_evidence | evidence_ids
            for event in invalidations(case_id, key)
        ):
            denied()
        return {key: read(key) for key in obs_keys}, evidence

    def snapshot():
        if session.store is None:
            return records(None)
        with session.store.transaction(write=False) as tx:
            if tx.get(case_id).task != task:
                denied()
            return records(tx)

    observations = (
        {row.observation_id: row for row in session.committed_observations}
        if session.store is None
        else {}
    )
    try:
        original = snapshot()
    except (PermissionDenied, ContractViolation, UnsupportedCapability):
        original = None
    inventory = session.inventory
    # A model-origin literal naming a nonexistent report is not disclosure
    # of a real report. Retain the actual failed proposal and correction, but
    # never allow that literal to become a bypass for a later known report.
    unknown_proposals = reports - host_reports - known_reports.keys()
    reports.difference_update(unknown_proposals)
    report_snapshots = {
        item.report_ref: item
        for item in session.completed_reports.values()
        if item.report_ref in reports
    }
    archive_stamps = {} if archive_proofs is None else archive_proofs

    def verify(recipient: Callable[[ObservationRecord], bool] | None = None) -> None:
        if (
            original is None
            or session.case.case_id != case_id
            or session.case.task != task
            or session.epochs != epochs
            or raw_policy
            != (
                session.allow_model_raw_output,
                access is not None and access.allow_text,
            )
            or unbound
            or proposal_uncertain
        ):
            denied()
        if access is not None:
            access.require_command_disclosures((payload, *results))
        if snapshot() != original:
            denied()
        for row in original[0].values():
            if (
                row is None
                or row.request is None
                or not row.matches_request(row.request)
                or not permitted(row)
                or (recipient is not None and not recipient(row))
            ):
                denied()
            policy.check(task, row.request)
        if not all(original[1].values()):
            denied()
        if topology:
            live = relations().citation_basis()
            if (
                not topology.keys() <= live.keys()
                or any(
                    row != (original_report_proof(live[key]) if key in report_only else live[key])
                    for key, row in pinned_exact.items()
                )
                or (inventory_bound and inventory != session.inventory)
            ):
                denied()
        if archive_ids or spans or receipts - sent_windows:
            if access is None or not access.allow_text:
                denied()
            for obs, stream, digest, size in archive_ids:
                row, raw = access._raw_ref(obs, stream)
                if raw.digest != digest or (size is not None and size != raw.captured_bytes):
                    denied()
                archive = access.store.raw_outputs(row.case_id)
                try:
                    stamp = archive.archive_stamp(digest, raw.captured_bytes)
                    key = obs, stream, digest
                    if archive_stamps.get(key) != stamp:
                        if raw.captured_bytes:
                            archive.read_capture(digest, raw.captured_bytes, account=lambda _: None)
                        elif digest != sha256(b"").hexdigest():
                            denied()
                        archive_stamps[key] = stamp
                except RawOutputError as exc:
                    if on_archive_error is not None:
                        on_archive_error(obs, stream, digest, exc)
                    raise
            for ref in spans:
                _, row = access.resolve_span(ref, "history", current=True)
                if recipient is not None and not recipient(row):
                    denied()
            for ref in receipts - sent_windows:
                receipt = access.confirmed_stdout_receipt(ref)
                row = next((item for item in session.committed_observations
                            if receipt and item.observation_id == receipt.observation_id), None)
                if not receipt or (recipient is not None and (row is None or not recipient(row))):
                    denied()
        if topology_sources:
            # Structured Parser provenance may be resolved without granting
            # raw access. Only locators currently authorized by the existing
            # role resolver can justify replay.
            if access is None:
                denied()
            resolve_topology = access.topology_sources()
            for ref in sorted(topology_sources):
                observation = resolve_topology(ref)
                row = next((item for item in session.committed_observations
                            if item.observation_id == observation), None)
                if observation is None or (recipient is not None and (row is None or not recipient(row))):
                    denied()
        for skill, section, version, digest in skill_slices:
            doc = skills.registry.get(skill)
            if doc is None or doc.metadata.version != version:
                denied()
            current = (
                doc.metadata.content_digest
                if section == "SKILL"
                else doc.reference_bodies.get(section, ("", "", ""))[1]
            )
            applicability, _ = evaluate_applicability(
                doc.metadata,
                platforms=skills.platforms,
                platform_versions=skills.platform_versions,
                protocol_domains=skills.protocol_domains,
            )
            if current != digest or applicability in {
                "PLATFORM_MISMATCH",
                "PLATFORM_MATCH_VERSION_MISMATCH",
                "PROTOCOL_UNSCOPED",
            }:
                denied()
        if unknown_proposals & {item.report_ref for item in session.completed_reports.values()}:
            denied()
        if reports:
            if recipient is not None:
                denied()  # No delegated REPORT-prose authority in C1.
            if report_material is None or report_snapshots != {
                item.report_ref: item
                for item in session.completed_reports.values()
                if item.report_ref in reports
            }:
                denied()
            require_shareable_report_wire(
                session,
                report_material,
                {"context": {"verification_reports": [{"report_ref": ref} for ref in reports]}},
                (),
            )

    def freeze() -> CommunicationSourceProof:
        # Resolve while the actual input is acknowledged, before any window can
        # be evicted. Later consumers use only these pins and durable authority.
        verify()
        if original is None:
            denied()
        rows = dict(original[0])
        archives = set()
        for obs, stream, digest, size in archive_ids:
            row, archive = access._raw_ref(obs, stream)
            if archive.digest != digest or (size is not None and size != archive.captured_bytes):
                denied()
            rows[obs] = row
            archives.add((obs, stream, digest, archive.captured_bytes))
        for ref in spans:
            span, row = access.resolve_span(ref, "history", current=True)
            rows[row.observation_id] = row
            _, archive = access._raw_ref(row.observation_id, span.stream)
            archives.add((row.observation_id, span.stream, archive.digest, archive.captured_bytes))
        for key in receipts - sent_windows:
            receipt = access.confirmed_stdout_receipt(key)
            if not receipt:
                denied()
            row, archive = access._raw_ref(receipt.observation_id, "stdout")
            rows[row.observation_id] = row
            archives.add((row.observation_id, "stdout", archive.digest, archive.captured_bytes))
        if topology_sources:
            resolve = access.topology_sources()
            for ref in topology_sources:
                if not (origin := resolve(ref)):
                    denied()
                row, archive = access._raw_ref(origin, "stdout")
                rows[origin] = row
                archives.add((origin, "stdout", archive.digest, archive.captured_bytes))
        if any(row is None for row in rows.values()) or any(
            row is None for row in original[1].values()
        ):
            denied()
        return CommunicationSourceProof(
            observations=tuple(sorted((key, material_digest(row)) for key, row in rows.items())),
            evidence=tuple(sorted((key, material_digest(row)) for key, row in original[1].items())),
            archives=tuple(sorted(archives)),
            topology=tuple(sorted((key, topology_version(row), key in report_only)
                                  for key, row in pinned_exact.items())),
            skills=tuple(sorted(skill_slices)),
            communications=tuple(sorted(communications | reports)),
            inventory=inventory.source_ref if inventory_bound else None,
        )

    verify.freeze = freeze
    return verify


def material_digest(row) -> str:
    return sha256(dumps(row.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def combine_source_proofs(proofs: tuple[CommunicationSourceProof, ...]) -> CommunicationSourceProof:
    inventories = {row.inventory for row in proofs if row.inventory}
    if len(inventories) > 1:
        raise PermissionDenied("COMMUNICATION_INVENTORY_CHANGED")
    return CommunicationSourceProof(
        **{field: tuple(sorted({item for proof in proofs for item in getattr(proof, field)}))
           for field in CommunicationSourceProof.model_fields if field != "inventory"},
        inventory=next(iter(inventories), None),
    )
