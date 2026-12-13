"""Read-only applicability and projection of a committed diagnosis."""

from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from types import SimpleNamespace
from typing import Any

from pydantic import JsonValue, ValidationError

from anthill.case.epistemic_history import (
    EPISTEMIC_SCHEMA_VERSION,
    EpistemicCommit,
)
from anthill.case.orchestration.cognition import cognition_view, evidence_pin, topology_ref, topology_version
from anthill.case.orchestration.epistemic_state import (
    EpistemicState,
)
from anthill.case.orchestration.report_admission import (
    committed_report, hypothesis_report_pin, independent_report_gate, matches_assignment, verification_request, native_report_action,
    report_assignment_started,
    report_audit, report_is_current, report_delivery_record_matches,
)
from anthill.case.orchestration.verification_admission import read_option_key
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.cognition import CognitionCommit
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.goals import VerificationReport
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord, observation_fresh
from anthill.evidence.interpreter import RAW_CLI_PARSER_VERSION
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.topology_query import select_topology
from anthill.network.raw_outputs import RawOutputError
from anthill.network.cli_topology import source_locator
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT, vrp_evidence_fact, vrp_facts


def _observed_material(source: ObservationRecord) -> tuple[object, ...]:
    """Identify a comparable sample without counting a reissued request as progress."""
    return (
        read_option_key(source.request) if source.request else None,
        source.payload.get("config_epoch"), source.payload.get("state_epoch"),
        source.status, source.truncated,
        tuple((ref.stream, ref.digest) for ref in source.raw_output_refs),
    )


def recover_epistemic_projection(
    tx: DomainTransaction,
    store: SQLiteDomainStore,
    case: CaseRecord,
    events: tuple[dict[str, JsonValue], ...],
    *,
    epochs: ContextEpochs | None,
    host_policy: HostPolicy | None,
    allow_raw: bool,
    capabilities: CapabilityRegistry,
    parser_versions: frozenset[str],
) -> dict[str, Any]:
    started = perf_counter()
    now = datetime.now(UTC)
    case_id = case.case_id
    epochs_known = bool(epochs and epochs.config_epoch and epochs.state_epoch)
    scope = tx.scope(case_id)
    state = EpistemicState(case_id=case_id)
    committed_assignments: set[str] = set()
    delivered_reports: set[str] = set()
    independent_reports: dict[str, VerificationReport] = {}
    limitations: list[str] = []
    history_valid = True
    started_assignments: set[str] = set()

    for index, event in enumerate(events, 1):
        kind, payload = event.get("kind"), event.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "verification_started" and isinstance(ref := payload.get("assignment_ref"), str):
            started_assignments.add(ref)
        if kind == "verification_report_delivered":
            delivered = independent_reports.get(payload.get("report_ref"))
            if delivered is not None and report_delivery_record_matches(delivered, payload):
                delivered_reports.add(delivered.report_ref)
        if kind == "cognition_committed":
            try:
                cognition = CognitionCommit.model_validate(payload)
                if (
                    cognition.producer.assignment_ref
                    and cognition.producer.assignment_ref not in started_assignments
                ):
                    raise ContractViolation("COGNITION_ASSIGNMENT_NOT_STARTED")
                state.record_cognition(cognition)
            except (ValidationError, ContractViolation) as exc:
                raise ContractViolation("COGNITION_HISTORY_INVALID") from exc
            continue
        raw_commit = event.get("epistemic_commit")
        if isinstance(raw_commit, dict) and raw_commit.get("schema_version") != EPISTEMIC_SCHEMA_VERSION:
            raise ContractViolation(
                "EPISTEMIC_SCHEMA_UNSUPPORTED: start a new Case or rerun the experiment"
            )
        if kind == "verification_report" and raw_commit is None and not (
            (str(payload.get("assignment_ref", "")).startswith("unissued:")
                and payload.get("rounds") == 0 and payload.get("execution_outcome") == "BLOCKED")
        ):
            raise ContractViolation(
                "EPISTEMIC_SCHEMA_UNSUPPORTED: start a new Case or rerun the experiment"
            )
        try:
            if raw_commit is None:
                continue
            if not isinstance(raw_commit, dict):
                raise ContractViolation("EPISTEMIC_INVALID_COMMIT")
            report = (
                (committed_report(tx, case_id, payload) if payload.get("report_ref")
                 else VerificationReport.model_validate(payload))
                if kind == "verification_report" else None
            )
            checkpoint = EpistemicCommit.model_validate(raw_commit)
            assignment = checkpoint.assignment
            if assignment.granted_scope.case_id != case_id:
                raise ContractViolation("EPISTEMIC_CROSS_CASE_REFERENCE")
            if not report_assignment_started(events[:index - 1], assignment):
                raise ContractViolation("EPISTEMIC_ASSIGNMENT_NOT_STARTED")
            if report is not None and (report.case_id, report.request_ref, report.assignment_ref) != (
                case_id, assignment.request_ref, assignment.assignment_ref,
            ):
                raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            if report is not None and report.report_ref:
                if (
                    not matches_assignment(report, assignment, verification_request(tx, assignment))
                    or report.scope_revision != assignment.granted_scope.revision
                    or report.task_revision != checkpoint.task.revision
                    or not report_assignment_started(events[:index - 1], assignment)
                    or not any(native_report_action(event, report) for event in events[:index - 1])
                    or report.report_ref in independent_reports
                ):
                    raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            if assignment.assignment_ref in committed_assignments:
                raise ContractViolation("EPISTEMIC_ASSIGNMENT_COLLISION")
            committed_assignments.add(assignment.assignment_ref)
            if report is not None and report.report_ref:
                independent_reports[report.report_ref] = report
        except (ValidationError, ContractViolation, KeyError, TypeError, ValueError) as exc:
            history_valid = False
            limitations.append(f"EPISTEMIC_HISTORY_INVALID:{index}:{type(exc).__name__}")

    historical = tx.evidence(case_id, include_invalid=True)
    active = {row.evidence_id for row in tx.evidence(case_id)}
    observations = {row.observation_id: row for row in tx.observations(case_id)}
    archive = store.raw_outputs(case_id)
    permissions = ReadPermissionPolicy.for_task(
        case.task, operations=case.task.allowed_operations & (capabilities.operations | {READ_CLI}),
    )
    ledger = InMemoryEvidenceLedger()
    for row in historical:
        ledger.append_once(row)
    for invalidation in tx.case_invalidations(case_id):
        ledger.record_invalidation(invalidation)
    authority_seconds = perf_counter() - started
    material_started = perf_counter()
    archive_issues: dict[str, str | None] = {}

    evidence_sources = {row.observation_id for row in historical}

    def observation_issue(ref: str, *, disclosure: bool = False) -> str | None:
        source = observations.get(ref)
        if source is None or source.case_id != case_id:
            return "OBSERVATION_NOT_COMMITTED"
        if source.request is None or not source.matches_request(source.request):
            return "OBSERVATION_REQUEST_UNAVAILABLE"
        if host_policy is not None and (
            source.device not in host_policy.readable_devices
            or source.request.operation not in host_policy.allowed_operations
            or (source.request.operation == "READ_DEVICE_CONFIG"
                and source.request.args.get("section") not in host_policy.allowed_config_sections)
        ):
            return "OBSERVATION_PERMISSION_REVOKED"
        try:
            permissions.check(case.task, source.request)
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return "OBSERVATION_PERMISSION_REVOKED"
        if epochs is None or not epochs_known:
            return "CURRENT_EPOCH_UNCONFIRMED"
        if any(source.payload.get(key) != value for key, value in epochs.model_dump().items()):
            return "OBSERVATION_EPOCH_NOT_CURRENT"
        if not observation_fresh(source, now):
            return "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW"
        # Communication provenance also pins unsuccessful tool attempts. A
        # failure with no stream and no Evidence has only its execution record
        # to authenticate. The disclosure gate checks that exact record digest.
        if (
            disclosure and source.status is ObservationStatus.FAILED
            and source.raw_archive_status == "UNAVAILABLE" and not source.raw_output_refs
            and ref not in evidence_sources
        ):
            return None
        if ref not in archive_issues:
            issue = None
            if source.raw_archive_status != "AVAILABLE" or not source.raw_output_refs:
                issue = "OBSERVATION_ARCHIVE_UNAVAILABLE"
            else:
                try:
                    for blob in source.raw_output_refs:
                        archive.read_range(blob.digest, blob.captured_bytes, 0, 0)
                except RawOutputError as exc:
                    issue = str(exc)
            archive_issues[ref] = issue
        return archive_issues[ref]

    evidence = {row.evidence_id: row for row in historical}

    def evidence_issue(ref: str, *, cognition_source: bool = False) -> str | None:
        row = evidence.get(ref)
        if row is None or ref not in active:
            return "EVIDENCE_NOT_CURRENT"
        source = observations.get(row.observation_id)
        if row.fact.get("kind") == VRP_TOPOLOGY_FACT and cognition_source:
            if source is None or vrp_evidence_fact(row, source, vrp_facts(source)) is None:
                return "VRP_SOURCE_MISMATCH"
        raw_evidence = (
            cognition_source and row.parser_version == RAW_CLI_PARSER_VERSION
            and row.fact.get("kind") == "raw_cli"
        )
        if (
            row.parser_version not in parser_versions and not raw_evidence
            and not (cognition_source and row.fact.get("kind") == VRP_TOPOLOGY_FACT)
        ):
            return "EVIDENCE_PARSER_VERSION_NOT_CURRENT"
        return observation_issue(row.observation_id) or (
            "EVIDENCE_VERSION_NOT_CURRENT" if source is None or epochs is None
            or row.version.observed_at != source.collected_at
            or (row.version.config_epoch, row.version.state_epoch)
            != (epochs.config_epoch, epochs.state_epoch) else None
        )

    summary = state.summary()
    all_spans = {span.span_id: span for span in tx.spans(case_id, limit=-1)}
    current_structure = {}
    if (state.has_cognition or independent_reports) and epochs is not None and epochs_known:
        delivered_windows = {
            f"receipt:{payload['receipt_id']}": payload
            for event in events if event.get("kind") == "evidence_window_delivered"
            and isinstance(payload := event.get("payload"), dict)
            and payload.get("substantive") is True and isinstance(payload.get("receipt_id"), str)
        }
        delivered_spans = {
            payload["evidence_ref"]: payload for payload in delivered_windows.values()
            if payload.get("stream") == "stdout" and isinstance(payload.get("evidence_ref"), str)
        }

        def raw_material(ref: str) -> str | None:
            if (locator := source_locator(ref)) is not None:
                origin, digest, start, end = locator
                if observation_issue(origin) or tx.invalidations(case_id, f"ev:{origin}:raw-cli"):
                    return None
                return origin if any(
                    blob.stream == "stdout" and blob.digest == digest
                    and 0 <= start < end <= blob.captured_bytes
                    for blob in observations[origin].raw_output_refs
                ) else None
            if not allow_raw:
                return None
            span = all_spans.get(ref)
            material = (span.model_dump(mode="json") if span else
                        delivered_windows.get(ref) or delivered_spans.get(ref))
            if material is None:
                record = evidence.get(ref)
                return record.observation_id if record and (
                    evidence_issue(ref, cognition_source=state.has_cognition) is None
                ) else None
            origin = material.get("observation_id")
            if not isinstance(origin, str) or observation_issue(origin):
                return None
            if tx.invalidations(case_id, f"ev:{origin}:raw-cli") or material.get("stream") != "stdout":
                return None
            blob = next((row for row in observations[origin].raw_output_refs
                         if row.stream == "stdout" and row.digest == material.get("blob_digest")), None)
            start, end = material.get("start_byte"), material.get("end_byte")
            if blob is None or type(start) is not int or type(end) is not int:
                return None
            try:
                data = archive.read_range(blob.digest, blob.captured_bytes, start, end).data
                return origin if sha256(data).hexdigest() == material.get("slice_digest") else None
            except RawOutputError:
                return None

        inventories = tx.inventories(case_id)
        current_structure = select_topology(
            topology=tx.topology(case_id), observations=tuple(observations.values()),
            ledger=ledger, capabilities=capabilities, epochs=epochs,
            inventories=inventories, known_devices=case.task.readable_devices | case.task.denied_read_devices
            | frozenset(device for inventory in inventories for device in inventory.devices), devices=(
                case.task.readable_devices - case.task.denied_read_devices
            ) & (host_policy.readable_devices if host_policy is not None else case.task.readable_devices),
            permits=lambda row: observation_issue(row.observation_id) is None,
            invalidations=ledger.invalidations, raw_material=raw_material,
        ).citation_basis()

    def cognition_material(ref: str, field: str) -> str:
        if topology_ref(ref) and ref in current_structure:
            return topology_version(current_structure[ref])
        if ref.startswith(("span:", "receipt:")) and epochs_known and (state.has_cognition or independent_reports) and raw_material(ref):
            return ref
        if (row := evidence.get(ref)) is not None and evidence_issue(
            ref, cognition_source=True,
        ) is None:
            return evidence_pin(row)
        raise ContractViolation(f"COGNITION_MATERIAL_UNAVAILABLE: {field}")

    def hypothesis_report(ref, subject, directional):
        return hypothesis_report_pin(
            independent_reports.get(ref), ref, subject, case_id=case_id, state=state,
            scope_revision=scope.revision, task_revision=case.task.revision,
            material=cognition_material, delivered=history_valid and ref in delivered_reports,
            directional=directional,
        )

    graph = cognition_view(state, cognition_material, bounded=False, resolve_report=hypothesis_report)
    current_status = {node["ref"]: node["status"] for node in graph["nodes"]
                      if node["kind"] == "hypothesis"}
    current_reports = {
        ref for ref, report in independent_reports.items()
        if history_valid and report_is_current(report, state, scope.revision,
                                               case.task.revision, cognition_material)
    }
    eligible = set()
    if history_valid and epochs_known and epochs is not None and independent_reports:
        # Recover the same eligibility, not a second gate over recipient-filtered reports.
        # The updated recovery HostPolicy belongs to cognition_material (the viewer), not
        # to the original producer authority. No continuation or action is dispatched.
        devices = frozenset(device for item in tx.inventories(case_id) for device in item.devices)
        original_readable = devices & (case.task.readable_devices - case.task.denied_read_devices)
        authority_context = SimpleNamespace(
            store=store, case=case, scope=scope, epochs=epochs, epistemic=state,
            completed_reports=independent_reports, trace=SimpleNamespace(events=events),
            capabilities=capabilities, inventory=SimpleNamespace(
                devices=devices, source_ref=inventories[-1].source_ref if inventories else None,
            ),
            permits_relation_source=lambda row: observation_issue(row.observation_id, disclosure=True) is None,
            report_topology_basis=current_structure,
            allow_model_raw_output=allow_raw, skill_state=SimpleNamespace(registry=DEFAULT_SKILL_REGISTRY),
            readable_devices=lambda: original_readable,
        )
        for target in {report.target_ref for report in independent_reports.values()
                       if report.coverage == "FULL_MECHANISM"}:
            support, _, _ = independent_report_gate(
                authority_context, target, cognition_material, tx=tx,
            )
            eligible.update(support)
    return {
        "epistemic_state": {"hypotheses": [
            row.model_dump(mode="json") | {
                "evidence_assessment": None if current_status[row.ref] == "UNASSESSED"
                else current_status[row.ref],
            } for row in summary.hypotheses
        ]},
        "supporting_spans": [
            span.model_dump(mode="json") for ref, span in all_spans.items()
            if epochs_known and (state.has_cognition or independent_reports) and raw_material(ref)
        ],
        "verification_reports": report_audit(
            tuple(independent_reports.values()), events, case.diagnosis_result,
            delivered=delivered_reports, current=current_reports, eligible=eligible,
        ),
        "history_limitations": limitations,
        "cognition_graph": graph,
        "metrics": {
            "device_reads": 0,
            "llm_calls": 0,
            "history_seconds": authority_seconds,
            "material_recheck_seconds": perf_counter() - material_started,
        },
    }
