"""Bounded, shared access to committed Case material for one Agent invocation."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from re import fullmatch
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger, wire_balance
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import (
    ReferenceIssue,
    bind_delivered_version,
    canonical_ref,

    note_topology_delivery,
    present_topology_versions,
    require_reference,
    resolve_evidence,
    topology_version,
)
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, ObjectType, ObservationStatus
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import (
    EvidenceAction,
    EvidenceQuote,
    EvidenceSpan,
    QueryTopologyAction,
    ReadEvidenceAction,
    RecallEvidenceAction,
    RecallTarget,
    SearchEvidenceAction,
)
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.relations import ReferenceAssociations
from anthill.contracts.paths import PathQuery, PathResult
from anthill.contracts.relations import RouteObservation
from anthill.diagnosis.agents.native_tools import project_topology_material
from anthill.evidence.ledger import InvalidationKind
from anthill.evidence.observations import observation_version_scope
from anthill.network.cli_topology import (
    archived_cli_source,
    scoped_public_ipv4_route,
    source_locator,
)
from anthill.network.raw_outputs import (
    MAX_CAPTURE_BYTES,
    MAX_WINDOW_BYTES,
    RawOutputError,
    RawOutputWindow,
)
from anthill.network.route_projection import (
    LOC_RIB_PROJECTION_VERSION,
    PEER_PROJECTION_VERSION,
    ROUTE_PROJECTION_VERSIONS,
    project_loc_rib_route,
    project_peer_route,
)
from anthill.network.topology_query import TopologySelection, object_within_devices
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

ACCESS_RESOURCES = (BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES, BudgetResource.MODEL_RAW_BYTES)
ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: None,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    BudgetResource.MODEL_RAW_BYTES: 128 * 1024,
}
ROLE_RAW_TURN_BYTES = dict.fromkeys(("scoping", "general", "verifier"), 32 * 1024)
# Preserve the existing first-delivery reservation independently of the send cap.
VERIFICATION_RAW_PROTECTION = 24 * 1024
RECENT_EXPLORATION_DECISIONS = 3


def coverage_principal(actor: str) -> str:
    """Stable first-delivery principal: role, or one HVA Assignment."""
    if actor.startswith("assignment:"):
        return actor
    if actor.startswith("diagnosis.general"):
        return "diagnosis:general"
    if actor.startswith("diagnosis.scoping"):
        return actor
    parts = actor.split(":")
    if len(parts) >= 2 and parts[0] == "diagnosis":
        return f"{parts[0]}:{parts[1]}"
    return actor

_TEXT_OPERATIONS = {"search", "restore"}
_ACCESS_ERRORS = (BudgetExceeded, PermissionDenied, ContractViolation, UnsupportedCapability)
_REUSABLE_TOPOLOGY_MODES = {
    "LIST_DEVICES", "GET_NODE", "GET_RELATIONS", "GET_NEIGHBORS", "GET_DEPENDENCIES", "FIND_ADDRESS",
}


def projection_basis(context: dict, *, explicit=(), confirmed_counter_reports=()) -> tuple[set[str], set[str]]:
    """Extract bounded signal from the existing, authorized knowledge projection.

    The visible graph is already version-checked. A graph edge alone never
    grants decision priority; only the Host-selected independent reports do.
    """
    decisions = {ref for ref in explicit if isinstance(ref, str)}
    graph = context.get("cognition_graph") or {}
    associated = {node["ref"] for node in graph.get("nodes", ())
                  if node.get("kind") == "evidence" and isinstance(node.get("ref"), str)}
    for report in confirmed_counter_reports:
        if (report.get("status", report.get("conclusion")) == "REFUTED"
                and report.get("coverage") == "FULL_MECHANISM"
                and report.get("execution_outcome") in {"COMPLETED", "PARTIAL"}):
            decisions.update(ref for ref in report.get("material_refs", ()) if isinstance(ref, str))
    return decisions, associated


@dataclass(frozen=True, slots=True)
class Receipt:
    case_id: str
    observation_id: str
    stream: OutputStream
    start: int
    end: int
    blob_digest: str
    slice_digest: str
    raw_ref: RawOutputRef
    epoch_match: str
    epochs: tuple[object, ...]
    task_revision: int

    @property
    def source(self) -> tuple[object, ...]:
        return (
            self.case_id, self.task_revision, self.epochs, self.observation_id,
            self.stream, self.blob_digest,
        )

    @property
    def locator(self) -> tuple[object, ...]:
        return (*self.source, self.start, self.end)

    def covers(self, other: "Receipt") -> bool:
        return self.source == other.source and self.start <= other.start < other.end <= self.end

    def audit(self, identity: str) -> dict[str, JsonValue]:
        return {
            "receipt_id": identity, "observation_id": self.observation_id, "stream": self.stream,
            "start_byte": self.start, "end_byte": self.end, "blob_digest": self.blob_digest,
            "slice_digest": self.slice_digest,
        }


def _retained_span_id(case_id: str, receipt: Receipt) -> str:
    return "span:" + sha256(dumps([
        case_id, receipt.observation_id, receipt.stream, receipt.blob_digest,
        receipt.start, receipt.end,
    ]).encode()).hexdigest()


def topology_source_lookup(
    store: SQLiteDomainStore, case: CaseRecord, trace: DiagnosisTrace, epochs: ContextEpochs,
    *, allow_text: bool, scan_limit: int,
    permits_observation: Callable[[ObservationRecord], bool] | None = None,
    permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
    observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
) -> Callable[[str], str | None]:
    """Verify committed provenance once per projection, without granting delivery rights."""
    remaining = min(MAX_CAPTURE_BYTES, scan_limit)
    captures: dict[tuple[str, int], bytes | None] = {}
    roots: dict[str, tuple[ObservationRecord, RawOutputRef] | None] = {}
    resolved: dict[str, str | None] = {}
    events = {
        f"receipt:{item['payload'].get('receipt_id')}": item["payload"]
        for item in trace.events if item.get("kind") == "evidence_window_delivered"
        and item["payload"].get("substantive")
    } if trace.case_id == case.case_id else {}
    events.update({row["evidence_ref"]: row for row in tuple(events.values()) if row.get("evidence_ref")})
    evidence: dict[str, EvidenceRecord] | None = None
    raw_store = store.raw_outputs(case.case_id)

    def scan(count: int) -> None:
        nonlocal remaining
        if count > remaining:
            raise ContractViolation("TOPOLOGY_PROVENANCE_SCAN_LIMIT")
        remaining -= count

    def capture(observation_id: str) -> tuple[ObservationRecord, RawOutputRef] | None:
        if observation_id not in roots:
            roots[observation_id] = None
            row, raw = store.authorized_raw_ref(case, observation_id, "stdout")
            if (
                row.status is not ObservationStatus.SUCCEEDED
                or permits_observation is not None and not permits_observation(row)
                or permits_raw is not None and not permits_raw(row, "stdout")
                or observation_is_fresh is not None and not observation_is_fresh(row)
            ):
                return None
            with store.transaction(write=False) as tx:
                if tx.invalidations(case.case_id, f"ev:{observation_id}:raw-cli"):
                    return None
            roots[observation_id] = row, raw
        return roots[observation_id]

    def verify(ref: str) -> str | None:
        nonlocal evidence
        window = None
        event = None
        locator = source_locator(ref)
        structured = locator is not None
        if locator is not None:
            observation_id, digest, start, end = locator
        elif ref.startswith("ev:"):
            if evidence is None:
                with store.transaction(write=False) as tx:
                    evidence = {item.evidence_id: item for item in tx.evidence(case.case_id)}
            record = evidence.get(ref)
            if record is None:
                return None
            structured = record.fact.get("kind") == VRP_TOPOLOGY_FACT
            if not (structured or allow_text):
                return None
            observation_id = record.observation_id
            digest = record.fact.get("stdout_digest" if structured else "archive_digest")
        elif not allow_text:
            return None
        elif event := events.get(ref):
            if event.get("stream") != "stdout":
                return None
            observation_id, digest = event.get("observation_id"), event.get("blob_digest")
            window = event.get("start_byte"), event.get("end_byte"), event.get("slice_digest")
        elif ref.startswith("span:"):
            with store.transaction(write=False) as tx:
                span = tx.span(case.case_id, ref)
            if span is None or span.stream != "stdout":
                return None
            observation_id, digest = span.observation_id, span.blob_digest
            window = span.start_byte, span.end_byte, span.slice_digest
        else:
            return None
        if not isinstance(observation_id, str) or not (source := capture(observation_id)):
            return None
        row, raw = source
        if raw.digest != digest or (event and any(
            key in event and event[key] != row.payload.get(key) for key in ContextEpochs.model_fields
        )):
            return None
        if locator is not None and not 0 <= start < end <= raw.captured_bytes:
            return None
        if not structured and any(
            new is not None and (old := row.payload.get(name)) is not None and new != old
            for name, new in epochs.model_dump().items()
        ):
            return None
        if window is not None:
            start, end, slice_digest = window
            if type(start) is not int or type(end) is not int or not (
                0 <= start < end <= raw.captured_bytes and end - start <= MAX_WINDOW_BYTES
            ):
                return None
        key = raw.digest, raw.captured_bytes
        if key not in captures:
            captures[key] = None
            if raw.captured_bytes <= remaining:
                captures[key] = raw_store.read_capture(*key, account=scan)
        data = captures[key]
        if data is None or (window is not None and sha256(data[start:end]).hexdigest() != slice_digest):
            return None
        return observation_id

    def resolve(ref: str) -> str | None:
        if ref not in resolved:
            try:
                resolved[ref] = verify(ref)
            except _ACCESS_ERRORS:
                resolved[ref] = None
        return resolved[ref]

    return resolve


class EvidenceAccess:
    def __init__(
        self, *, store: SQLiteDomainStore, case: Callable[[], CaseRecord], actor: str,
        allow_text: bool, budget: BudgetLedger, trace: DiagnosisTrace, epochs: ContextEpochs,
        remaining_seconds: Callable[[], float],
        persist_budget: Callable[[DomainTransaction], None],
        relations: Callable[[], TopologySelection] | None = None,
        path_query: Callable[[PathQuery], PathResult] | None = None,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
        raw_turn_bytes: int = ROLE_RAW_TURN_BYTES["general"],
        availability: Callable[[BudgetResource], int | float | None] | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
        publish_evidence: Callable[[EvidenceRecord], None] | None = None,
        principal_confirmed_coverage: dict | None = None,
    ) -> None:
        self.store = store
        self.case = case
        self.actor = actor
        self.allow_text = allow_text
        self.budget = budget
        self.trace = trace
        self.epochs = epochs
        self.seconds = remaining_seconds
        self.persist_budget = persist_budget
        self.relations = relations
        self.recall_rows: Callable[[RecallTarget], tuple[object, list[dict]]] | None = None
        self.path_query = path_query
        self.publish_evidence = publish_evidence
        self.topology_devices: Callable[[], frozenset[str]] | None = None
        self.replay_commands: Callable[[str], tuple[str, ...] | None] | None = None
        self.topology_query_stamp: Callable[[], object] | None = None
        self.permits_observation = permits_observation
        self.permits_raw = permits_raw
        self.raw_turn_bytes = raw_turn_bytes
        self.available = availability or (
            lambda resource: budget.remaining(resource) if resource == BudgetResource.EVIDENCE_ACCESS
            else budget.available(resource)
        )
        self.observation_is_fresh = observation_is_fresh
        self._substantive_receipts: set[str] = set()
        self._working_set: dict[str, tuple[int, int]] = {}
        self._working_plan: dict[str, tuple[Receipt, int, int]] = {}
        # Projection-local metadata, never a source of Evidence or delivery authority.
        self._recent_exploration: dict[tuple, int] = {}
        self._access_recency: dict[tuple, int] = {}
        self._pending_projection: dict[tuple, tuple[Receipt, str, str, list[tuple[int, int]]]] = {}
        self._projection_exploration: set[tuple] = set()
        self._projection_touches: set[tuple] = set()
        self._access_sequence = 0
        self._working_set_omissions: list[dict] = []
        self._visible_receipts: tuple[str, ...] = ()
        self._unavailable_windows: set[tuple[object, ...]] = set()
        self._retained_deliveries: dict[str, bool] = {}
        self.used_spans: set[str] = set()
        self._delivered_topology_versions: dict[str, set[int | str]] = {}
        self.receipts: dict[str, Receipt] = {}
        self._pending: dict[str, Receipt] = {}
        self._pending_raw: dict[str, int] = {}
        self._principal_coverage = (
            principal_confirmed_coverage if principal_confirmed_coverage is not None else {}
        )
        self._principal_coverage.setdefault("ranges", {})
        self._principal_coverage.setdefault("projections", set())
        self._staged_spans: dict[str, EvidenceSpan] = {}
        self._cursors: dict[str, tuple[str, int, int, tuple[str, ...]]] = {}
        self._verified_archive_stamps: dict[tuple[str, OutputStream, str], tuple[int, ...]] = {}
        self._presented: set[tuple[object, ...]] = set()
        self._query_results: dict[str, tuple[object, dict, int | None]] = {}
        self._feedback: dict[str, JsonValue] | None = None
        self._feedback_origin: tuple[str, EvidenceAction, str, int] | None = None
        self._feedback_raw_ref: RawOutputRef | None = None
        self._feedback_epoch: tuple[str, tuple[object, ...]] | None = None
        self._last_missing_ref: tuple[str, str] | None = None

    def _span_identity(self, receipt: Receipt) -> str:
        """Reuse a matching legacy identity without extending any receipt authority."""
        case_id = self.case().case_id
        legacy = "span:" + sha256(dumps([
            case_id, receipt.observation_id, receipt.stream,
            receipt.start, receipt.end, receipt.slice_digest,
        ]).encode()).hexdigest()
        with self.store.transaction(write=False) as tx:
            stored = tx.span(case_id, legacy)
        if stored is not None:
            if (stored.observation_id, stored.stream, stored.blob_digest, stored.start_byte,
                    stored.end_byte, stored.slice_digest) != (
                    receipt.observation_id, receipt.stream, receipt.blob_digest, receipt.start,
                    receipt.end, receipt.slice_digest):
                raise ContractViolation("EVIDENCE_LEGACY_SPAN_CONFLICT")
            return legacy
        return _retained_span_id(case_id, receipt)

    def _window_evidence_ref(self, receipt: Receipt) -> dict[str, str]:
        try:
            return {"evidence_ref": self._span_identity(receipt)}
        except ContractViolation as exc:
            if str(exc) != "EVIDENCE_LEGACY_SPAN_CONFLICT":
                raise
            # Preserve the authentic raw window. A conflicting historical span
            # cannot give this window a directly citable identity.
            return {}

    def spans(self, *, limit: int | None = 12) -> tuple[EvidenceSpan, ...]:
        case = self.case()
        with self.store.transaction(write=False) as tx:
            rows = tx.spans(case.case_id, limit=-1 if limit is None else limit)
        return tuple(span for span in rows if self.has_span(span.span_id))

    def has_span(self, span_id: str) -> bool:
        return self.visible_span(span_id) is not None

    def visible_span(self, span_id: str) -> EvidenceSpan | None:
        if not self.allow_text:
            return None
        try:
            return self._span(span_id)
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return None

    def _span(self, span_id: str) -> EvidenceSpan:
        return self.resolve_span(span_id, "span_id", current=False)[0]

    def resolve_span(
        self, span_id: str, field: str, *, current: bool = True, delivered: bool = False,
    ) -> tuple[EvidenceSpan, ObservationRecord]:
        case = self.case()
        with self.store.transaction(write=False) as tx:
            span = tx.span(case.case_id, span_id, include_delivered=True)
        require_reference("EVIDENCE_SPAN", field, span_id, exists=span is not None)
        assert span is not None
        if not self.allow_text:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, span_id)
        try:
            row, ref = self._raw_ref(span.observation_id, span.stream)
        except PermissionDenied:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, span_id) from None
        except (ContractViolation, UnsupportedCapability) as exc:
            if str(exc) == "RAW_OUTPUT_CASE_CONTEXT_MISMATCH":
                raise
            raise ReferenceIssue("EVIDENCE_SPAN", "SOURCE_UNAVAILABLE", field, span_id) from None
        if ref.digest != span.blob_digest or span.end_byte > ref.captured_bytes:
            raise ReferenceIssue("EVIDENCE_SPAN", "RANGE_MISMATCH", field, span_id)
        with self.store.transaction(write=False) as tx:
            active = not tx.invalidations(case.case_id, f"ev:{row.observation_id}:raw-cli")
        require_reference(
            "EVIDENCE_SPAN", field, span_id, exists=True,
            applicable=not current or active and self._epoch(row) != "HISTORICAL",
            delivered=not delivered or self._delivered(span, row, substantive=True),
        )
        return span, row

    def _admits(self, row: ObservationRecord) -> bool:
        return self.permits_observation is None or self.permits_observation(row)

    def _raw_ref(
        self, observation_id: str, stream: OutputStream,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        row, ref = self.store.authorized_raw_ref(self.case(), observation_id, stream)
        if not self._admits(row):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        # A previous receipt or provenance link cannot authorize a capture that
        # has since been declared unreliable. Ordinary version replacement is
        # separate; current-only consumers already enforce their own validity.
        with self.store.transaction(write=False) as tx:
            if any(event.kind is not InvalidationKind.SUPERSEDED
                   for event in tx.invalidations(row.case_id, f"ev:{observation_id}:raw-cli")):
                raise PermissionDenied("EVIDENCE_ARCHIVE_SOURCE_INVALIDATED")
        if self.permits_raw is not None and not self.permits_raw(row, stream):
            if self._epoch(row) == "HISTORICAL":
                raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        return row, ref

    def _route_source(self, observation_id: str) -> tuple[ObservationRecord, RawOutputRef]:
        row, ref = self.store.authorized_raw_ref(self.case(), observation_id, "stdout")
        if (
            not self.allow_text or not self._admits(row) or row.operation != "READ_BGP_ROUTE"
            or row.status is not ObservationStatus.SUCCEEDED or row.truncated
            or row.normalization_status in {"FAILED", "UNSUPPORTED"}
            or self._epoch(row) == "HISTORICAL"
            or (self.observation_is_fresh is not None and not self.observation_is_fresh(row))
            or any(expected is None or row.payload.get(name) != expected
                   for name, expected in self.epochs.model_dump().items())
            or self._route_version(row) is None
            or ref.truncated or ref.capture_complete is not True
        ):
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        with self.store.transaction(write=False) as tx:
            if tx.invalidations(row.case_id, f"ev:{row.observation_id}:raw-cli"):
                raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
        return row, ref

    def projection_is_current(self, record: EvidenceRecord) -> bool:
        try:
            row, ref = self._route_source(record.observation_id)
        except _ACCESS_ERRORS:
            return False
        return record.case_id == row.case_id and record.evidence_id == self._route_id(row, ref)

    def route_projection_bytes(self, observation_id: str) -> int | None:
        """Check archive availability and the trusted selector before scheduling a projection."""
        try:
            row, ref = self._route_source(observation_id)
            self.store.raw_outputs(row.case_id).assert_archived(ref.digest, ref.captured_bytes)
        except _ACCESS_ERRORS:
            return None
        return ref.captured_bytes

    def _route_record(
        self, row: ObservationRecord, ref: RawOutputRef, account: Callable[[int], None],
    ) -> EvidenceRecord:
        assert row.request is not None
        raw = self.store.raw_outputs(row.case_id).read_capture(
            ref.digest, ref.captured_bytes, account=account,
        )
        version = self._route_version(row)
        loc_rib = version == LOC_RIB_PROJECTION_VERSION
        parser = project_loc_rib_route if loc_rib else project_peer_route
        try:
            projected = parser(row.request, row, raw)
        except ContractViolation:
            raise ContractViolation(
                "LOC_RIB_PROJECTION_UNAVAILABLE" if loc_rib else "PEER_VIEW_PROJECTION_UNAVAILABLE"
            ) from None
        selector = row.request.scope.model_dump(mode="json") | row.request.args
        kind = "bgp_loc_rib_prefix_projection" if loc_rib else "bgp_peer_prefix_projection"
        domain = "bgp-loc-rib-prefix" if loc_rib else "bgp-peer-prefix"
        subject = f"{domain}:{row.device}:{dumps(selector, sort_keys=True)}"
        return EvidenceRecord(
            evidence_id=self._route_id(row, ref), case_id=row.case_id,
            observation_id=row.observation_id, subject_key=subject,
            fact={"kind": kind, "device": row.device,
                  "archive_digest": ref.digest, **projected},
            coverage=Coverage(domain=subject, completeness=projected["completeness"],
                              negative_proof="CLOSED_WORLD" if loc_rib else "OPEN_WORLD"),
            version=VersionAnchor(
                observed_at=row.collected_at, config_epoch=row.payload.get("config_epoch"),
                state_epoch=row.payload.get("state_epoch"), version_scope=observation_version_scope(row),
                collection_started_at=row.collection_started_at,
                collection_ended_at=row.collection_ended_at,
            ),
            capability=row.operation, parser_version=version,
            semantic_model_version=version, origin="OBSERVED_STATE",
            initiator=row.initiator, executor=row.executor, task_ref=row.task_ref,
        )

    @staticmethod
    def _route_version(row: ObservationRecord) -> str | None:
        capture = row.payload.get("capture_scope")
        if not isinstance(capture, dict) or capture.get("requested_semantics") != "exact_prefix":
            return None
        if capture.get("capture") == "PEER_VIEW":
            return PEER_PROJECTION_VERSION
        if capture.get("capture") == "PREFIX_AND_MORE_SPECIFICS" and capture.get("view") == "loc_rib":
            return LOC_RIB_PROJECTION_VERSION
        return None

    def _route_id(self, row: ObservationRecord, ref: RawOutputRef) -> str:
        return f"ev:{row.observation_id}:{self._route_version(row)}:{ref.digest}"

    def publish_route_projection(self, observation_id: str) -> bool:
        """Host publishes loc-rib/peer projection from an authorized capture. Not an Agent look."""
        if self.publish_evidence is None or self.seconds() <= 0:
            return False
        try:
            row, ref = self._route_source(observation_id)
        except _ACCESS_ERRORS:
            return False
        if self._route_version(row) != LOC_RIB_PROJECTION_VERSION:
            return False
        evidence_id = self._route_id(row, ref)
        try:
            self._resolve_pool_evidence(evidence_id)
            return False
        except ReferenceIssue as exc:
            if exc.code != "EVIDENCE_NOT_FOUND":
                return False
        scan = BudgetResource.ARCHIVE_SCAN_BYTES
        if ref.captured_bytes > self.available(scan):
            return False
        call = uuid4().hex
        spent: dict[BudgetResource, int] = {}
        self.budget.reserve(call, {scan: ref.captured_bytes})
        try:
            projection = self._route_record(
                row, ref, lambda count: spent.update({scan: count}),
            )
        except _ACCESS_ERRORS:
            self.budget.commit(call, spent)
            return False
        event = {
            "operation": "route_projection", "status": "OK", "actor": self.actor,
            "action_id": call, "observation_ids": [observation_id],
            "projected_evidence_id": projection.evidence_id,
            "usage": {key.value: value for key, value in spent.items()},
            "case_revision": self.case().revision,
        }

        def commit(tx: DomainTransaction) -> None:
            tx.append_evidence(projection)
            self.persist_budget(tx)

        self.trace.append("evidence_access", event, commit=commit)
        self.publish_evidence(projection)
        self.budget.commit(call, spent)
        return True

    def archived_stdout_hint(
        self, observation_id: str, *, include_incomplete: bool = False, current_only: bool = False,
    ) -> dict[str, JsonValue] | None:
        """Describe a reusable stream through the same authorization as a window read."""
        if not self.allow_text:
            return None
        try:
            row, ref = (
                self._require_current_stdout(observation_id) if current_only
                else self._raw_ref(observation_id, "stdout")
            )
            if (not ref.capture_complete and not include_incomplete) or not ref.captured_bytes:
                return None
            self.store.raw_outputs(row.case_id).assert_archived(ref.digest, ref.captured_bytes)
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return None
        return {
            "observation_ids": [observation_id],
            "capture_ref": observation_id,
            "stream": ref.stream,
            "captured_bytes": ref.captured_bytes,
            "truncated": ref.truncated,
            "capture_complete": ref.capture_complete,
        }

    def delivered_span(self, span_id: str, *, substantive: bool = False) -> bool:
        try:
            span, row = self.resolve_span(span_id, "span_id")
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return False
        return self._delivered(span, row, substantive)

    def _delivered(
        self, span: EvidenceSpan, row: ObservationRecord, substantive: bool,
    ) -> bool:
        if substantive and (
            row.status is not ObservationStatus.SUCCEEDED or span.stream != "stdout"
        ):
            return False
        if span.span_id in self._retained_deliveries:
            if not substantive or self._retained_deliveries[span.span_id]:
                return True
        return any(
            receipt.observation_id == span.observation_id and receipt.stream == span.stream
            and receipt.blob_digest == span.blob_digest
            and receipt.task_revision == self.case().task.revision
            and (receipt.start, receipt.end, receipt.slice_digest)
            == (span.start_byte, span.end_byte, span.slice_digest)
            and (not substantive or identity in self._substantive_receipts)
            for identity, receipt in self.receipts.items()
        )

    def verified_span_source(
        self, span_id: str, *, substantive: bool = False,
    ) -> ObservationRecord | None:
        """Recheck the committed slice and its original source for current consumption."""
        try:
            if not self.allow_text:
                return None
            span = self._staged_spans.get(span_id)
            if span is not None:
                row, ref = self._raw_ref(span.observation_id, span.stream)
                if self._epoch(row) != "HISTORICAL" and ref.digest == span.blob_digest:
                    return row
                return None
            span, row = self.resolve_span(span_id, "span_refs", delivered=True)
            if substantive and not self._delivered(span, row, substantive=True):
                return None
            window = self.store.read_raw_output(
                self.case(), span.observation_id, span.stream,
                byte_range=(span.start_byte, span.end_byte),
            )
            if sha256(window.data).hexdigest() == span.slice_digest:
                return row
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return None
        return None

    def span_citation_receipts(self, span: EvidenceSpan, row: ObservationRecord) -> tuple[str, ...]:
        """Identify this actor's confirmed stdout coverage for an admitted direct citation."""
        exact = []
        coverage = []
        for identity, receipt in self.receipts.items():
            if (identity not in self._substantive_receipts or receipt.observation_id != row.observation_id
                    or receipt.stream != span.stream or receipt.blob_digest != span.blob_digest
                    or receipt.task_revision != self.case().task.revision
                    or (receipt.epoch_match, receipt.epochs) != self._epoch_snapshot(row)):
                continue
            if (receipt.start, receipt.end, receipt.slice_digest) == (
                span.start_byte, span.end_byte, span.slice_digest,
            ):
                exact.append(identity)
            elif receipt.start < span.end_byte and span.start_byte < receipt.end:
                coverage.append((receipt.start, receipt.end, identity))
        if exact:
            return (exact[-1],)
        if (self._retained_deliveries.get(span.span_id)
                and not self._range_gaps((span.start_byte, span.end_byte), coverage)):
            return tuple(identity for _, _, identity in coverage)
        return ()

    def complete_stdout_receipts(self, row: ObservationRecord, ref: RawOutputRef) -> tuple[str, ...]:
        """Cover one immutable stdout using only this actor's applicable, confirmed windows."""
        bounds = (0, ref.captured_bytes)
        spans, _ = self._receipt_coverage(row, ref, bounds)
        spans = [part for part in spans if part[2] in self._substantive_receipts]
        if self._range_gaps(bounds, spans):
            return ()
        return tuple(identity for _, _, identity in spans)

    def citation_receipts(self, ref: str, field: str) -> tuple[str, ...]:
        """Capture this actor's receipt at citation time, after the material gate."""
        if ref.startswith("receipt:"):
            return (ref.removeprefix("receipt:"),)
        if ref.startswith("span:"):
            span, row = self.resolve_span(ref, field, delivered=True)
            return self.span_citation_receipts(span, row)
        return ()

    def _current_receipt_source(self, receipt: Receipt) -> tuple[ObservationRecord, RawOutputRef]:
        if (
            not self.allow_text or receipt.case_id != self.case().case_id
            or receipt.task_revision != self.case().task.revision
        ):
            raise PermissionDenied("EVIDENCE_RECEIPT_CONTEXT_CHANGED")
        row, blob = self._raw_ref(receipt.observation_id, receipt.stream)
        if (
            self._epoch(row) == "HISTORICAL" or blob != receipt.raw_ref
            or self._epoch_snapshot(row) != (receipt.epoch_match, receipt.epochs)
        ):
            raise ContractViolation("EVIDENCE_RECEIPT_SOURCE_CHANGED")
        return row, blob

    def _scan_receipt(self, receipt: Receipt, spent: dict[BudgetResource, int]) -> bytes:
        resource = BudgetResource.ARCHIVE_SCAN_BYTES
        size = receipt.raw_ref.captured_bytes
        if size > self.available(resource):
            raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
        call = "receipt-scan:" + uuid4().hex
        self.budget.reserve(call, {resource: size})
        try:
            window = self.store.read_raw_output(
                self.case(), receipt.observation_id, receipt.stream,
                byte_range=(receipt.start, receipt.end),
                account=lambda count: spent.update({resource: count}),
            )
            if window.ref != receipt.raw_ref or sha256(window.data).hexdigest() != receipt.slice_digest:
                raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
            self._unavailable_windows.discard(receipt.locator)
            return window.data
        except ContractViolation:
            self._unavailable_windows.add(receipt.locator)
            raise
        finally:
            self.budget.commit(call, spent)

    def delivered_answer_receipts(self, ref: str, *, verify_archive: bool = False) -> tuple[str, ...]:
        """Resolve substantive windows already delivered to this actor and still applicable."""
        if not self.allow_text:
            return ()
        allowed = []
        seen = set()
        candidates = reversed(self.receipts.items())
        if (identity := ref.removeprefix("receipt:")) in self.receipts:
            candidates = ((identity, self.receipts[identity]),)
        for identity, receipt in candidates:
            canonical = f"receipt:{identity}"
            if (
                ref not in {identity, canonical, receipt.observation_id}
                or identity not in self._substantive_receipts or receipt.stream != "stdout"
                or receipt.locator in seen
                or (not verify_archive and receipt.locator in self._unavailable_windows)
            ):
                continue
            try:
                row, _ = self._current_receipt_source(receipt)
                if row.status is not ObservationStatus.SUCCEEDED:
                    continue
                if verify_archive:
                    spent: dict[BudgetResource, int] = {}
                    try:
                        self._scan_receipt(receipt, spent)
                    finally:
                        self.trace.append("evidence_reference_revalidated", {
                            "actor": self.actor, **receipt.audit(identity),
                            "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
                        }, commit=self.persist_budget)
            except _ACCESS_ERRORS:
                continue
            allowed.append(canonical)
            seen.add(receipt.locator)
            if len(allowed) == 8:
                break
        return tuple(allowed)

    def confirmed_stdout_receipt(self, ref: str) -> Receipt | None:
        """Resolve an exact, substantive window delivered to this actor."""
        identity = ref.removeprefix("receipt:")
        if identity in self.receipts and self.delivered_answer_receipts(identity):
            return self.receipts[identity]
        return None

    def _scoping_assertion_material(
        self, refs: Collection[str], cache: dict, *, recheck_only: bool,
    ) -> tuple[tuple[ObservationRecord, RawOutputRef, int, int, bytes], ...]:
        """Resolve exact substantive actor-owned windows and verify each capture once per call."""
        if not refs or not self.allow_text:
            raise PermissionDenied("TOPOLOGY_SOURCE_UNAVAILABLE")
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        case = self.case()
        archive = self.store.raw_outputs(case.case_id)
        material = []

        def archive_stamp(raw: RawOutputRef) -> tuple[int, ...]:
            try:
                return archive.archive_stamp(raw.digest, raw.captured_bytes)
            except RawOutputError as exc:
                raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED") from exc

        for ref in dict.fromkeys(refs):
            if ref.startswith("span:"):
                span, observation = self.resolve_span(ref, "basis_refs", delivered=True)
                if span.stream != "stdout":
                    raise PermissionDenied("TOPOLOGY_SOURCE_UNAVAILABLE")
                row, raw = self._raw_ref(observation.observation_id, "stdout")
                start, end, digest = span.start_byte, span.end_byte, span.slice_digest
            else:
                # Do not bind a bare observation ID or let it choose a window.
                identity = ref.removeprefix("receipt:")
                receipt = self.receipts.get(identity)
                if (
                    receipt is None or identity not in self._substantive_receipts
                    or receipt.stream != "stdout" or receipt.locator in self._unavailable_windows
                ):
                    raise PermissionDenied("TOPOLOGY_SOURCE_UNAVAILABLE")
                row, raw = self._current_receipt_source(receipt)
                start, end, digest = receipt.start, receipt.end, receipt.slice_digest
            with self.store.transaction(write=False) as tx:
                if tx.get(case.case_id).task != case.task or tx.invalidations(
                    case.case_id, f"ev:{row.observation_id}:raw-cli",
                ):
                    raise PermissionDenied("TOPOLOGY_SOURCE_UNAVAILABLE")
            if (
                row.status is not ObservationStatus.SUCCEEDED or self._epoch(row) != "MATCH"
                or not 0 <= start < end <= raw.captured_bytes <= MAX_CAPTURE_BYTES
            ):
                raise ContractViolation("TOPOLOGY_SOURCE_UNAVAILABLE")
            stamp = archive_stamp(raw)
            identity = (
                case.case_id, self.actor, case.task.revision, self._epoch_snapshot(row),
                row.observation_id, raw.stream, raw.digest, raw.captured_bytes,
            )
            if (saved := cache.get(identity)) is not None:
                old_stamp, data = saved
                if old_stamp != stamp or data is None:
                    raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED")
            elif recheck_only:
                raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED")
            else:
                resource = BudgetResource.ARCHIVE_SCAN_BYTES
                scratch_remaining = MAX_CAPTURE_BYTES - sum(key[-1] for key in cache)
                if raw.captured_bytes > min(self.available(resource), scratch_remaining):
                    raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                key = "structural-assertion-scan:" + uuid4().hex
                spent: dict[BudgetResource, int] = {}
                cache[identity] = (stamp, None)
                self.budget.reserve(key, {resource: raw.captured_bytes})
                try:
                    data = archive.read_capture(
                        raw.digest, raw.captured_bytes,
                        account=lambda count: spent.update({resource: count}),
                    )
                    if archive_stamp(raw) != stamp:
                        raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED")
                    cache[identity] = (stamp, data)
                except RawOutputError as exc:
                    raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED") from exc
                finally:
                    self.budget.commit(key, spent)
                    if spent:
                        self.trace.append("scoping_assertion_archive_scanned", {
                            "actor": self.actor, "observation_id": row.observation_id,
                            "archive_scan_bytes": spent[resource],
                        }, commit=self.persist_budget)
            if sha256(data[start:end]).hexdigest() != digest:
                raise ContractViolation("RAW_OUTPUT_ARCHIVE_FAILED")
            material.append((row, raw, start, end, data))
        return tuple(material)

    def scoping_assertion_windows(
        self, refs: Collection[str], cache: dict, *, recheck_only: bool = False,
    ) -> tuple[tuple[ObservationRecord, RawOutputRef, int, int, bytes], ...]:
        """Return cited bytes only; uncited capture contents never enter open interpretation."""
        return tuple(
            (row, raw, start, end, data[start:end])
            for row, raw, start, end, data in self._scoping_assertion_material(
                refs, cache, recheck_only=recheck_only,
            )
        )

    def scoping_route_support(
        self, refs: Collection[str], expected: RouteObservation, device: str, cache: dict, *,
        recheck_only: bool = False,
    ) -> tuple[str, ...]:
        """Return exact parser locators for a route proven by cited current stdout."""
        grouped = {}
        for row, raw, start, end, data in self._scoping_assertion_material(
            refs, cache, recheck_only=recheck_only,
        ):
            if row.device.upper() != device.upper():
                raise PermissionDenied("TOPOLOGY_SOURCE_SCOPE_MISMATCH")
            item = grouped.setdefault((row.observation_id, raw.digest), (row, raw, data, []))
            item[-1].append((start, end))
        if len(grouped) != 1:
            raise ContractViolation("TOPOLOGY_ROUTE_SUPPORT_MISMATCH")
        [(row, raw, data, cited)] = grouped.values()
        ranges = scoped_public_ipv4_route(row, raw, data, cited, expected)
        if not ranges or any(end <= ranges[0][0] or start >= ranges[-1][1] for start, end in cited):
            raise ContractViolation("TOPOLOGY_ROUTE_SUPPORT_MISMATCH")
        return archived_cli_source(row.observation_id, raw.digest, ranges).refs

    def raw_cognition_issue(self, observation_id: str, field: str, ref: str, *, delivered: bool) -> ReferenceIssue:
        """Offer only current, role-owned stdout ranges when a model cites a raw locator."""
        refs = []
        if delivered:
            sources = self.topology_sources()
            for candidate in self.delivered_answer_receipts(observation_id):
                receipt = self.receipts[candidate.removeprefix("receipt:")]
                if sources(candidate) == observation_id:
                    refs.append({"ref": candidate, "byte_range": [receipt.start, receipt.end]})
        guidance = (
            "Use a listed receipt for its confirmed byte range. A bare raw-cli ID only locates the capture."
            if refs else
            "A bare raw-cli ID only locates the capture. Cite a delivered normalized fact or use "
            "look to restore the needed archive range and cite its receipt."
        )
        return ReferenceIssue(
            "EVIDENCE", "QUOTE_REQUIRED" if refs or not delivered else "NOT_DELIVERED", field, ref,
            guidance=guidance, details={
                "observation_id": observation_id,
                **({"usable_receipts": refs} if refs else {}),
            },
        )

    def topology_receipt_problem(self, ref: str) -> str:
        """Explain an unavailable reference using only this role's own delivery state."""
        if not self.allow_text:
            return "Raw evidence is not authorized for this role."
        identity = ref.removeprefix("receipt:")
        receipt = self.receipts.get(identity)
        if receipt is None or identity not in self._substantive_receipts:
            return "No applicable stdout window was confirmed for this role. Use a delivered source_ref."
        try:
            self._current_receipt_source(receipt)
        except (PermissionDenied, UnsupportedCapability):
            return "The window is outside current Case or role authorization."
        except ContractViolation:
            return "The window is stale or its archive no longer matches. Obtain current authorized material."
        return "The confirmed stdout window is no longer available. Obtain current authorized material."

    def stdout_coverage(
        self, observation_id: str, *, expected_digest: str | None = None
    ) -> dict | None:
        """Describe archived bytes and this actor's confirmed stdout coverage."""
        if not self.allow_text:
            return None
        try:
            row, raw = self._raw_ref(observation_id, "stdout")
            if raw.captured_bytes == 0:
                return None
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
        except _ACCESS_ERRORS:
            return None
        if expected_digest is not None and raw.digest != expected_digest:
            return None
        if row.status is not ObservationStatus.SUCCEEDED or self._epoch(row) != "MATCH":
            return None
        return {
            "observation_id": observation_id, "captured_bytes": raw.captured_bytes,
            "capture_complete": raw.capture_complete,
            "unread_ranges": [
                list(gap) for gap in self._receipt_coverage(row, raw, (0, raw.captured_bytes))[1]
            ],
        }

    def permits_topology_window(self, observation_id: str, digest: str) -> bool:
        try:
            _, raw = self._topology_capture(observation_id)
            return raw.digest == digest
        except _ACCESS_ERRORS:
            return False

    def permits_topology_span(self, span_id: str) -> bool:
        span = self.visible_span(span_id)
        return span is not None and span.stream == "stdout" and self.permits_topology_window(
            span.observation_id, span.blob_digest,
        )

    def _topology_capture(self, observation_id: str) -> tuple[ObservationRecord, RawOutputRef]:
        if not self.allow_text:
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        row, raw = self._raw_ref(observation_id, "stdout")
        if row.status is not ObservationStatus.SUCCEEDED or self._epoch(row) == "HISTORICAL":
            raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
        with self.store.transaction(write=False) as tx:
            if tx.invalidations(row.case_id, f"ev:{observation_id}:raw-cli"):
                raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
        self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
        return row, raw

    def topology_raw_observation(self, ref: str) -> str | None:
        return self.topology_sources()(ref)

    def topology_sources(self) -> Callable[[str], str | None]:
        return topology_source_lookup(
            self.store, self.case(), self.trace, self.epochs, allow_text=self.allow_text,
            scan_limit=MAX_CAPTURE_BYTES
            if self.budget.limits.get(BudgetResource.ARCHIVE_SCAN_BYTES) is None
            else self.budget.limits[BudgetResource.ARCHIVE_SCAN_BYTES],
            permits_observation=self.permits_observation, permits_raw=self.permits_raw,
            observation_is_fresh=self.observation_is_fresh,
        )

    def confirmed_topology_fact(self, evidence_id: str, fact: object) -> bool:
        """Check the complete structured fact actually received in this invocation."""
        try:
            row, root, active = self._resolve_pool_evidence(evidence_id)
            return (
                active and row.fact.get("kind") == VRP_TOPOLOGY_FACT and row.fact == fact
                and self._epoch(root) == "MATCH" and self.topology_sources()(evidence_id) == root.observation_id
            )
        except _ACCESS_ERRORS:
            return False

    def quote_span(self, anchor: EvidenceQuote, field: str) -> EvidenceSpan:
        """Locate a unique byte-exact excerpt in this receiver's confirmed intervals."""
        if not self.allow_text or self.seconds() <= 0:
            raise ContractViolation(f"QUOTE_SOURCE_UNAVAILABLE: {field}.source")
        try:
            needle = anchor.quote.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ContractViolation(f"QUOTE_INVALID_UTF8: {field}.quote") from None
        if len(needle) > 2048 or not _substantive_text(anchor.quote):
            raise ContractViolation(f"QUOTE_INVALID_LENGTH_OR_TEXT: {field}.quote")
        source = anchor.source
        try:
            if source.startswith("ev:"):
                record, origin, active = self._resolve_pool_evidence(source)
                if not active or record.fact.get("kind") != "raw_cli":
                    raise ContractViolation("QUOTE_SOURCE_UNAVAILABLE")
                source = origin.observation_id
            row, raw = self._raw_ref(source, anchor.stream)
        except (PermissionDenied, ContractViolation, UnsupportedCapability) as exc:
            raise ContractViolation(f"{_access_code(exc)}: {field}.source") from exc
        if row.status is not ObservationStatus.SUCCEEDED or self._epoch(row) == "HISTORICAL" or any(
            expected is not None and row.payload.get(key) != expected
            for key, expected in self.epochs.model_dump().items()
        ):
            raise ContractViolation(f"QUOTE_SOURCE_UNAVAILABLE: {field}.source")
        coverage, _ = self._receipt_coverage(row, raw, (0, raw.captured_bytes))
        coverage = [item for item in coverage if item[2] in self._substantive_receipts]
        if not coverage:
            raise ContractViolation(f"QUOTE_NOT_DELIVERED: {field}.source")
        resource = BudgetResource.ARCHIVE_SCAN_BYTES
        call = uuid4().hex
        spent = {BudgetResource.EVIDENCE_ACCESS: 1}
        for key, cost in ((resource, raw.captured_bytes), (BudgetResource.EVIDENCE_ACCESS, 1)):
            if (left := self.available(key)) is not None and cost > left:
                raise BudgetExceeded(f"{key.value}_EXHAUSTED")
        self.budget.reserve(call, {**spent, resource: raw.captured_bytes})
        try:
            data = self.store.raw_outputs(row.case_id).read_capture(
                raw.digest,
                raw.captured_bytes,
                account=lambda count: spent.update({resource: count}),
            )
            match = None
            for left, right in self.merge_ranges([(a, b) for a, b, _ in coverage]):
                start = data.find(needle, left, right)
                if start == -1:
                    continue
                if match is not None or data.find(needle, start + 1, right) != -1:
                    raise ContractViolation(f"QUOTE_AMBIGUOUS: {field}.quote")
                match = start
            if match is None:
                raise ContractViolation(f"QUOTE_NOT_FOUND: {field}.quote")
            if self.seconds() <= 0:
                raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
            owner = next(identity for a, b, identity in coverage if a <= match < b)
            position = replace(self.receipts[owner], start=match, end=match + len(needle),
                               slice_digest=sha256(needle).hexdigest())
            span = EvidenceSpan(
                span_id=self._span_identity(position), observation_id=source, stream=raw.stream,
                start_byte=position.start, end_byte=position.end, blob_digest=raw.digest,
                slice_digest=position.slice_digest, retained_by=self.actor, receipt_id=owner,
            )
            self._staged_spans[span.span_id] = span
            return span
        finally:
            self.budget.commit(call, spent)
            self.trace.append("evidence_reference_revalidated", {
                "actor": self.actor, "observation_id": source,
                "archive_scan_bytes": spent.get(resource, 0),
            }, commit=self.persist_budget)


    def stage_receipt_span(self, reference: str) -> str:
        """Prepare a verified, metered window for atomic anchor persistence."""
        base, separator, coordinates = reference.partition("@")
        if not (base.startswith("receipt:") or base in self.receipts):
            base, separator = reference, ""
        receipts = self.delivered_answer_receipts(base)
        if len(receipts) != 1:
            if receipts:
                raise ContractViolation(
                    "AMBIGUOUS_DELIVERED_WINDOW: cite one exact receipt_id from " + ", ".join(receipts)
                )
            raise ContractViolation(
                "EVIDENCE_WINDOW_NOT_DELIVERED: cite a confirmed receipt or delivered Evidence ID."
            )
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        identity = receipts[0].removeprefix("receipt:")
        receipt = self.receipts[identity]
        row, ref = self._current_receipt_source(receipt)
        if any(expected is not None and row.payload.get(key) != expected
               for key, expected in self.epochs.model_dump().items()):
            raise ContractViolation("EVIDENCE_WINDOW_EPOCH_NOT_CURRENT")
        start, end = receipt.start, receipt.end
        if separator:
            if not (match := fullmatch(r"([0-9]{1,12}):([0-9]{1,12})", coordinates)):
                raise ContractViolation("EVIDENCE_WINDOW_INVALID_RANGE: use receipt:<id>@start:end")
            start, end = map(int, match.groups())
            if not (0 <= start < end <= ref.captured_bytes and start < receipt.end and receipt.start < end):
                raise ContractViolation("EVIDENCE_WINDOW_INVALID_RANGE")
            coverage = [(other.start, other.end, ref_id) for ref_id, other in self.receipts.items()
                        if other.source == receipt.source and ref_id in self._substantive_receipts]
            if self._range_gaps((start, end), coverage):
                raise ContractViolation("EVIDENCE_WINDOW_NOT_DELIVERED")
        if end - start > 2048:
            raise ContractViolation(
                "EVIDENCE_WINDOW_TOO_WIDE: cite a confirmed subrange using receipt:<id>@start:end"
            )
        position = replace(receipt, start=start, end=end)
        if separator:
            staged = next((span for span in self._staged_spans.values()
                           if (span.observation_id, span.stream, span.blob_digest, span.start_byte, span.end_byte)
                           == (receipt.observation_id, receipt.stream, receipt.blob_digest, start, end)), None)
            if staged is not None:
                return staged.span_id
        else:
            span_id = self._span_identity(position)
            if (span_id in self._retained_deliveries and self.verified_span_source(span_id)
                    or span_id in self._staged_spans):
                return span_id
        call = uuid4().hex
        spent = {BudgetResource.EVIDENCE_ACCESS: 1}
        if self.available(BudgetResource.EVIDENCE_ACCESS) == 0:
            raise BudgetExceeded("EVIDENCE_ACCESS_EXHAUSTED")
        if ref.captured_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
            raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
        self.budget.reserve(call, {**spent, BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes})
        try:
            window = self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream, byte_range=(start, end),
                account=lambda count: spent.update({BudgetResource.ARCHIVE_SCAN_BYTES: count}),
            )
            try:
                text = window.data.decode()
            except UnicodeDecodeError as exc:
                raise ContractViolation("EVIDENCE_WINDOW_TEXT_BOUNDARY") from exc
            if window.start_byte != start or len(window.data) != end - start or not _substantive_text(text):
                raise ContractViolation("EVIDENCE_WINDOW_INVALID_RANGE")
            digest = sha256(window.data).hexdigest()
            if window.ref != ref or (not separator and digest != receipt.slice_digest):
                raise ContractViolation("EVIDENCE_WINDOW_SOURCE_CHANGED")
            if self.seconds() <= 0:
                raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
            span_id = self._span_identity(replace(position, slice_digest=digest))
            self._staged_spans[span_id] = EvidenceSpan(
                span_id=span_id, observation_id=row.observation_id, stream=ref.stream,
                start_byte=start, end_byte=end, blob_digest=ref.digest, slice_digest=digest,
                retained_by=self.actor, receipt_id=identity,
            )
        finally:
            self.budget.commit(call, spent)
        return span_id

    def resolve_anchor_span(
        self, reference: str | EvidenceQuote, field: str,
    ) -> tuple[EvidenceSpan, ObservationRecord]:
        if isinstance(reference, EvidenceQuote):
            span = self.quote_span(reference, field)
            row, _ = self._raw_ref(span.observation_id, span.stream)
            return span, row
        if reference.startswith("receipt:"):
            span_id = self.stage_receipt_span(reference)
            if span := self._staged_spans.get(span_id):
                row, _ = self._raw_ref(span.observation_id, span.stream)
                return span, row
            reference = span_id
        return self.resolve_span(reference, field, delivered=True)

    def commit_staged_spans(self, tx: DomainTransaction, refs: Collection[str]) -> None:
        for ref in sorted(self._staged_spans.keys() & refs):
            tx.retain_span(self.case().case_id, self._staged_spans[ref])

    def discard_staged_spans(self) -> None:
        self._staged_spans.clear()

    def staged_spans_committed(self, refs: Collection[str]) -> None:
        for ref in self._staged_spans.keys() & refs:
            self._retained_deliveries[ref] = True
            del self._staged_spans[ref]

    @staticmethod
    def raw_bytes(feedback: dict | None) -> int:
        return sum(len(window["text"].encode()) for window in (feedback or {}).get("windows", ())
                   if isinstance(window.get("text"), str))

    @staticmethod
    def projection_bytes(feedback: dict | None) -> int:
        return EvidenceAccess.raw_bytes(feedback) + (
            EvidenceAccess._projection_size(feedback)
            if feedback and EvidenceAccess._projected_feedback(feedback) is not None else 0
        )

    @staticmethod
    def window_key(window: dict) -> tuple:
        return tuple(window.get(field) for field in (
            "observation_id", "stream", "blob_digest", "start_byte", "end_byte",
        ))

    def raw_turn_capacity(self) -> int:
        """Single-turn send cap. First-delivery remaining is a separate ledger debit."""
        return self.raw_turn_bytes

    def _active_window(self, identity: str, receipt: Receipt | None = None) -> dict:
        receipt = receipt or self.receipts[identity]
        spent: dict[BudgetResource, int] = {}
        reason = None
        try:
            row, ref = self._current_receipt_source(receipt)
            data = self._scan_receipt(receipt, spent)
            return {
                **receipt.audit(identity), "text": data.decode(), "device": row.device,
                "operation": row.operation, "captured_bytes": ref.captured_bytes,
                **({"command": row.request.args["command"]}
                   if row.request is not None and "command" in row.request.args else {}),
                "truncated": ref.truncated,
                "capture_complete": ref.capture_complete, "epoch_match": receipt.epoch_match,
                "task_revision": receipt.task_revision, "projection_source": "REPROJECT",
            }
        except _ACCESS_ERRORS as exc:
            reason = _access_code(exc)
            raise
        finally:
            self.trace.append("evidence_carry_revalidated", {
                "actor": self.actor, **receipt.audit(identity), "code": reason,
                "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
            }, commit=self.persist_budget)

    def _window_receipt(self, window: dict) -> Receipt:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        row, ref = self._raw_ref(window["observation_id"], window["stream"])
        start, end = window["start_byte"], window["end_byte"]
        if (
            ref.digest != window["blob_digest"] or not 0 <= start < end <= ref.captured_bytes
            or end - start > MAX_WINDOW_BYTES
            or window.get("epoch_match", self._epoch(row)) != self._epoch(row)
            or window.get("task_revision", self.case().task.revision) != self.case().task.revision
        ):
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        if not window.get("text_lossy") and sha256(window["text"].encode()).hexdigest() != window["slice_digest"]:
            raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
        epoch, epochs = self._epoch_snapshot(row)
        return Receipt(row.case_id, row.observation_id, ref.stream, start, end,
                       ref.digest, window["slice_digest"], ref, epoch, epochs, self.case().task.revision)

    def _working_piece(self, window: dict, start: int, end: int) -> dict | None:
        if (start, end) == (window["start_byte"], window["end_byte"]):
            return window
        if window.get("text_lossy"):
            return None
        offset = window["start_byte"]
        data = window["text"].encode()[start-offset:end-offset]
        try:
            text = data.decode()
        except UnicodeDecodeError:
            return None
        digest = sha256(data).hexdigest()
        identity = sha256(dumps([window["receipt_id"], start, end, digest]).encode()).hexdigest()
        piece = {**window, "start_byte": start, "end_byte": end, "text": text,
                 "slice_digest": digest, "receipt_id": identity}
        piece.pop("evidence_ref", None)
        if isinstance(piece.get("start_line"), int):
            piece["start_line"] += window["text"].encode()[:start-offset].count(b"\n")
        if "next_byte" in piece and end < window["end_byte"]:
            piece["next_byte"] = end
        return piece

    def select_working_set(
        self, feedbacks: Collection[dict], *,
        fits: Callable[[list[dict]], bool] = lambda _: True,
        terminal: bool = False,
        confirmed_only: bool = False,
        current_stdout_only: bool = False,
        retain_unconfirmed: bool = False,
        decision_refs: Collection[str] = (),
        associated_refs: Collection[str] = (),
    ) -> list[dict]:
        """Select one request's locators and remove inline text from tool results."""
        self._working_plan = {}
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        capacity = self.raw_turn_capacity()
        fresh_quota = self.available(BudgetResource.MODEL_RAW_BYTES)
        candidates = []
        requested = []
        active = self._working_set
        ineligible = []
        self._projection_exploration.clear()
        self._projection_touches.clear()
        decision_refs = frozenset(decision_refs)
        associated_refs = frozenset(associated_refs)

        def links(receipt: Receipt, identity: str) -> set[str]:
            # Aliases refer to the exact window or an explicitly selected capture.
            return {receipt.observation_id, identity, f"receipt:{identity}",
                    self._window_evidence_ref(receipt).get("evidence_ref", ""), f"ev:{receipt.observation_id}:raw-cli"}

        def reject_window(receipt, identity, exc):
            code = _access_code(exc)
            kind = (
                "SCOPE_OR_APPLICABILITY_CHANGE" if code == "EVIDENCE_RECEIPT_CONTEXT_CHANGED"
                else "CAPACITY_PRESSURE" if isinstance(exc, BudgetExceeded)
                else "INVALIDATION" if code == "EVIDENCE_ARCHIVE_SOURCE_INVALIDATED"
                else "AUTHORIZATION_REVOKED" if isinstance(exc, PermissionDenied)
                else "INVALIDATION"
            )
            ineligible.append({**receipt.audit(identity), "code": code, "reason": kind})

        def require_current(receipt):
            self._current_receipt_source(receipt)
            with self.store.transaction(write=False) as tx:
                if tx.invalidations(receipt.case_id, f"ev:{receipt.observation_id}:raw-cli"):
                    raise ContractViolation("EVIDENCE_PROJECTION_NOT_CURRENT")

        def tier_for(receipt, identity, *, immediate=False):
            if immediate:
                return 0
            refs = links(receipt, identity) if decision_refs or associated_refs else ()
            if decision_refs.intersection(refs):
                return 1
            q = self._recent_exploration.get(receipt.locator)
            if q is not None and 1 <= self._access_sequence + 1 - q <= RECENT_EXPLORATION_DECISIONS:
                return 2
            return 3 if associated_refs.intersection(refs) else 4
        materialized: dict[str, dict] = {}

        def active_window(identity: str) -> dict:
            if identity not in materialized:
                materialized[identity] = self._active_window(identity)
            return materialized[identity]

        original_windows = [(feedback, feedback.pop("windows", [])) for feedback in feedbacks]
        for feedback, original in original_windows:
            demand = list(original)
            source = feedback.pop("_projection_source", "ACCESS")
            if confirmed_only:
                feedback.pop("normalized_evidence", None)
            if feedback.get("requested_range"):
                bounds = tuple(feedback["requested_range"])
                for identity in self._visible_receipts:
                    prior = self.receipts[identity]
                    if (prior.observation_id, prior.stream) != (
                        feedback.get("observation_id"), feedback.get("stream"),
                    ) or not prior.start < bounds[1] or not bounds[0] < prior.end:
                        continue
                    try:
                        piece = active_window(identity)
                    except _ACCESS_ERRORS:
                        continue
                    demand.append(piece)
            projection = self.projection_bytes(feedback)
            if projection:
                fact = self._projected_feedback(feedback)
                novel = (
                    fact is not None
                    and ("route_projection", self.case().task.revision, fact["evidence_id"])
                    not in self._presented
                    and ("route_projection", self.case().task.revision, fact["evidence_id"])
                    not in self._principal_coverage["projections"]
                )
                if (
                    projection <= capacity and (not novel or projection <= fresh_quota)
                    and fits([])
                ):
                    capacity -= projection
                    if novel:
                        fresh_quota -= projection
                else:
                    operation = feedback.get("operation")
                    exhausted = projection > capacity or novel and projection > fresh_quota
                    feedback.clear()
                    feedback.update(
                        operation=operation, status="REJECTED",
                        code=("MODEL_RAW_BYTES_EXHAUSTED" if exhausted and novel
                              else "WORKING_SET_CAPACITY" if exhausted else "MODEL_INPUT_CAPACITY"),
                    )
            requests = []
            for window in demand:
                try:
                    receipt = self._window_receipt(window)
                except _ACCESS_ERRORS as exc:
                    feedback.update(status="REJECTED", code=_access_code(exc))
                    continue
                if confirmed_only:
                    try:
                        self.require_confirmed_restore(ReadEvidenceAction(
                            observation_ids=(receipt.observation_id,), stream=receipt.stream,
                            byte_range=(receipt.start, receipt.end),
                        ))
                    except _ACCESS_ERRORS as exc:
                        feedback.update(status="REJECTED", code=_access_code(exc))
                        continue
                kind = window.get("projection_source", source)
                identity = window.get("receipt_id", "")
                explicit = feedback.get("operation") in {"restore", "search"} and kind != "HANDOFF"
                gaps = self._range_gaps((receipt.start, receipt.end), self._charge_ranges(receipt))
                immediate = bool(gaps) or (explicit and feedback.get("operation") == "restore")
                tier = tier_for(receipt, identity, immediate=immediate)
                if immediate and identity and not window.get("text_lossy") and receipt.epoch_match != "HISTORICAL":
                    self._pending_projection.setdefault(
                        receipt.locator, (receipt, identity, kind, [(receipt.start, receipt.end)]),
                    )
                if explicit and feedback.get("status") in {"OK", "ALREADY_IN_CONTEXT", "REUSED_QUERY"}:
                    self._projection_touches.add(receipt.locator)
                if kind == "TOOL_RESULT" or (
                    explicit and feedback.get("operation") == "restore"
                    and feedback.get("status") != "ALREADY_IN_CONTEXT"
                ):
                    self._projection_exploration.add(receipt.locator)
                candidates.append((tier, len(candidates), receipt,
                                   {**window, "projection_source": kind}))
                requests.append(receipt)
            requested.append((feedback, requests, feedback.copy()))

        queued = {item[2].locator for item in candidates}
        for locator, (receipt, identity, kind, ranges_left) in list(self._pending_projection.items()):
            if locator in queued:
                continue
            try:
                if confirmed_only:
                    self.require_confirmed_restore(ReadEvidenceAction(
                        observation_ids=(receipt.observation_id,), stream=receipt.stream,
                        byte_range=(receipt.start, receipt.end),
                    ))
                require_current(receipt)
                if identity not in materialized:
                    materialized[identity] = self._active_window(identity, receipt)
                window = materialized[identity]
            except _ACCESS_ERRORS as exc:
                reject_window(receipt, identity, exc)
                if not confirmed_only and not isinstance(exc, BudgetExceeded):
                    del self._pending_projection[locator]
                continue
            if kind == "TOOL_RESULT":
                self._projection_exploration.add(locator)
            for left, right in ranges_left:
                if (piece := self._working_piece(window, left, right)) is not None:
                    candidates.append((0, len(candidates), receipt,
                                       {**piece, "projection_source": kind}))

        for identity, (_, order) in active.items():
            receipt = self.receipts[identity]
            try:
                # Eligibility is evaluated before priority, even when the window cannot fit.
                if (confirmed_only or current_stdout_only) and receipt.stream == "stdout":
                    self._require_current_stdout(receipt.observation_id)
                require_current(receipt)
            except _ACCESS_ERRORS as exc:
                reject_window(receipt, identity, exc)
                continue
            candidates.append((tier_for(receipt, identity), order, receipt, identity))

        supplemental = []
        if terminal:
            for identity, receipt in self.receipts.items():
                if identity in active or not links(receipt, identity) & (decision_refs | associated_refs):
                    continue
                try:
                    require_current(receipt)
                except _ACCESS_ERRORS:
                    continue
                supplemental.append((tier_for(receipt, identity), len(active), receipt, identity))

        def rank(item):
            tier, _, receipt, candidate = item
            size = (receipt.end - receipt.start if isinstance(candidate, str)
                    else len(candidate["text"].encode()))
            active_at = self._access_recency.get(receipt.locator, -1)
            return tier, -active_at, size, (
                receipt.observation_id, str(receipt.stream),
                receipt.start if isinstance(candidate, str) else candidate["start_byte"],
                receipt.end if isinstance(candidate, str) else candidate["end_byte"],
                receipt.blob_digest, receipt.slice_digest,
            )

        confirmed_locators = {receipt.locator: (identity, receipt.slice_digest)
                              for identity, receipt in self.receipts.items()}
        initial_capacity, initial_quota = capacity, fresh_quota

        def choose(*, pressure, closing=False):
            self._working_plan.clear()
            capacity, fresh_quota = initial_capacity, initial_quota
            selected: list[tuple[int, int, dict]] = []
            coverage: dict[tuple, list[tuple[int, int, str]]] = {}
            source_order: dict[tuple, int] = {}
            selection_order = []
            omitted = list(ineligible)
            pending = self.unconfirmed_dispatch_windows() if retain_unconfirmed else {}
            ordered = (sorted(candidates, key=rank) if pressure else [
                *(item for item in candidates if isinstance(item[3], str)),
                *(item for item in candidates if not isinstance(item[3], str)),
            ])
            if closing:
                ordered = [*ordered, *sorted(supplemental, key=rank)]
            for selection_index, (priority, index, receipt, candidate) in enumerate(ordered):
                ranges = coverage.setdefault(receipt.source, [])
                bounds = ((receipt.start, receipt.end) if isinstance(candidate, str)
                          else (candidate["start_byte"], candidate["end_byte"]))
                blocked = [
                    (max(left, bounds[0]), min(right, bounds[1]), "")
                    for left, right in pending.get((receipt.observation_id, receipt.stream, receipt.blob_digest), ())
                    if left < bounds[1] and bounds[0] < right
                ]
                for left, right, _ in blocked:
                    omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                    "code": "PREVIOUS_DELIVERY_UNCONFIRMED"})
                for left, right in [
                    gap for permitted in self._range_gaps(bounds, blocked)
                    for gap in self._range_gaps(permitted, ranges)
                ]:
                    selected_end = right
                    # First-delivery previews are bounded when staged. Confirmed,
                    # resident slices compete only for the actual turn capacities.
                    if right - left > capacity:
                        prefix = left + capacity if pressure and priority == 0 else left
                        if prefix > left and isinstance(candidate, dict) and not candidate.get("text_lossy"):
                            data = candidate["text"].encode()
                            offset = candidate["start_byte"]
                            while prefix > left and data[prefix - offset] & 0xC0 == 0x80:
                                prefix -= 1
                        else:
                            prefix = left
                        selected_end = prefix
                        omitted.append({**receipt.audit(""), "start_byte": selected_end, "end_byte": right,
                                        "code": "WORKING_SET_CAPACITY"})
                        if selected_end == left:
                            continue
                    right = selected_end
                    try:
                        window = active_window(candidate) if isinstance(candidate, str) else candidate
                        piece = self._working_piece(window, left, right)
                    except _ACCESS_ERRORS as exc:
                        omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                        "code": _access_code(exc)})
                        continue
                    if piece is None:
                        omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                        "code": "WORKING_SET_CAPACITY",
                                        "detail": "WINDOW_CANNOT_BE_SAFELY_SPLIT"})
                        continue
                    size = len(piece["text"].encode())
                    if size > capacity:
                        omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                        "code": "WORKING_SET_CAPACITY"})
                        continue
                    fresh = 0
                    if not piece.get("text_lossy"):
                        fresh = sum(
                            gap_right - gap_left
                            for gap_left, gap_right in self._range_gaps(
                                (left, right), self._charge_ranges(receipt),
                            )
                        )
                    if fresh > fresh_quota:
                        prefix = left
                        if (
                            pressure and priority == 0 and fresh_quota > 0
                            and isinstance(candidate, dict) and not candidate.get("text_lossy")
                        ):
                            data = candidate["text"].encode()
                            offset = candidate["start_byte"]
                            prefix = min(right, left + fresh_quota)
                            while prefix > left and data[prefix - offset] & 0xC0 == 0x80:
                                prefix -= 1
                        omitted.append({**receipt.audit(""), "start_byte": prefix, "end_byte": right,
                                        "code": "MODEL_RAW_BYTES_EXHAUSTED"})
                        if prefix <= left:
                            continue
                        right = prefix
                        piece = self._working_piece(window if isinstance(candidate, str) else candidate, left, right)
                        if piece is None:
                            continue
                        size = len(piece["text"].encode())
                        fresh = 0 if piece.get("text_lossy") else sum(
                            gap_right - gap_left
                            for gap_left, gap_right in self._range_gaps(
                                (left, right), self._charge_ranges(receipt),
                            )
                        )
                    # Selection priority is per range; display is grouped by
                    # immutable source and ordered by offset within that source.
                    display = source_order.setdefault(
                        receipt.source,
                        min((order for identity, (_, order) in active.items()
                             if self.receipts[identity].source == receipt.source),
                            default=len(active) + (selection_index if pressure else index)),
                    )
                    touched = self._access_recency.get(receipt.locator, -1)
                    def presentation(piece, end):
                        # Material and references used by fits are the ones actually sent.
                        identity = piece.get("receipt_id")
                        prior = confirmed_locators.get((*receipt.source, left, end))
                        if identity and prior is not None and prior[1] == piece["slice_digest"]:
                            identity = prior[0]
                        if identity and receipt.stream == "stdout" and _substantive_text(piece["text"]):
                            position = replace(receipt, start=left, end=end, slice_digest=piece["slice_digest"])
                            piece = {**piece, "capture_ref": receipt.observation_id,
                                     **self._window_evidence_ref(position), "source_ref": f"receipt:{identity}"}
                        piece = {**piece, "receipt_id": identity}
                        trial = sorted([*selected, (display, left, piece)], key=lambda item: (
                            *item[:2], str(item[2]["observation_id"]), str(item[2]["stream"])
                        ))
                        return piece, trial

                    piece, trial = presentation(piece, right)
                    if not fits([item[2] for item in trial]):
                        # Find a safe prefix only for a true, legally pending range.
                        failed_end = right
                        best = None
                        if pressure and priority == 0 and not window.get("text_lossy"):
                            boundaries = [
                                left + n for n, byte in enumerate(
                                    window["text"].encode()[left-window["start_byte"]:right-window["start_byte"]],
                                ) if n and byte & 0xC0 != 0x80
                            ]
                            lo, hi = 0, len(boundaries) - 1
                            while lo <= hi:
                                midpoint = (lo + hi) // 2
                                end = boundaries[midpoint]
                                prefix = self._working_piece(window, left, end)
                                assert prefix is not None
                                proposed, partial = presentation(prefix, end)
                                if fits([item[2] for item in partial]):
                                    best = end, proposed, partial
                                    lo = midpoint + 1
                                else:
                                    hi = midpoint - 1
                        omitted.append({**receipt.audit(""), "start_byte": best[0] if best else left,
                                        "end_byte": failed_end, "code": "MODEL_INPUT_CAPACITY"})
                        if best is None:
                            continue
                        right, piece, trial = best
                        size = len(piece["text"].encode())
                        fresh = sum(b - a for a, b in self._range_gaps(
                            (left, right), self._charge_ranges(receipt),
                        ))
                    if identity := piece["receipt_id"]:
                        self._working_plan[identity] = (
                            replace(receipt, start=left, end=right, slice_digest=piece["slice_digest"]),
                            touched, display,
                        )
                    selected = trial
                    selection_order.append((receipt.source, piece))
                    ranges.append((left, right, piece.get("receipt_id") or ""))
                    capacity -= size
                    fresh_quota -= fresh

            self._annotate_window_delivery(requested, coverage, omitted)
            while selected and not fits([entry[2] for entry in selected]):
                source, removed = selection_order.pop()
                selected = [entry for entry in selected if entry[2] is not removed]
                coverage[source].remove((removed["start_byte"], removed["end_byte"], removed["receipt_id"] or ""))
                self._working_plan.pop(removed["receipt_id"], None)
                omitted.append({**{key: removed[key] for key in (
                    "observation_id", "stream", "blob_digest", "start_byte", "end_byte",
                )}, "code": "MODEL_INPUT_CAPACITY"})
                self._annotate_window_delivery(requested, coverage, omitted)

            return selected, omitted

        selected, omitted = choose(pressure=False)
        capacity_codes = {"WORKING_SET_CAPACITY", "MODEL_INPUT_CAPACITY", "MODEL_RAW_BYTES_EXHAUSTED"}
        pressure = any(row["code"] in capacity_codes for row in omitted)
        if pressure:
            selected, omitted = choose(pressure=True)
        if supplemental:
            # Re-use the exact same selector; supplemental candidates follow all ordinary ones.
            chosen, gaps = choose(pressure=pressure, closing=True)
            ordinary = {self.window_key(row[2]) for row in selected}
            if ordinary <= {self.window_key(row[2]) for row in chosen}:
                selected, omitted = chosen, gaps
            else:
                selected, omitted = choose(pressure=pressure)
        for row in omitted:
            affected = [
                candidate for candidate in candidates + supplemental
                if self.window_key(row)[:3] == (
                    candidate[2].observation_id, candidate[2].stream, candidate[2].blob_digest,
                )
                and candidate[2].start < row["end_byte"] and row["start_byte"] < candidate[2].end
            ]
            row["was_active"] = any(
                self.window_key(row)[:3] == (r.observation_id, r.stream, r.blob_digest)
                and r.start < row["end_byte"] and row["start_byte"] < r.end
                for identity in active if (r := self.receipts.get(identity)) is not None
            )
            if row["code"] in capacity_codes:
                row["reason"] = "CAPACITY_PRESSURE"
                keys = sorted({rank(candidate) for candidate in affected})
                row["priority_keys"] = [[tier, recent, size, list(stable)]
                                        for tier, recent, size, stable in keys]
                if any(key[0] == 0 for key in keys):
                    row["pending"] = "PENDING_NOT_FIT"
        self._working_set_omissions = omitted
        return [entry[2] for entry in selected]

    def _annotate_window_delivery(
        self, requested: list[tuple[dict, list[Receipt], dict]],
        coverage: dict[tuple, list[tuple[int, int, str]]],
        omissions: list[dict],
    ) -> None:
        for feedback, receipts, original_feedback in requested:
            feedback.clear()
            feedback.update(original_feedback)
            if not receipts:
                query = self._query_results.get(feedback.get("query_ref"))
                if (feedback.get("status") == "REUSED_QUERY" and query
                        and not self._query_ranges_visible(query[1], coverage)):
                    feedback.update(status="OMITTED", code="QUERY_RESULT_FOLDED",
                                    meaning="Use look to recover the folded archive material as needed.")
                if feedback.get("status") == "ALREADY_IN_CONTEXT":
                    feedback.update(status="OMITTED", code="EVIDENCE_WORKING_SET_UNAVAILABLE",
                                    ranges_in_this_request=[], undelivered_ranges=[feedback["requested_range"]])
                continue
            visible = []
            missing = []
            refs = []
            for receipt in receipts:
                ranges = coverage.get(receipt.source, [])
                visible.extend((max(left, receipt.start), min(right, receipt.end))
                               for left, right, _ in ranges
                               if left < receipt.end and receipt.start < right)
                refs.extend("receipt:" + ref for left, right, ref in ranges
                            if ref and left < receipt.end and receipt.start < right)
                missing.extend(self._range_gaps((receipt.start, receipt.end), ranges))
            if (bounds := feedback.get("requested_range")) and len({r.source for r in receipts}) == 1:
                start, end = bounds
                ranges = coverage[receipts[0].source]
                missing = self._range_gaps((start, end), ranges)
                visible = [(max(left, start), min(right, end))
                           for left, right, _ in ranges if left < end and start < right]
                refs = ["receipt:" + ref for left, right, ref in ranges
                        if ref and left < end and start < right]
            if len({r.source for r in receipts}) == 1:
                receipt = receipts[0]
                archive = (0, receipt.raw_ref.captured_bytes)
                actual = coverage[receipt.source]
                historical = self._historical_ranges(receipt)
                feedback["archive_visibility"] = {
                    "captured_bytes": archive[1], "max_window_bytes": MAX_WINDOW_BYTES,
                    "in_context": self.merge_ranges([(left, right) for left, right, _ in actual]),
                    "evicted": self.merge_ranges([
                        gap for left, right, _ in historical
                        for gap in self._range_gaps((left, right), actual)
                    ]),
                    "not_present_or_confirmed": [
                        list(gap) for gap in self._range_gaps(archive, historical + actual)
                    ],
                }
            feedback["ranges_in_this_request"] = self.merge_ranges(visible)
            feedback["projected_receipt_refs"] = list(dict.fromkeys(refs))
            feedback["next_delivery"] = (
                "PENDING_REQUEST_CONFIRMATION" if visible else "NO_NEW_WINDOW_SCHEDULED"
            )
            if missing:
                reason = next((
                    row["code"] for row in omissions
                    for receipt in receipts
                    if self.window_key(row)[:3] == (receipt.observation_id, receipt.stream, receipt.blob_digest)
                    and any(row["start_byte"] < end and start < row["end_byte"] for start, end in missing)
                ), "RAW_RANGE_INCOMPLETE")
                feedback["undelivered_ranges"] = self.merge_ranges(missing)
                feedback.update(status="PARTIAL" if visible else "OMITTED", code=reason)
            else:
                feedback.pop("undelivered_ranges", None)
                if feedback.get("code") == "RAW_RANGE_INCOMPLETE":
                    feedback.update(status="OK")
                    feedback.pop("code")
                if feedback.get("status") == "ALREADY_IN_CONTEXT":
                    feedback["meaning"] = (
                        "The requested text is already visible in evidence_working_set at these references. "
                        "Use the displayed text and its evidence_ref. This range needs no further restore."
                    )

    def _historical_ranges(self, receipt: Receipt) -> list[tuple[int, int, str]]:
        ranges = [(other.start, other.end, identity) for identity, other in self.receipts.items()
                  if other.source == receipt.source]
        ranges.extend(self._principal_coverage["ranges"].get(receipt.source, ()))
        return ranges

    def _charge_ranges(self, receipt: Receipt) -> list[tuple[int, int, str]]:
        """Confirmed first-delivery coverage for this principal, including durable store."""
        return self._historical_ranges(receipt)

    def _record_principal_coverage(self, receipt: Receipt) -> None:
        bucket = self._principal_coverage["ranges"].setdefault(receipt.source, [])
        if any(left <= receipt.start and receipt.end <= right for left, right, _ in bucket):
            return
        bucket.append((receipt.start, receipt.end, receipt.slice_digest))

    def note_committed_references(self, refs: Collection[str]) -> None:
        """Stamp admitted, persisted citations without changing residency."""
        references = frozenset(refs)
        for identity, receipt in self.receipts.items():
            if (f"receipt:{identity}" in references
                    or self._window_evidence_ref(receipt).get("evidence_ref") in references):
                self._access_recency[receipt.locator] = self._access_sequence

    def release_projection(self, *, retain_unconfirmed: bool = False) -> None:
        if not retain_unconfirmed:
            for invocation in tuple(self._pending_raw):
                self.release_raw_dispatch(invocation)
        self._working_plan.clear()
        self._projection_exploration.clear()
        self._projection_touches.clear()

    def release_working_set(self, *, retain_unconfirmed: bool = False) -> None:
        self.release_projection(retain_unconfirmed=retain_unconfirmed)
        self._working_set.clear()
        self._visible_receipts = ()
        self._pending_projection.clear()
        self._access_recency.clear()
        self._recent_exploration.clear()

    def _raw_reservation_key(self, invocation: str) -> str:
        return f"{self.actor}:{invocation}:raw"

    def unconfirmed_dispatch_windows(self) -> dict[tuple, list[tuple[int, int]]]:
        """Locators already sent with an unresolved first-delivery reservation."""
        pending = set(self._pending_raw)
        windows: dict[tuple, list[tuple[int, int]]] = {}
        for event in reversed(self.trace.events):
            if not pending:
                break
            if event["kind"] != "evidence_working_set_dispatched":
                continue
            row = event["payload"]
            invocation = row["invocation"]
            if row["actor"] != self.actor or invocation not in pending:
                continue
            pending.remove(invocation)
            for window in row.get("unconfirmed_ranges", ()):
                source = self.window_key(window)[:3]
                windows.setdefault(source, []).append((window["start_byte"], window["end_byte"]))
        return windows

    def first_delivery_charge(
        self, windows: list[dict], *, feedbacks: Collection[dict] = (),
    ) -> tuple[int, int, int, int]:
        """Split send bytes, already-confirmed overlap, and first-delivery debit."""
        raw_bytes = self.raw_bytes({"windows": windows})
        reprojected = 0
        unconfirmed = 0
        coverage: dict[tuple, list[tuple[int, int, str]]] = {}
        for window in windows:
            receipt = self._window_receipt(window)
            identity = window.get("receipt_id")
            if identity:
                planned = self._working_plan.get(identity)
                if planned is not None:
                    if planned[0] != receipt:
                        raise ContractViolation("EVIDENCE_WORKING_SET_CHANGED")
                elif identity not in self.receipts:
                    raise ContractViolation("EVIDENCE_WORKING_SET_CHANGED")
            ranges = coverage.setdefault(receipt.source, [])
            if any(left < receipt.end and receipt.start < right for left, right, _ in ranges):
                raise ContractViolation("DUPLICATE_MODEL_WINDOW")
            ranges.append((receipt.start, receipt.end, ""))
            if window.get("text_lossy"):
                continue
            historical = self._charge_ranges(receipt)
            width = receipt.end - receipt.start
            fresh = sum(
                right - left for left, right in self._range_gaps((receipt.start, receipt.end), historical)
            )
            unconfirmed += fresh
            reprojected += width - fresh
        projection_extra = 0
        for row in feedbacks:
            fact = self._projected_feedback(row)
            if fact is None:
                continue
            marker = ("route_projection", self.case().task.revision, fact["evidence_id"])
            if marker in self._presented or marker in self._principal_coverage["projections"]:
                continue
            projection_extra += self._projection_size(row)
        return raw_bytes, reprojected, unconfirmed, unconfirmed + projection_extra

    def preview_first_delivery_remaining(
        self, windows: list[dict], *, feedbacks: Collection[dict] = (),
    ) -> int:
        """MODEL_RAW_BYTES remaining after the planned first-delivery debit."""
        _, _, _, charged = self.first_delivery_charge(windows, feedbacks=feedbacks)
        return max(0, self.available(BudgetResource.MODEL_RAW_BYTES) - charged)

    def release_raw_dispatch(self, invocation: str) -> None:
        charged = self._pending_raw.pop(invocation, None)
        if not charged:
            return
        self.budget.release(self._raw_reservation_key(invocation))
        self.trace.append("evidence_working_set_released", {
            "actor": self.actor, "invocation": invocation, "released_bytes": charged,
            "remaining": self.remaining(),
        }, commit=self.persist_budget)

    def dispatch_working_set(
        self, invocation: str, windows: list[dict], *, feedbacks: Collection[dict] = (),
        retain_unconfirmed: bool = False,
    ) -> None:
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        if not retain_unconfirmed:
            for other in tuple(self._pending_raw):
                if other != invocation:
                    self.release_raw_dispatch(other)
        raw_bytes, reprojected, unconfirmed, charged = self.first_delivery_charge(
            windows, feedbacks=feedbacks,
        )
        outstanding = []
        if retain_unconfirmed and unconfirmed:
            for window in windows:
                if window.get("text_lossy"):
                    continue
                receipt = self._window_receipt(window)
                for left, right in self._range_gaps(
                    (receipt.start, receipt.end), self._charge_ranges(receipt),
                ):
                    outstanding.append({**receipt.audit(""), "start_byte": left, "end_byte": right})
        if raw_bytes > self.raw_turn_bytes or charged > self.available(BudgetResource.MODEL_RAW_BYTES):
            raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
        if charged:
            quota = {BudgetResource.MODEL_RAW_BYTES: charged}
            self.budget.reserve(self._raw_reservation_key(invocation), quota)
            self._pending_raw[invocation] = charged
        else:
            self.release_raw_dispatch(invocation)
        self.trace.append("evidence_working_set_dispatched", {
            "actor": self.actor, "invocation": invocation, "raw_bytes": raw_bytes,
            "charged_bytes": charged, "reprojected_bytes": reprojected,
            "unconfirmed_at_dispatch_bytes": unconfirmed,
            "windows": [
                {**{key: window.get(key) for key in (
                    "receipt_id", "observation_id", "stream", "start_byte", "end_byte",
                    "blob_digest", "slice_digest",
                )}, **{key: window[key] for key in ("tool_call_id", "query_invocation") if key in window},
                 "source": window.get("projection_source", "ACCESS")}
                for window in windows
            ],
            "omitted_windows": self._working_set_omissions,
            **({"unconfirmed_ranges": outstanding} if outstanding else {}),
            "remaining": self.remaining(),
        }, commit=self.persist_budget if charged else None)

    def planned_new_handoff(self, windows: list[dict]) -> bool:
        """Check the receiver's selected, unconfirmed portion of the final request."""
        return any(
            window.get("projection_source") == "HANDOFF"
            and (plan := self._working_plan.get(window.get("receipt_id"))) is not None
            and plan[0].epoch_match == "MATCH" and _substantive_text(window["text"])
            and self._new_coverage_bytes(plan[0]) > 0
            for window in windows
        )

    def confirm_working_set(self, invocation: str, windows: list[dict]) -> tuple[str, ...]:
        """Commit exactly the authorized locators in the trusted request."""
        old_pending = self._pending
        before = self.receipts.copy()
        self._pending = {identity: row[0] for identity, row in self._working_plan.items()}
        try:
            new_refs = self.delivered({"windows": windows}, invocation)
        finally:
            self._pending = old_pending
        visible = {}
        for index, window in enumerate(windows):
            identity = window.get("receipt_id")
            if identity in self._working_plan and identity in self.receipts:
                _, access, _ = self._working_plan[identity]
                if self.receipts[identity].epoch_match != "HISTORICAL":
                    visible[identity] = (access, index)
        newly_confirmed = sum(
            right - left for identity, receipt in self.receipts.items()
            if identity not in before and identity in self._working_plan
            for left, right in self._range_gaps((receipt.start, receipt.end), [
                (row.start, row.end, old_id) for old_id, row in before.items()
                if row.source == receipt.source
            ])
        )
        charged = self._pending_raw.pop(invocation, None)
        if charged:
            self.budget.commit(
                self._raw_reservation_key(invocation),
                {BudgetResource.MODEL_RAW_BYTES: charged},
            )
        for identity, receipt in self.receipts.items():
            if identity in before:
                continue
            self._record_principal_coverage(receipt)
        if windows:
            self.trace.append("evidence_working_set_confirmed", {
                "actor": self.actor, "invocation": invocation,
                "receipt_ids": list(visible), "new_confirmed_bytes": newly_confirmed,
                "committed_first_delivery_bytes": charged or 0,
            }, commit=self.persist_budget)
        elif self._working_set_omissions:
            self.trace.append("evidence_working_set_omitted", {
                "actor": self.actor, "invocation": invocation, "windows": self._working_set_omissions,
            })
        confirmed_turn = self._access_sequence + 1
        for identity in visible:
            row = self.receipts[identity]
            if identity not in before:
                self._access_recency[row.locator] = confirmed_turn
                self._recent_exploration[row.locator] = confirmed_turn
            def overlaps_range(source_key):
                return (source_key[:-2] == row.locator[:-2] and
                        source_key[-2] < row.end and row.start < source_key[-1])
            if any(map(overlaps_range, self._projection_exploration)):
                self._recent_exploration[row.locator] = confirmed_turn
                self._access_recency[row.locator] = confirmed_turn
            elif any(map(overlaps_range, self._projection_touches)):
                self._access_recency[row.locator] = confirmed_turn
        confirmed_ranges = {}
        for identity in visible:
            row = self.receipts[identity]
            confirmed_ranges.setdefault(row.source, []).append((row.start, row.end, identity))
        for locator, (receipt, identity, kind, remaining) in list(self._pending_projection.items()):
            outstanding = [
                gap for interval in remaining for gap in self._range_gaps(
                    interval, confirmed_ranges.get(receipt.source, []),
                )
            ]
            if outstanding:
                self._pending_projection[locator] = (receipt, identity, kind, outstanding)
            else:
                del self._pending_projection[locator]
        self._visible_receipts = tuple(visible)
        self._working_set = visible
        self._working_plan.clear()
        self._projection_exploration.clear()
        self._projection_touches.clear()
        self._access_sequence = confirmed_turn
        return new_refs

    def current_range(self, row: ObservationRecord, ref: RawOutputRef, bounds: tuple[int, int]) -> dict:
        return self._range_feedback(row, ref, bounds, current=True, verify_archive=True)

    def _require_current_stdout(self, observation_id: str) -> tuple[ObservationRecord, RawOutputRef]:
        row, raw = self._raw_ref(observation_id, "stdout")
        with self.store.transaction(write=False) as tx:
            active = not tx.invalidations(row.case_id, f"ev:{observation_id}:raw-cli")
        if not self.allow_text or not active or self._epoch(row) == "HISTORICAL":
            raise ContractViolation("SETTLEMENT_CAPTURE_UNAVAILABLE")
        return row, raw

    def require_confirmed_restore(self, request: object) -> None:
        """Permit only a bounded range of currently usable stdout already delivered to this actor."""
        if (
            not isinstance(request, ReadEvidenceAction) or request.stream != "stdout"
            or request.byte_range is None or request.byte_range[1] - request.byte_range[0] > MAX_WINDOW_BYTES
        ):
            raise ContractViolation("SETTLEMENT_RESTORE_REQUIRES_EXACT_RANGE")
        row, raw = self._require_current_stdout(request.observation_ids[0])
        if self._receipt_coverage(row, raw, request.byte_range)[1]:
            raise ContractViolation("SETTLEMENT_RANGE_NOT_DELIVERED")

    def settlement_restore_options(self, windows: list[dict]) -> list[dict]:
        """Only show actually missing, currently lawful ranges in the selected Workbench."""
        capacity = self.raw_turn_capacity()
        if self.available(BudgetResource.EVIDENCE_ACCESS) == 0 or not capacity:
            return []
        archive_bytes = self.available(BudgetResource.ARCHIVE_SCAN_BYTES)
        options = []
        for prior in self.delivered_windows():
            if 2 * prior["captured_bytes"] > archive_bytes:
                continue
            observation = prior["observation_id"]
            try:
                row, raw = self._require_current_stdout(observation)
                self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
            except _ACCESS_ERRORS:
                continue
            covered = [
                (shown["start_byte"], shown["end_byte"], "")
                for shown in windows if self.window_key(shown)[:3] == (observation, "stdout", raw.digest)
                and shown.get("receipt_id") and not shown.get("text_lossy")
            ]
            bounds = prior["start_byte"], prior["end_byte"]
            for start, end in self._range_gaps(bounds, covered):
                option = {"observation_id": observation, "byte_range": [start, min(end, start + capacity)]}
                if option not in options:
                    options.append(option)
                if len(options) == 8:
                    return options
        return options

    def _receipt_coverage(
        self, row: ObservationRecord, ref: RawOutputRef, bounds: tuple[int, int],
        *, current: bool = False,
    ) -> tuple[list[tuple[int, int, str]], list[tuple[int, int]]]:
        start, end = bounds
        spans = []
        identities = self._visible_receipts if current else self.receipts
        for identity in identities:
            receipt = self.receipts[identity]
            if (receipt.observation_id, receipt.stream, receipt.blob_digest) != (
                row.observation_id, ref.stream, ref.digest,
            ) or receipt.end <= start or receipt.start >= end:
                continue
            if not current and receipt.locator in self._unavailable_windows:
                continue
            try:
                self._current_receipt_source(receipt)
            except _ACCESS_ERRORS:
                continue
            spans.append((max(start, receipt.start), min(end, receipt.end), identity))
        return spans, self._range_gaps(bounds, spans)

    @staticmethod
    def merge_ranges(ranges: Collection[tuple[int, int]]) -> list[list[int]]:
        merged: list[list[int]] = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])
        return merged

    @staticmethod
    def _range_gaps(
        bounds: tuple[int, int], spans: list[tuple[int, int, str]],
    ) -> list[tuple[int, int]]:
        cursor, end = bounds
        missing = []
        for left, right, _ in sorted(spans):
            if right <= cursor or left >= end:
                continue
            right = min(right, end)
            if left > cursor:
                missing.append((cursor, left))
            cursor = max(cursor, right)
        if cursor < end:
            missing.append((cursor, end))
        return missing

    def _range_feedback(
        self, row: ObservationRecord, ref: RawOutputRef, bounds: tuple[int, int],
        *, current: bool, verify_archive: bool = False,
    ) -> dict:
        spans, missing = self._receipt_coverage(row, ref, bounds, current=current)
        if not missing and spans and verify_archive:
            # Same bytes under the same actor's still-authorized source need no second scan.
            archive = self.store.raw_outputs(row.case_id)
            before = (archive.archive_stamp(ref.digest, ref.captured_bytes)
                      if self.recall_rows is not None else None)
            key = row.observation_id, ref.stream, ref.digest
            if before is None or self._verified_archive_stamps.get(key) != before:
                identity = spans[0][2]
                spent: dict[BudgetResource, int] = {}
                try:
                    self._scan_receipt(self.receipts[identity], spent)
                    if before is not None:
                        if archive.archive_stamp(ref.digest, ref.captured_bytes) != before:
                            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
                        self._verified_archive_stamps[key] = before
                finally:
                    if spent:
                        self.trace.append("evidence_visible_range_revalidated", {
                            "actor": self.actor, "receipt_id": identity,
                            "archive_scan_bytes": spent[BudgetResource.ARCHIVE_SCAN_BYTES],
                        }, commit=self.persist_budget)
        return {
            "observation_id": row.observation_id, "stream": ref.stream,
            "visible_ranges": self.merge_ranges([(left, right) for left, right, _ in spans]),
            "missing_ranges": [list(gap) for gap in missing],
            "receipt_refs": ["receipt:" + identity for _, _, identity in spans],
        }

    @staticmethod
    def _wire_archives(payload: dict, results: tuple[dict, ...]) -> tuple[dict, list[dict], list[dict]]:
        workbench = payload.get("context_pack", payload.get("context", {}))
        windows = list(payload.get("evidence_working_set", ()))
        observations = list(workbench.get("observation_summary", ()))
        for item in (payload, workbench, *results):
            feedback = item.get("evidence_access_feedback") or {}
            observations.extend(feedback.get("observations", ()))
            windows.extend(feedback.get("windows", ()))
        return workbench, observations, windows

    def observe_stdout_delivery(
        self, observation_id: str, windows: list[dict], *,
        terminal: bool, preparation_code: str | None,
    ) -> dict:
        """Describe the checked capture and exact ranges in this request, not an acknowledgement."""
        empty = {"stream": "stdout", "status": "OMITTED", "ranges_in_this_request": [],
                 "undelivered_ranges": [], "restore_available": False}
        if not self.allow_text:
            return {**empty, "code": "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"}
        try:
            row, raw = self._require_current_stdout(observation_id)
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
        except _ACCESS_ERRORS:
            return {**empty, "code": "STDOUT_CAPTURE_UNAVAILABLE_OR_UNAUTHORIZED"}
        if not raw.captured_bytes:
            return {**empty, "code": "STDOUT_CAPTURE_EMPTY"}
        source = observation_id, "stdout", raw.digest
        visible = [
            (window["start_byte"], window["end_byte"], "")
            for window in windows if self.window_key(window)[:3] == source
            and window.get("receipt_id") and not window.get("text_lossy")
        ]
        ranges = self.merge_ranges([(left, right) for left, right, _ in visible])
        missing = self._range_gaps((0, raw.captured_bytes), visible)
        incomplete = raw.truncated or not raw.capture_complete
        outstanding = self.unconfirmed_dispatch_windows().get(source, ())
        pending = [(left, right, "") for left, right in outstanding]
        unconfirmed = self.merge_ranges([
            (max(left, gap_start), min(right, gap_end))
            for gap_start, gap_end in missing for left, right in outstanding
            if left < gap_end and gap_start < right
        ])
        recoverable = [list(gap) for bounds in missing for gap in self._range_gaps(bounds, pending)]
        raw_available = self.available(BudgetResource.MODEL_RAW_BYTES)
        if unconfirmed and recoverable:
            # Do not advertise current-request bytes again or promise a fresh tail
            # after this request takes the remaining allowance. A known Receipt
            # can still be restored at zero first-delivery cost.
            try:
                raw_available -= sum(
                    right - left
                    for window in windows if not window.get("text_lossy")
                    for receipt in (self._window_receipt(window),)
                    for left, right in self._range_gaps(
                        (receipt.start, receipt.end), self._charge_ranges(receipt),
                    )
                )
                if raw_available <= 0:
                    recoverable = self.merge_ranges([
                        (left, right) for start, end in recoverable
                        for left, right, _ in self._receipt_coverage(row, raw, (start, end))[0]
                    ])
            except _ACCESS_ERRORS:
                recoverable = []
        can_restore = (
            not terminal and self.raw_turn_bytes > 0
            and self.available(BudgetResource.EVIDENCE_ACCESS) != 0
            and self.available(BudgetResource.ARCHIVE_SCAN_BYTES) >= 2 * raw.captured_bytes
            and (not missing or bool(recoverable) and (bool(unconfirmed) or raw_available > 0))
        )
        code = None
        if missing:
            code = (
                "PREVIOUS_DELIVERY_UNCONFIRMED" if unconfirmed
                else "TERMINAL_NO_NEW_COVERAGE" if terminal
                else next((entry["code"] for entry in self._working_set_omissions
                           if self.window_key(entry)[:3] == source
                           and any(entry["start_byte"] < right and left < entry["end_byte"]
                                   for left, right in missing)), None)
            )
            if code is None:
                code = (
                    "WORKING_SET_CAPACITY" if self.raw_bytes({"windows": windows}) >= self.raw_turn_bytes
                    else preparation_code or "RAW_RANGE_NOT_PRESENTED"
                )
        elif incomplete:
            code = "CAPTURE_TRUNCATED" if raw.truncated else "CAPTURE_INCOMPLETE"
        return {
            **empty, "capture_ref": observation_id,
            "captured_bytes": raw.captured_bytes, "capture_complete": raw.capture_complete,
            "truncated": raw.truncated, "ranges_in_this_request": ranges,
            "undelivered_ranges": [list(bounds) for bounds in missing],
            "restore_available": can_restore,
            **({"unconfirmed_ranges": unconfirmed, "recoverable_ranges": recoverable if can_restore else []}
               if unconfirmed else {}),
            "status": ("PARTIAL" if ranges else "OMITTED") if missing else
                      ("PARTIAL" if incomplete else "OK"),
            **({"code": code} if code else {}),
        }

    def authorize_observe_stdout(self, results: tuple[dict, ...]) -> None:
        """A projected restore locator grants no authority beyond its current source."""
        for result in results:
            view = result.get("raw_delivery")
            if not isinstance(view, dict) or not (capture := view.get("capture_ref")):
                continue
            if capture != result.get("observation_id"):
                raise PermissionDenied("MODEL_WIRE_OBSERVE_CAPTURE_CHANGED")
            row, raw = self._require_current_stdout(capture)
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
            if (view.get("captured_bytes"), view.get("capture_complete"), view.get("truncated")) != (
                raw.captured_bytes, raw.capture_complete, raw.truncated,
            ):
                raise PermissionDenied("MODEL_WIRE_OBSERVE_CAPTURE_CHANGED")

    def authorize_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        """Check the actual raw windows and archive locators against live role authority."""
        workbench = payload.get("context_pack", {})
        for item in (workbench, *results):
            recall = item.get("evidence_access_feedback")
            if isinstance(recall, dict) and recall.get("operation") == "recall":
                if recall.get("status") == "OK":
                    self._revalidate_recall(recall)
        views = (workbench, *(item.get("evidence_access_feedback") or {}
                              for item in (payload, workbench, *results)))
        associations = [
            row for view in views for row in
            (view.get("topology", view)).get("reference_associations", ())
        ]
        if associations:
            if self.relations is None:
                raise PermissionDenied("TOPOLOGY_ASSOCIATION_UNAVAILABLE")
            allowed = self.relations().reference_association_view()
            for raw in associations:
                row = ReferenceAssociations.model_validate(raw)
                if row != allowed.reference_associations(row.report_ref, limit=len(row.matches)):
                    raise PermissionDenied("TOPOLOGY_ASSOCIATION_UNAVAILABLE")
        _, observations, windows = self._wire_archives(payload, results)
        if options := payload.get("settlement", {}).get("restore_options"):
            current = self.settlement_restore_options(payload.get("evidence_working_set", []))
            if any(option not in current for option in options):
                raise PermissionDenied("SETTLEMENT_CAPTURE_UNAVAILABLE")
        for window in windows:
            self._window_receipt(window)
        seen = set()
        case = self.case()
        policy = ReadPermissionPolicy.for_task(case.task)
        with self.store.transaction(write=False) as tx:
            if tx.get(case.case_id).task != case.task:
                raise PermissionDenied("MODEL_WIRE_TASK_CHANGED")
            for row in observations:
                ref = row["observation_id"]
                if ref not in seen:
                    source = tx.observation(case.case_id, ref)
                    if (
                        source is None or source.request is None or not source.matches_request(source.request)
                        or not self._admits(source)
                    ):
                        raise PermissionDenied("MODEL_WIRE_OBSERVATION_UNAUTHORIZED")
                    policy.check(case.task, source.request)
                    seen.add(ref)
        for row in observations:
            for raw in row.get("raw_output_refs", ()):
                _, source = self._raw_ref(row["observation_id"], raw["stream"])
                if (source.digest, source.captured_bytes) != (raw["digest"], raw["captured_bytes"]):
                    raise ContractViolation("MODEL_WIRE_ARCHIVE_CHANGED")

        # Location-only results carry no Receipt. Recheck the precise
        # authorized archive version at the final wire, even if deduplication
        # removed every raw window from their result.
        view = payload.get("context_pack", payload.get("context", {}))
        for feedback in (item.get("evidence_access_feedback") for item in (payload, view, *results)):
            if not isinstance(feedback, dict) or not feedback.get("match_locations"):
                continue
            obs, stream, digest = (
                feedback["observation_id"], feedback["stream"], feedback["blob_digest"],
            )
            if not self.allow_text:
                raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
            row, source = self._raw_ref(obs, stream)
            archive = self.store.raw_outputs(row.case_id)
            if source.digest != digest or archive.archive_stamp(
                source.digest, source.captured_bytes,
            ) != self._verified_archive_stamps.get((obs, stream, digest)):
                raise ContractViolation("MODEL_WIRE_ARCHIVE_CHANGED")

    def annotate_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        """Project confirmation history against the exact selected wire windows."""
        workbench, observations, windows = self._wire_archives(payload, results)

        displayed: dict[tuple[str, OutputStream], tuple[ObservationRecord, RawOutputRef, dict] | None] = {}
        task_revision = self.case().task.revision

        def describe(capture: str, stream: OutputStream):
            key = capture, stream
            if key in displayed:
                return displayed[key]
            displayed[key] = None
            if not self.allow_text:
                return None
            try:
                row, archived = self._raw_ref(capture, stream)
                self.store.raw_outputs(row.case_id).assert_archived(archived.digest, archived.captured_bytes)
            except _ACCESS_ERRORS:
                return None
            confirmed = self.merge_ranges([
                (receipt.start, receipt.end) for receipt in self.receipts.values()
                if (receipt.observation_id, receipt.stream, receipt.blob_digest, receipt.task_revision)
                == (*key, archived.digest, task_revision)
            ])
            present = [window for window in windows if (
                window["observation_id"], window["stream"], window["blob_digest"],
            ) == (*key, archived.digest) and window.get("text") and not window.get("text_lossy")]
            complete = (archived.capture_complete and not archived.truncated
                        and confirmed == [[0, archived.captured_bytes]])
            view = {
                "seen": "FULL" if complete else "PARTIAL" if confirmed else "UNSEEN",
                "visibility": "PRESENT" if present else "FOLDED",
                "confirmed_ranges": confirmed,
                "present_ranges": self.merge_ranges([(window["start_byte"], window["end_byte"])
                                                     for window in present]),
                "present_evidence_refs": list(dict.fromkeys(window["evidence_ref"] for window in present
                                                            if window.get("evidence_ref"))),
            }
            displayed[key] = row, archived, view
            return displayed[key]

        for row in observations:
            if "observation_id" not in row:
                continue
            if "raw_output_refs" in row:
                row["raw_output_refs"] = [
                    {**stream, **description[2]} for stream in row["raw_output_refs"]
                    if (description := describe(row["observation_id"], stream["stream"])) is not None
                ]
        described = {row["observation_id"] for row in observations if "observation_id" in row}
        for row in workbench.get("evidence_catalog", ()):
            if row.get("content_kind") != "RAW_CAPTURE":
                continue
            if (description := describe(row["observation_id"], "stdout")) is None:
                row.pop("capture_ref", None)
                continue
            source, archived, view = description
            if source.observation_id in described:
                row.update(seen=view["seen"], visibility=view["visibility"])
            else:
                row.update(view, device=source.device, operation=source.operation,
                           stream="stdout", captured_bytes=archived.captured_bytes,
                           capture_complete=archived.capture_complete, truncated=archived.truncated)
                if source.request is not None and "command" in source.request.args:
                    row["command"] = source.request.args["command"]

    def delivered_windows(self) -> list[dict[str, JsonValue]]:
        """Project bounded locators for your already delivered, reusable raw windows."""
        windows: list[dict[str, JsonValue]] = []
        for identity, receipt in reversed(self.receipts.items()):
            if self.delivered_answer_receipts(identity):
                row, source = self._raw_ref(receipt.observation_id, receipt.stream)
                windows.append({
                    "receipt_id": identity, "device": row.device, "operation": row.operation,
                    "receipt_ref": f"receipt:{identity}",
                    **({"command": row.request.args["command"]}
                       if row.request is not None and "command" in row.request.args else {}),
                    "observation_id": receipt.observation_id,
                    "capture_ref": receipt.observation_id,
                    **self._window_evidence_ref(receipt),
                    "stream": receipt.stream,
                    "start_byte": receipt.start,
                    "end_byte": receipt.end,
                    "captured_bytes": source.captured_bytes,
                    "capture_complete": source.capture_complete,
                    "epoch_match": receipt.epoch_match,
                    "task_revision": receipt.task_revision,
                })
                if len(windows) == 8:
                    break
        return windows

    def _epoch(self, row: ObservationRecord) -> str:
        actual = row.payload
        pairs = [(actual.get(key), value) for key, value in self.epochs.model_dump().items()]
        if (
            self.observation_is_fresh is not None and not self.observation_is_fresh(row)
        ) or any(old is not None and new is not None and old != new for old, new in pairs):
            return "HISTORICAL"
        if pairs and all(old is not None and old == new for old, new in pairs):
            return "MATCH"
        return "UNKNOWN"

    def _epoch_snapshot(self, row: ObservationRecord) -> tuple[str, tuple[object, ...]]:
        return self._epoch(row), tuple(row.payload.get(key) for key in ContextEpochs.model_fields)

    def remaining(self) -> dict[str, JsonValue]:
        return {key.value: wire_balance(self.available(key)) for key in ACCESS_RESOURCES}

    @property
    def rejection_code(self) -> str | None:
        feedback = self._feedback or {}
        code = feedback.get("code")
        return code if feedback.get("status") == "REJECTED" and isinstance(code, str) else None

    @property
    def exhausted_empty_search(self) -> bool:
        feedback = self._feedback or {}
        return (
            feedback.get("operation") == "search" and feedback.get("status") in {"OK", "REUSED_QUERY"}
            and feedback.get("matches") == [] and feedback.get("next_cursor") is None
        )

    @property
    def has_pending_raw(self) -> bool:
        return bool(self._pending)

    def take_feedback(self, *, consume: bool = True) -> dict[str, JsonValue] | None:
        feedback = self._feedback
        if consume:
            self._feedback = None
        return feedback

    def detach_feedback(self):
        """Detach one staged result so later accesses cannot overwrite its receipts."""
        if self._feedback is None:
            return None
        state = (self._feedback, self._pending, self._feedback_origin, self._feedback_raw_ref,
                 self._feedback_epoch)
        self._feedback = None
        self._pending = {}
        self._feedback_origin = None
        self._feedback_raw_ref = None
        self._feedback_epoch = None
        return state

    def prepare_handoff(
        self, observation_id: str, end: int | None, *, start: int = 0, raw_capacity: int | None = None,
    ):
        """Stage a receiver-owned capture or exact window without replacing its active tool result."""
        staged = self.detach_feedback()
        try:
            self.execute(EvidenceAction(root=ReadEvidenceAction(
                observation_ids=(observation_id,), stream="stdout",
                byte_range=(start, end) if end is not None else None,
            )), automatic=True, raw_capacity=raw_capacity)
            return self.detach_feedback()
        finally:
            if staged is not None:
                (self._feedback, self._pending, self._feedback_origin, self._feedback_raw_ref,
                 self._feedback_epoch) = staged

    def revalidate_detached(
        self, state, invocation: str = "scoping:dispatch", *, current_only: bool = False,
    ):
        """Recheck authorization and archive identity immediately before tool dispatch."""
        feedback, pending, origin, original_ref, original_epoch = state
        if origin is None or feedback.get("status") not in {
            "OK", "PARTIAL", "ALREADY_IN_CONTEXT", "REUSED_QUERY",
        }:
            return state
        old_pending, old_origin, old_ref, old_epoch = (
            self._pending, self._feedback_origin, self._feedback_raw_ref, self._feedback_epoch,
        )
        try:
            self._pending, self._feedback_origin = pending, origin
            self._feedback_epoch = original_epoch
            if original_ref is not None:
                if not self.allow_text:
                    raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
                sources = self._sources(origin[1])
                observation_id = self._feedback_observation_id(feedback)
                source = next(
                    (pair for pair in sources if pair[0].observation_id == observation_id), None,
                )
                if source is None or source[1] != original_ref or (
                    self._epoch_snapshot(source[0]) != original_epoch
                ) or any(
                    receipt.raw_ref != source[1]
                    or (receipt.epoch_match, receipt.epochs) != self._epoch_snapshot(source[0])
                    for receipt in pending.values()
                ):
                    raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
                if current_only:
                    if self._epoch(source[0]) == "HISTORICAL":
                        raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
                    if original_ref.stream == "stdout":
                        self._require_current_stdout(observation_id)
                self._feedback_raw_ref = source[1]
            prepared = self.prepare_delivery(feedback, invocation)
            return prepared, dict(self._pending), origin, original_ref, original_epoch
        except _ACCESS_ERRORS as exc:
            rejected = {"operation": feedback.get("operation"), "status": "REJECTED",
                        "code": _access_code(exc), "remaining": self.remaining()}
            return rejected, {}, origin, original_ref, original_epoch
        finally:
            self._pending, self._feedback_origin, self._feedback_raw_ref, self._feedback_epoch = (
                old_pending, old_origin, old_ref, old_epoch,
            )

    def knows_cursor(self, action: EvidenceAction) -> bool:
        cursor = getattr(action.root, "cursor", None)
        return not cursor or cursor in self._cursors

    def cursor_refs(self) -> frozenset[str]:
        return frozenset(self._cursors)

    def discard_feedback(self) -> None:
        self._pending.clear()
        self._feedback = None
        self._feedback_origin = None
        self._feedback_raw_ref = None
        self._feedback_epoch = None

    def prepare_delivery(
        self, feedback: dict[str, JsonValue], invocation: str,
    ) -> dict[str, JsonValue]:
        """Refresh an acquired projection without executing its EvidenceAction again."""
        reused_query = feedback.get("status") == "REUSED_QUERY"
        if reused_query or (
            feedback.get("matches") == [] and feedback.get("query_ref")
        ):
            origin = self._feedback_origin
            if origin is not None:
                action, key = origin[1:3]
                cached = self._query_results.get(key)
                if cached and self._query_stamp(action) == cached[0]:
                    return {**feedback, "remaining": self.remaining()}
            code = "QUERY_CONTEXT_CHANGED" if reused_query else "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"
            if not reused_query:
                self.trace.append("evidence_feedback_revalidated", {
                    "actor": self.actor, "invocation": invocation, "operation": "search",
                    "status": "REJECTED", "code": code, "archive_scan_bytes": 0,
                }, commit=self.persist_budget)
            return {"operation": feedback["operation"], "status": "REJECTED",
                    "code": code, "remaining": self.remaining()}
        if feedback.get("status") not in {"OK", "PARTIAL"}:
            prepared = {**feedback, "remaining": self.remaining()}
            if feedback.get("status") == "ALREADY_IN_CONTEXT":
                try:
                    row, ref = self._raw_ref(feedback["observation_id"], feedback["stream"])
                    if ref != self._feedback_raw_ref or self._epoch_snapshot(row) != self._feedback_epoch:
                        raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
                    if self.recall_rows is not None and feedback.get("restored") is False:
                        stamp = self.store.raw_outputs(row.case_id).archive_stamp(ref.digest, ref.captured_bytes)
                        key = row.observation_id, ref.stream, ref.digest
                        if stamp != self._verified_archive_stamps.get(key):
                            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
                except _ACCESS_ERRORS as exc:
                    return {"operation": feedback["operation"], "status": "REJECTED",
                            "code": _access_code(exc), "remaining": self.remaining()}
            if feedback.get("status") == "REUSED":
                try:
                    for ref in feedback["material_refs"]:
                        if ref.startswith("receipt:"):
                            if not self.delivered_answer_receipts(ref):
                                raise PermissionDenied("EVIDENCE_REUSE_NO_LONGER_AVAILABLE")
                        else:
                            _, source, active = self._resolve_pool_evidence(ref)
                            if not active or self._epoch(source) == "HISTORICAL":
                                raise PermissionDenied("EVIDENCE_REUSE_NO_LONGER_AVAILABLE")
                except _ACCESS_ERRORS as exc:
                    prepared = {"operation": feedback["operation"], "status": "REJECTED",
                                "code": _access_code(exc), "remaining": self.remaining()}
            return prepared
        quota: dict[BudgetResource, int] = {}
        spent: dict[BudgetResource, int] = {}
        try:
            origin = self._feedback_origin
            if origin is None or origin[0] != self.case().case_id:
                raise PermissionDenied("EVIDENCE_FEEDBACK_CASE_CHANGED")
            _, action, key, offset = origin
            inner = action.root
            if isinstance(inner, RecallEvidenceAction):
                result = self._revalidate_recall(feedback)
            elif self._feedback_raw_ref is not None:
                result = self._prepare_raw_delivery(action, feedback, invocation, quota, spent)
            elif isinstance(inner, QueryTopologyAction):
                query = self._query_results.get(feedback.get("query_ref"))
                if query and self._query_stamp(action) == query[0]:
                    return {**feedback, "remaining": self.remaining()}
                result = self._topology(inner, key, offset)
                result["new_knowledge"] = self.topology_progress(result)
                if not result["new_knowledge"] and inner.mode != "LIST_COMMANDS":
                    result["meaning"] = "This query added no new topology. Use the returned structure where applicable."
            else:
                raise ContractViolation("EVIDENCE_FEEDBACK_REVALIDATION_UNAVAILABLE")
        except _ACCESS_ERRORS as exc:
            self._pending.clear()
            result = {"status": "REJECTED", "code": _access_code(exc)}
        finally:
            if quota:
                self.budget.commit(invocation + ":scan", spent)
        prepared: dict[str, JsonValue] = {
            "operation": feedback.get("operation"), "status": "OK", **result,
            "remaining": self.remaining(),
        }
        if (query_ref := feedback.get("query_ref")) and (query := self._query_results.get(query_ref)):
            if prepared["status"] == "OK" and self._query_stamp(action) == query[0]:
                prepared["query_ref"] = query_ref
        if spent or prepared["status"] == "REJECTED":
            self.trace.append("evidence_feedback_revalidated", {
                "actor": self.actor, "invocation": invocation,
                "operation": prepared["operation"], "status": prepared["status"],
                "code": prepared.get("code"),
                "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
            }, commit=self.persist_budget)
        return prepared

    def _prepare_raw_delivery(
        self, action: EvidenceAction, feedback: dict[str, JsonValue], invocation: str,
        quota: dict[BudgetResource, int], spent: dict[BudgetResource, int],
    ) -> dict[str, JsonValue]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        sources = self._sources(action)
        original = self._feedback_raw_ref
        source = next((pair for pair in sources if pair[1] == original
                       and pair[0].observation_id == self._feedback_observation_id(feedback)), None)
        if source is None:
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        row, ref = source
        if self._epoch_snapshot(row) != self._feedback_epoch:
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        result = dict(feedback)
        epoch = self._epoch(row)
        ranges: list[tuple[int, int, str, str | None]] = []
        windows = feedback.get("windows", [])
        assert isinstance(windows, list)
        rebuilt: list[JsonValue] = []
        for window in windows:
            assert isinstance(window, dict)
            text, start, end = window["text"], window["start_byte"], window["end_byte"]
            identity = window.get("receipt_id")
            assert isinstance(text, str) and type(start) is int and type(end) is int
            if (
                window.get("observation_id") != row.observation_id
                or window.get("stream") != ref.stream
                or window.get("blob_digest") != ref.digest
                or window.get("task_revision") != self.case().task.revision
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            if identity is not None:
                pending = self._pending.get(str(identity))
                if (
                    pending is None or pending.observation_id != row.observation_id
                    or pending.stream != ref.stream or pending.blob_digest != ref.digest
                    or (pending.start, pending.end) != (start, end)
                    or sha256(text.encode()).hexdigest() != pending.slice_digest
                ):
                    raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
            ranges.append((start, end, text, None))
            rebuilt.append({**window, "epoch_match": epoch})
        if "windows" in feedback:
            result["windows"] = rebuilt
        scan_bytes = ref.captured_bytes
        if scan_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
            raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
        resource = BudgetResource.ARCHIVE_SCAN_BYTES
        self.budget.reserve(invocation + ":scan", {resource: scan_bytes})
        quota[resource] = scan_bytes
        archive = self.store.raw_outputs(row.case_id)
        match_locations = result.get("match_locations")
        before = archive.archive_stamp(ref.digest, scan_bytes) if match_locations else None
        if scan_bytes:
            data = archive.read_capture(
                ref.digest, scan_bytes, account=lambda count: spent.update({resource: count}),
            )
        else:
            archive.assert_archived(ref.digest, scan_bytes)
            data = b""
        for start, end, text, digest in ranges:
            piece = data[start:end]
            if (
                not 0 <= start <= end <= scan_bytes
                or piece.decode("utf-8", errors="replace") != text
                or (digest is not None and sha256(piece).hexdigest() != digest)
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
        if match_locations:
            search = action.root
            if (
                not isinstance(search, SearchEvidenceAction)
                or not isinstance(match_locations, list)
                or result.get("blob_digest") != ref.digest
                or before is None or archive.archive_stamp(ref.digest, scan_bytes) != before
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            for locator in match_locations:
                if not isinstance(locator, dict):
                    raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
                bounds = locator.get("match_range")
                if not isinstance(bounds, list) or len(bounds) != 2:
                    raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
                start, end = bounds
                if (
                    type(start) is not int or type(end) is not int
                    or not 0 <= start < end <= scan_bytes
                    or data[start:end] != search.query.encode()
                    or locator["restore"] != self._restore_near_match(
                        row.observation_id, ref.stream, data.count(b"\n", 0, start) + 1,
                    )
                ):
                    raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            self._verified_archive_stamps[row.observation_id, ref.stream, ref.digest] = before
        return result

    @staticmethod
    def _feedback_observation_id(feedback: dict[str, JsonValue]) -> JsonValue:
        if "observation_id" in feedback:
            return feedback["observation_id"]
        if isinstance(span := feedback.get("span"), dict):
            return span["observation_id"]
        windows = feedback.get("windows")
        if isinstance(windows, list) and windows and isinstance(windows[0], dict):
            return windows[0]["observation_id"]
        return None

    def bind_topology_citation(self, ref: str, basis: Mapping[str, dict]) -> str:
        canonical = canonical_ref(ref)
        proof = basis.get(canonical)
        if proof is None:
            raise ReferenceIssue("TOPOLOGY", "SOURCE_UNAVAILABLE", "source_refs", ref)
        return bind_delivered_version(
            ref, "source_refs", current=topology_version(proof),
            delivered=self._delivered_topology_versions, request={}, kind="TOPOLOGY",
        )

    def confirm_topology_versions(self, view: dict) -> None:
        # Only Host-confirmed Wire rows are versions; candidate metadata never grants authority.
        note_topology_delivery(self._delivered_topology_versions, view)

    def delivered(self, feedback: object, invocation: str) -> tuple[str, ...]:
        """Acknowledge the matching windows in the confirmed Provider request."""
        if not isinstance(feedback, dict):
            return ()
        if (cache_key := feedback.get("query_ref")) and (cached := self._query_results.get(cache_key)):
            stamp, result, seen = cached
            if feedback.get("status") == "OK" or feedback.get("status") == "REUSED_QUERY" and seen is not None:
                if self._query_ranges_visible(result):
                    self._query_results[cache_key] = stamp, result, self._access_sequence
        new_refs = []
        if (fact := self._projected_feedback(feedback)) is not None and feedback.get("active") is True:
            marker = ("route_projection", self.case().task.revision, fact["evidence_id"])
            new_coverage = marker not in self._presented
            self.trace.append("evidence_projection_delivered", {
                "actor": self.actor, "invocation": invocation,
                "evidence_id": fact["evidence_id"], "observation_id": fact["observation_id"],
                "parser_version": fact["parser_version"],
                "archive_digest": fact["fact"]["archive_digest"],
                "projection_sha256": sha256(dumps(fact, sort_keys=True).encode()).hexdigest(),
                "new_coverage": new_coverage,
            })
            self._presented.add(marker)
            self._principal_coverage["projections"].add(marker)
            if new_coverage:
                new_refs.append(fact["evidence_id"])
        windows = feedback.get("windows")
        if feedback.get("operation") == "query_topology" and feedback.get("status") == "OK":
            self.confirm_topology_versions(feedback)
            if references := feedback.get("references"):
                self.confirm_topology_versions({"edges": references})
            novel = self.topology_progress(feedback, confirm=True)
            self.trace.append("topology_delivered", {
                "actor": self.actor, "invocation": invocation, "case_revision": self.case().revision,
                "mode": feedback.get("mode"),
                "new_knowledge": novel,
                "result_sha256": sha256(dumps(feedback, sort_keys=True).encode()).hexdigest(),
            })
        if not isinstance(windows, list):
            return tuple(new_refs)
        for window in windows:
            if not isinstance(window, dict):
                continue
            identity = window.get("receipt_id")
            if not isinstance(identity, str) or identity not in self._pending:
                continue
            receipt = self._pending[identity]
            text = window.get("text")
            if (
                not isinstance(text, str)
                or window.get("observation_id") != receipt.observation_id
                or window.get("stream") != receipt.stream
                or window.get("blob_digest") != receipt.blob_digest
                or window.get("slice_digest") != receipt.slice_digest
                or (window.get("start_byte"), window.get("end_byte"))
                != (receipt.start, receipt.end)
                or sha256(text.encode()).hexdigest() != receipt.slice_digest
            ):
                continue
            if receipt.case_id != self.case().case_id:
                continue
            if identity in self.receipts:
                self._pending.pop(identity, None)
                continue
            substantive = _substantive_text(text)
            new_bytes = self._new_coverage_bytes(receipt) if substantive else 0
            new_coverage = new_bytes > 0
            self.trace.append("evidence_window_delivered", {
                **receipt.audit(identity), "actor": self.actor, "invocation": invocation,
                **(self._window_evidence_ref(receipt)
                   if substantive and receipt.stream == "stdout" else {}),
                "raw_bytes": receipt.end - receipt.start,
                "projection_source": window.get("projection_source", "ACCESS"),
                **{key: window[key] for key in ("tool_call_id", "query_invocation") if key in window},
                "case_revision": self.case().revision, "substantive": substantive,
                "epoch_match": receipt.epoch_match,
                "new_coverage": new_coverage, "new_coverage_bytes": new_bytes,
                **{
                    name: value for name, value in zip(ContextEpochs.model_fields, receipt.epochs)
                    if isinstance(value, str)
                },
            })
            self.receipts[identity] = receipt
            self._pending.pop(identity, None)
            if substantive:
                self._substantive_receipts.add(identity)
                if new_coverage and self.delivered_answer_receipts(identity):
                    new_refs.append("receipt:" + identity)
                self._unavailable_windows.discard(receipt.locator)
        return tuple(new_refs)

    def _new_coverage_bytes(self, receipt: Receipt) -> int:
        covered = sorted(
            (max(other_start, receipt.start), min(other_end, receipt.end))
            for other_start, other_end, _ in self._charge_ranges(receipt)
            if other_start < receipt.end and receipt.start < other_end
        )
        new_bytes = receipt.end - receipt.start
        end = receipt.start
        for left, right in covered:
            new_bytes -= max(0, right - max(left, end))
            end = max(end, right)
        return new_bytes

    def delivered_inspected_evidence(self, feedback: object) -> str | None:
        """Confirm the Evidence ID and its source bytes arrived in the invocation."""
        if not isinstance(feedback, dict) or feedback.get("status") != "OK":
            return None
        ref = feedback.get("raw_evidence_ref")
        if not isinstance(ref, str):
            return None
        observation_id = self._feedback_observation_id(feedback)
        if not isinstance(observation_id, str):
            return None
        if not set(feedback.get("projected_receipt_refs", ())) & set(self.delivered_answer_receipts(observation_id)):
            return None
        return ref

    def _recall_page(
        self, action: RecallEvidenceAction, key: str, offset: int,
        *, prepared: dict | None = None,
    ) -> dict:
        if self.recall_rows is None:
            raise PermissionDenied("RECALL_UNAVAILABLE")
        authority, rows = self.recall_rows(action.target)
        if not rows:
            raise PermissionDenied("RECALL_UNAVAILABLE")
        case = self.case()
        stamp = sha256(dumps([
            self.actor, case.case_id, case.task.revision, self.epochs.model_dump(mode="json"),
            authority, rows,
        ], sort_keys=True).encode()).hexdigest()
        if action.cursor:
            previous = self._cursors.get(action.cursor)
            if previous != (key, 0, offset, (stamp,)):
                raise PermissionDenied("RECALL_CURSOR_CHANGED")
        selected = []
        page_bytes = 0
        for source in rows[offset:offset + 8]:
            row = source
            size = len(dumps(row, ensure_ascii=False).encode())
            if size > 12000:
                row = {"section": "gap", "value": {"code": "RECALL_ITEM_EXCEEDS_PAGE"}}
                size = len(dumps(row).encode())
            if page_bytes + size > 12000:
                break
            selected.append(row)
            page_bytes += size

        result = {"target": action.target.model_dump(mode="json"), "new_knowledge": False}
        for row in selected:
            section, value = row["section"], row["value"]
            if section in {"nodes", "relation_group"}:
                graph = result.setdefault("cognition_graph", {"nodes": [], "relations": []})
                nodes = [value] if section == "nodes" else value["nodes"]
                if section == "relation_group":
                    graph["relations"].append(value["relation"])
                for node in nodes:
                    if node not in graph["nodes"]:
                        graph["nodes"].append(node)
            else:
                result.setdefault(section, []).append(value)
        if offset + len(selected) < len(rows):
            remaining = offset + len(selected)
            if prepared is None:
                cursor = self._cursor(key, 0, remaining, (stamp,))
            else:
                cursor = prepared.get("next_cursor")
                if not cursor or self._cursors.get(cursor) != (key, 0, remaining, (stamp,)):
                    raise PermissionDenied("RECALL_CURSOR_CHANGED")
            result["next_cursor"] = cursor
        return result

    def _revalidate_recall(self, feedback: dict) -> dict:
        origin = self._feedback_origin
        if origin is None or origin[0] != self.case().case_id:
            raise PermissionDenied("RECALL_CONTEXT_CHANGED")
        _, action, key, offset = origin
        if not isinstance(action.root, RecallEvidenceAction):
            raise PermissionDenied("RECALL_CONTEXT_CHANGED")
        current = self._recall_page(action.root, key, offset, prepared=feedback)
        if current != {k: v for k, v in feedback.items() if k not in {"operation", "status", "remaining"}}:
            raise PermissionDenied("RECALL_CONTEXT_CHANGED")
        return current

    def _cursor(
        self, key: str, index: int, offset: int, digests: tuple[str, ...] = (),
    ) -> str:
        token = uuid4().hex
        self._cursors[token] = key, index, offset, digests
        return token

    def _window(
        self, row: ObservationRecord, ref: RawOutputRef, window: RawOutputWindow,
        remaining: int,
    ) -> tuple[dict[str, JsonValue], int]:
        data = window.data[:remaining]
        text = data.decode("utf-8", errors="replace")
        if len(text.encode()) > remaining:
            data = data[:remaining // 3]
            text = data.decode("utf-8", errors="replace")
        receipt = None
        end = window.start_byte + len(data)
        if data and text.encode() == data:
            receipt = uuid4().hex
            self._pending[receipt] = Receipt(
                row.case_id, row.observation_id, ref.stream, window.start_byte, end,
                ref.digest, sha256(data).hexdigest(), ref, self._epoch(row),
                tuple(row.payload.get(key) for key in ContextEpochs.model_fields),
                self.case().task.revision,
            )
        return {
            "observation_id": row.observation_id, "capture_ref": row.observation_id,
            "stream": ref.stream, "text": text,
            **(self._window_evidence_ref(self._pending[receipt])
               if receipt and ref.stream == "stdout" and _substantive_text(text) else {}),
            "device": row.device, "operation": row.operation,
            **({"command": row.request.args["command"]}
               if row.request is not None and "command" in row.request.args else {}),
            "start_byte": window.start_byte, "end_byte": end,
            "start_line": window.start_line, "receipt_id": receipt,
            "blob_digest": ref.digest, "slice_digest": sha256(data).hexdigest(),
            "task_revision": self.case().task.revision,
            "truncated": ref.truncated, "capture_complete": ref.capture_complete,
            "captured_bytes": ref.captured_bytes,
            "epoch_match": self._epoch(row),
            "next_byte": end if end < ref.captured_bytes else None,
            "window_limited": len(data) < len(window.data) or len(data) == MAX_WINDOW_BYTES,
            "text_lossy": text.encode() != data,
        }, len(text.encode())

    def _resolve_pool_evidence(self, evidence_id: str) -> tuple[EvidenceRecord, ObservationRecord, bool]:
        case = self.case()
        with self.store.transaction(write=False) as tx:
            if tx.get(case.case_id).task != case.task:
                raise ReferenceIssue("EVIDENCE", "OUTSIDE_SCOPE", "evidence_id", evidence_id)
            row = next(
                (item for item in tx.evidence(case.case_id, include_invalid=True)
                 if item.evidence_id == evidence_id), None,
            )
            origin = tx.observation(case.case_id, row.observation_id) if row else None
            active = not tx.invalidations(case.case_id, evidence_id)
        policy = ReadPermissionPolicy.for_task(case.task)

        def permitted(source: ObservationRecord) -> bool:
            if source.request is None or not self._admits(source):
                return False
            try:
                policy.check(case.task, source.request)
            except _ACCESS_ERRORS:
                return False
            return True

        # Historical facts remain inspectable with status and epoch labels.
        row, origin = resolve_evidence(
            case.case_id, "evidence_id", evidence_id, row, origin, permitted=permitted,
        )
        if row.parser_version in ROUTE_PROJECTION_VERSIONS:
            if not active or not self.projection_is_current(row):
                raise ReferenceIssue("EVIDENCE", "STALE", "evidence_id", evidence_id)
        return row, origin, active

    @staticmethod
    def _projected_feedback(feedback: dict) -> dict | None:
        row = feedback.get("normalized_evidence")
        if isinstance(row, dict) and row.get("parser_version") in ROUTE_PROJECTION_VERSIONS and row.get("fact"):
            return row
        return None

    @staticmethod
    def _projection_size(feedback: dict) -> int:
        if EvidenceAccess._projected_feedback(feedback) is None:
            raise ContractViolation("PEER_VIEW_PROJECTION_TOO_LARGE")
        return len(dumps(feedback["normalized_evidence"]["fact"], ensure_ascii=False).encode())

    def require_command_disclosures(self, value: object) -> None:
        """Recheck catalog metadata carried in a previously emitted model batch."""
        if isinstance(value, (list, tuple)):
            for row in value:
                self.require_command_disclosures(row)
        elif isinstance(value, dict):
            if (
                value.get("operation") == "query_topology"
                and value.get("mode") == "LIST_COMMANDS"
                and value.get("coverage") == "AUTHORIZED_STATIC_REPLAY_CATALOG"
            ):
                device, shown = value.get("device"), value.get("commands")
                if (
                    not isinstance(device, str) or not isinstance(shown, list)
                    or self.topology_devices is None or device not in self.topology_devices()
                    or self.replay_commands is None
                    or (permitted := self.replay_commands(device)) is None
                    or any(
                        not isinstance(command, str) or command not in permitted for command in shown
                    )
                ):
                    raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
            for row in value.values():
                self.require_command_disclosures(row)

    def _topology(
        self, query: QueryTopologyAction, key: str, offset: int,
    ) -> dict[str, JsonValue]:
        if self.topology_devices is None or self.relations is None:
            raise ContractViolation("TOPOLOGY_UNAVAILABLE")
        devices = self.topology_devices()
        device = query.device.upper() if query.device else None
        if device and device not in devices:
            raise PermissionDenied("TOPOLOGY_DEVICE_OUTSIDE_SCOPE")
        if query.mode == "LIST_COMMANDS":
            assert device is not None
            commands = self.replay_commands(device) if self.replay_commands is not None else None
            if commands is None:
                raise ContractViolation("STATIC_REPLAY_CATALOG_UNAVAILABLE")
            end = offset + 32
            return {
                "mode": query.mode, "device": device,
                "coverage": "AUTHORIZED_STATIC_REPLAY_CATALOG",
                "commands": list(commands[offset:end]),
                "omitted_commands": max(0, len(commands) - end),
                "next_cursor": self._cursor(key, 0, end) if len(commands) > end else None,
                "interpretation": (
                    "Authorized replay catalog metadata, not an observation "
                    "or a guarantee of read availability."
                ),
            }
        coverage = "CURRENT_CASE_STRUCTURAL_KNOWLEDGE"
        if query.path_query is not None:
            if not all(object_within_devices(obj, devices) for obj in (
                query.path_query.start, query.path_query.target,
            ) if obj is not None):
                raise PermissionDenied("TOPOLOGY_PATH_OUTSIDE_SCOPE")
            if self.path_query is None:
                raise ContractViolation("PATH_QUERY_UNAVAILABLE")
            path = self.path_query(query.path_query)
            if query.path_query.kind.value == "ROUTE_CANDIDATE":
                interpretation = (
                    "Positive scoped RIB candidates, not a forwarding path or negative lookup. "
                    "Related route segments are separate local reports; a verified interface identity "
                    "does not establish which routing instance would be used on ingress."
                ) if path.related_route_segments else (
                    "Positive scoped RIB candidates, not a forwarding path or negative lookup."
                )
            elif query.path_query.kind.value.startswith("DATA_"):
                interpretation = "This data-plane query mode is not implemented; no structural fallback."
            elif path.completeness == "COMPLETE":
                interpretation = "This query found a structural path. Forwarding requires separate evidence."
            elif any(chain.reaches_target for chain in path.paths):
                interpretation = (
                    "A candidate or partial path reaches the target in the available model. "
                    "Neither a complete structure nor actual forwarding was established."
                )
            else:
                interpretation = (
                    "This query did not establish a path to the target from currently accessible "
                    "structural relationships. Actual forwarding remains unverified."
                )
            return {
                "mode": query.mode, "coverage": coverage, "path_kind": query.path_query.kind.value,
                "interpretation": interpretation,
                "path_result": path.model_dump(mode="json", exclude_defaults=True)
                | {"completeness": path.completeness},
            }
        selection = self.relations()
        if query.mode == "LIST_DEVICES":
            rows = [
                node.model_dump(mode="json", include={"id", "object"})
                for node in selection.nodes if node.object.object_type is ObjectType.DEVICE
                and (not device or node.object.identity.get("device") == device)
            ]
            return {
                "mode": query.mode, "coverage": coverage, "devices": rows[offset:offset + 12],
                "gap": None if rows else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
                "interpretation": (
                    "Devices established in the currently accessible topology under the supplied "
                    "filters. Consult the authorized device inventory for investigation candidates."
                ),
                "next_cursor": self._cursor(key, 0, offset + 12) if len(rows) > offset + 12 else None,
            }
        if query.mode == "FIND_ADDRESS":
            assert query.address is not None
            rows = selection.find_interface_address(query.address, device, query.routing_context)
            reports = selection.find_reported_next_hops(query.address, device, query.routing_context)
            combined = [
                *(("nodes", row) for row in rows),
                *(("references", report.model_dump(mode="json", exclude_defaults=True))
                  for report in reports),
            ]
            page = combined[offset:offset + 12]
            result = present_topology_versions({
                "mode": query.mode, "coverage": coverage,
                "nodes": [row for kind, row in page if kind == "nodes"],
                **({"references": [row for kind, row in page if kind == "references"]}
                   if reports else {}),
                "next_cursor": (
                    self._cursor(key, 0, offset + 12) if len(combined) > offset + 12 else None
                ),
                "gap": None if combined else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
                "interpretation": (
                    "Local addresses and scoped next-hop reports are separate. A next-hop reference "
                    "is not a proven local address or a forwarding decision."
                    if reports else "Reported local address candidates. Use GET_NODE for a citable topology view."
                    if rows else
                    "No matching local address is known in the currently accessible topology "
                    "under the supplied filters and routing context. The address owner may "
                    "still be unknown or uninvestigated."
                ),
            }, selection.citation_basis())
            if "references" in result:
                associations = selection.reference_association_view()
                rows = [
                    row.model_dump(mode="json", exclude_defaults=True)
                    for report in result["references"]
                    if (row := associations.reference_associations(report["id"])) is not None
                ]
                if rows:
                    result["reference_associations"] = rows
                reports_view = {"edges": result["references"]}
                present_topology_versions(reports_view, selection.citation_basis())
                project_topology_material(reports_view, compact=False)
            project_topology_material(result, compact=False)
            return result
        if query.mode == "GET_NODE":
            node = next((item for item in selection.nodes if item.id == query.node_ref), None)
            result = present_topology_versions({
                "mode": query.mode, "coverage": coverage,
                "node": node.model_dump(mode="json") if node else None,
                "gap": None if node else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
                **({} if node else {"interpretation": (
                    "No matching node is known in the currently accessible topology."
                )}),
            }, selection.citation_basis())
            project_topology_material(result, compact=False)
            return result
        edge_ref = query.relation_ref
        if query.mode == "GET_RELATION_DETAIL" and edge_ref and "@" in edge_ref:
            canonical, _, _ = edge_ref.rpartition("@")
            if not fullmatch(r"topology:edge:[a-f0-9]{32}", canonical):
                raise ReferenceIssue("TOPOLOGY", "WRONG_TYPE", "relation_ref", edge_ref)
            # Filter authority before comparing the requested stamp. Never expose a
            # hidden row's version, and never substitute a newer version for the requested one.
            visible = selection.select_edges(
                mode=query.mode, device=None, relation_type=None, offset=0, edge_ref=canonical,
            )
            basis = selection.citation_basis().get(canonical) if visible else None
            if basis is None:
                if canonical in self._delivered_topology_versions:
                    problem = ("STALE" if any(group.summary.id == canonical for group in selection.edges)
                               else "OUTSIDE_SCOPE")
                    raise ReferenceIssue("TOPOLOGY", problem, "relation_ref", edge_ref)
                # An unrecognized version must not become an existence oracle for inaccessible rows.
                return {"mode": query.mode, "coverage": coverage,
                        "gap": "NO_MATCH_IN_VISIBLE_KNOWLEDGE", "edges": [], "next_cursor": None}
            edge_ref = bind_delivered_version(
                edge_ref, "relation_ref", current=topology_version(basis),
                delivered=self._delivered_topology_versions, request={}, kind="TOPOLOGY",
            )
        rows = selection.select_edges(
            mode=query.mode, device=device,
            relation_type=query.relation_type,
            offset=offset, edge_ref=edge_ref,
        )
        more = (
            bool(rows and any((rows[0].omitted_sources, rows[0].omitted_conflicts, rows[0].omitted_compositions)))
            if query.relation_ref else len(rows) > 12
        )
        page_size = 4 if query.relation_ref else 12
        result = present_topology_versions({
            "mode": query.mode,
            "coverage": coverage,
            "gap": None if rows else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            **({} if rows else {"interpretation": (
                "No matching relationships are recorded in the currently accessible topology "
                "under the supplied filters. Actual connectivity remains unverified."
            )}),
            "edges": [
                {**row.model_dump(mode="json", exclude_defaults=True),
                 "direction": "DIRECTED" if row.directed else "UNDIRECTED"}
                for row in rows[:12]
            ],
            "next_cursor": self._cursor(key, 0, offset + page_size) if more else None,
        }, selection.citation_basis())
        project_topology_material(result, compact=False)
        return result

    def _query_stamp(self, action: EvidenceAction, sources=None) -> object | None:
        """Recheck the actual read authority without scanning archive bytes or traversing edges."""
        query = action.root
        if getattr(query, "cursor", None):
            return None
        case = self.case()
        try:
            if isinstance(query, QueryTopologyAction) and query.mode in _REUSABLE_TOPOLOGY_MODES:
                if self.topology_query_stamp is not None and self.topology_devices is not None:
                    devices = self.topology_devices()
                    if query.device and query.device.upper() not in devices:
                        return None
                    authority = self.topology_query_stamp()
                    if authority is not None:
                        return case.task, self.epochs, devices, authority
            elif isinstance(query, SearchEvidenceAction) and len(query.observation_ids) == 1 and self.allow_text:
                [(row, ref)] = self._sources(action) if sources is None else sources
                epoch = self._epoch_snapshot(row)
                if epoch[0] == "HISTORICAL" or ref.truncated or not ref.capture_complete:
                    return None
                with self.store.transaction(write=False) as tx:
                    if tx.invalidations(case.case_id, f"ev:{row.observation_id}:raw-cli"):
                        return None
                stamp = self.store.raw_outputs(case.case_id).archive_stamp(ref.digest, ref.captured_bytes)
                return case.task, self.epochs, row.observation_id, ref, epoch, stamp
        except _ACCESS_ERRORS:
            pass
        return None

    def _query_ranges_visible(self, result: dict, coverage=None) -> bool:
        for receipt, start, end in result.get("query_ranges", ()):
            ranges = (coverage.get(receipt, ()) if coverage is not None else [
                (row.start, row.end, identity) for identity in self._visible_receipts
                if (row := self.receipts[identity]).source == receipt
            ])
            if self._range_gaps((start, end), ranges):
                return False
        return True

    def _reused_query(self, key: str, stamp: object) -> dict | None:
        cached = self._query_results.get(key)
        if stamp is None or cached is None or cached[0] != stamp or cached[2] is None:
            return None
        _, result, seen = cached
        empty_search = result.get("operation") == "search" and result.get("matches") == []
        if not empty_search and (seen != self._access_sequence or not self._query_ranges_visible(result)):
            return None
        return {
            **{name: value for name, value in result.items() if name != "query_ranges"},
            "status": "REUSED_QUERY", "query_ref": key,
            "meaning": (
                result["meaning"] if empty_search else
                "The confirmed result is still visible. Repeating this query against unchanged "
                "topology cannot discover additional structure."
                if result.get("operation") == "query_topology"
                else "The confirmed result is still visible. This query added no new knowledge."
            ),
        }

    def execute(
        self, action: EvidenceAction, *, in_context: Collection[str] = (), automatic: bool = False,
        tool_call: tuple[str, str] | None = None, raw_capacity: int | None = None,

    ) -> bool:
        """Stage model feedback. Return whether the action revealed new material."""
        inner = action.root
        op = inner.operation
        event_kind = "evidence_handoff_access" if automatic else "evidence_access"
        binding = {"invocation": tool_call[0], "tool_call_id": tool_call[1]} if tool_call else {}
        spent: dict[BudgetResource, int] = {}
        call = uuid4().hex
        if isinstance(inner, QueryTopologyAction):
            inner = inner.model_copy(update={
                field: value.upper() for field in ("device", "relation_type")
                if (value := getattr(inner, field)) is not None
            })
            action = EvidenceAction(root=inner)
        key = sha256(action.model_dump_json(exclude={"cursor"}).encode()).hexdigest()
        self.discard_feedback()
        observation_id = None
        bounds = None
        requested_source = None
        try:
            if self.seconds() <= 0:
                raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
            if op in _TEXT_OPERATIONS and not self.allow_text:
                raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
            index, offset, digests = 0, 0, ()
            cursor_arg = getattr(inner, "cursor", None)
            if cursor_arg:
                saved = self._cursors.get(cursor_arg)
                if saved is None or saved[0] != key:
                    raise ContractViolation("EVIDENCE_CURSOR_MISMATCH")
                _, index, offset, digests = saved
            if not automatic and self.available(BudgetResource.EVIDENCE_ACCESS) == 0:
                raise BudgetExceeded("EVIDENCE_ACCESS_EXHAUSTED")
            self._last_missing_ref = None
            spent = {} if automatic else {BudgetResource.EVIDENCE_ACCESS: 1}
            quota = dict(spent)
            sources: tuple[tuple[ObservationRecord, RawOutputRef], ...] = ()
            capacity = 0
            details: dict[str, JsonValue] = {}
            if op in _TEXT_OPERATIONS:
                sources = self._sources(action)
            stamp = None if automatic else self._query_stamp(action, sources)
            duplicate = self._reused_query(key, stamp)
            if duplicate is not None:
                details.update(duplicate)
                sources = ()
            visible_range = None
            bounds = None
            gaps = []
            whole_capture = (
                isinstance(inner, ReadEvidenceAction) and inner.byte_range is None and inner.line is None
            )
            capacity_limit = self.raw_turn_capacity() if raw_capacity is None else raw_capacity
            if not whole_capture:
                capacity_limit = min(MAX_WINDOW_BYTES, capacity_limit)
            if sources:
                source, ref = sources[index]
                requested_source = source, ref
                if isinstance(inner, ReadEvidenceAction):
                    bounds = inner.byte_range
                    if whole_capture:
                        if not ref.captured_bytes:
                            raise ContractViolation("EVIDENCE_ARCHIVE_STREAM_EMPTY")
                        bounds = (0, ref.captured_bytes)
                if bounds and (
                    not 0 <= bounds[0] < bounds[1] <= ref.captured_bytes
                    or (not whole_capture and bounds[1] - bounds[0] > MAX_WINDOW_BYTES)
                ):
                    raise ContractViolation("RAW_OUTPUT_INVALID_RANGE")
                if bounds and not automatic:
                    visible_range = self._range_feedback(
                        source, ref, bounds, current=True, verify_archive=True,
                    )
                    gaps = visible_range["missing_ranges"]
                    if not gaps:
                        details.update(
                            visible_range, status="ALREADY_IN_CONTEXT", restored=False,
                            meaning=(
                                "The authorized range is already visible. No archive window was restored. "
                                "Use the current references; repeat only if authorized coverage becomes missing."
                            ),
                        )
                        sources = ()
            if sources:
                _, ref = sources[index]
                current_digests = tuple(item.digest for _, item in sources)
                if digests and current_digests != digests:
                    raise ContractViolation("EVIDENCE_CURSOR_SOURCE_CHANGED")
                if ref.captured_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
                    raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                if ref.captured_bytes:
                    quota[BudgetResource.ARCHIVE_SCAN_BYTES] = ref.captured_bytes
                first_delivery = self.available(BudgetResource.MODEL_RAW_BYTES)
                unconfirmed = 0
                if bounds:
                    epoch, epochs = self._epoch_snapshot(source)
                    probe = Receipt(
                        self.case().case_id, source.observation_id, ref.stream,
                        bounds[0], bounds[1], ref.digest, "",
                        ref, epoch, epochs, self.case().task.revision,
                    )
                    unconfirmed = self._new_coverage_bytes(probe)
                capacity = (
                    capacity_limit if bounds and (
                        unconfirmed == 0 or whole_capture and unconfirmed < bounds[1] - bounds[0]
                    )
                    else min(capacity_limit, first_delivery)
                )
                if not capacity:
                    raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
            self.budget.reserve(call, quota)
            try:
                if sources:
                    def account(count: int) -> None:
                        if count:
                            spent[BudgetResource.ARCHIVE_SCAN_BYTES] = count

                    if whole_capture:
                        capture = self.store.raw_outputs(source.case_id).read_capture(
                            ref.digest, ref.captured_bytes, account=account,
                        )
                        windows = []
                        remaining = capacity
                        for left, right in gaps if visible_range is not None else [bounds]:
                            while left < right and remaining:
                                end = min(right, left + min(MAX_WINDOW_BYTES, remaining))
                                if end < right:
                                    while end > left and capture[end] & 0xC0 == 0x80:
                                        end -= 1
                                if end == left:
                                    break
                                piece, used = self._window(
                                    source, ref,
                                    RawOutputWindow(left, capture[left:end], ref.captured_bytes),
                                    remaining,
                                )
                                if used:
                                    windows.append(piece)
                                remaining -= used
                                left = end
                        details.update(windows=windows, verified_bytes=ref.captured_bytes)
                    elif gaps and visible_range["visible_ranges"]:
                        original = self.store.read_raw_output(
                            self.case(), source.observation_id, ref.stream,
                            byte_range=(gaps[0][0], gaps[-1][1]), account=account,
                        )
                        windows = []
                        remaining = capacity
                        for left, right in gaps:
                            data = original.data[left-original.start_byte:right-original.start_byte]
                            piece, used = self._window(
                                source, ref, RawOutputWindow(left, data, ref.captured_bytes), remaining,
                            )
                            if used:
                                windows.append(piece)
                            remaining -= used
                            if not remaining:
                                break
                        details.update(windows=windows, verified_bytes=ref.captured_bytes)
                    else:
                        window_result, _ = self._read(
                            action, key, sources, index, offset, capacity, account,
                        )
                        details.update(window_result)
                elif isinstance(inner, QueryTopologyAction) and duplicate is None:
                    details = self._topology(inner, key, offset)
                elif isinstance(inner, RecallEvidenceAction):
                    details = self._recall_page(inner, key, offset)
                if bounds is None and isinstance(inner, ReadEvidenceAction) and details.get("windows"):
                    [window] = details["windows"]
                    source, ref = sources[index]
                    bounds = window["start_byte"], window["end_byte"]
                    visible_range = self._range_feedback(source, ref, bounds, current=True)
                    if not visible_range["missing_ranges"] and bounds[0] < bounds[1]:
                        details.pop("windows")
                        self._pending.clear()
                        details["status"] = "ALREADY_IN_CONTEXT"
                if bounds:
                    historical, unread = self._receipt_coverage(source, ref, bounds)
                    if visible_range is not None:
                        details.update(visible_range)
                    details.update(
                        observation_id=source.observation_id, stream=ref.stream,
                        requested_range=list(bounds), captured_bytes=ref.captured_bytes,
                        previously_delivered_ranges=self.merge_ranges([
                            (left, right) for left, right, _ in historical
                        ]),
                        not_yet_confirmed_ranges=[list(gap) for gap in unread],
                        new_confirmed_coverage_bytes=0,
                        next_delivery=(
                            "PENDING_REQUEST_CONFIRMATION" if self._pending else "NO_NEW_WINDOW_SCHEDULED"
                        ),
                    )
                    staged = [(row["start_byte"], row["end_byte"], "")
                              for row in details.get("windows", [])]
                    current = self._receipt_coverage(source, ref, bounds, current=True)[0]
                    if missing := self._range_gaps(bounds, current + staged):
                        details.update(status="PARTIAL", code="RAW_RANGE_INCOMPLETE",
                                       undelivered_ranges=[list(gap) for gap in missing])
            finally:
                self.budget.commit(call, spent)

            if (stamp is not None and duplicate is None and details.get("status", "OK") == "OK"
                    and details.get("next_cursor") is None
                    and not any(row.get("omitted_sources") or row.get("omitted_conflicts")
                                or row.get("omitted_compositions") for row in details.get("edges", ()))
                    and (isinstance(inner, QueryTopologyAction) or details.get("matches") == []
                         or details.get("windows")
                         and all(window.get("receipt_id") for window in details["windows"]))):
                metadata = {name: value for name, value in details.items()
                            if name not in {"windows", "verified_bytes"}}
                metadata["operation"] = op
                metadata["query_ranges"] = [(receipt.source, receipt.start, receipt.end)
                                            for receipt in self._pending.values()]
                self._query_results[key] = stamp, metadata, None
                details["query_ref"] = key
            event: dict[str, JsonValue] = {
                "operation": op, "status": details.get("status", "OK"), "actor": self.actor, "action_id": call,
                "usage": {key.value: value for key, value in spent.items()},
                "windows": [r.audit(identity) for identity, r in self._pending.items()],
                "observation_ids": [observation_id] if observation_id else list(getattr(inner, "observation_ids", ())),
                "span_id": None, "case_revision": self.case().revision,
                "relation_ref": getattr(inner, "relation_ref", None),
                **({"backend_executed": duplicate is None, "parameters_sha256": key}
                   if isinstance(inner, (SearchEvidenceAction, QueryTopologyAction)) else {}),
                **({"material_refs": details["material_refs"], "new_coverage": False}
                   if details.get("status") == "REUSED" else {}),
                **({"backend_executed": False, "new_coverage": False, "parameters_sha256": key}
                   if op == "restore" and details.get("status") == "ALREADY_IN_CONTEXT" else {}),
            }

            if "path_result" in details:
                path = PathResult.model_validate(details["path_result"])
                path_relation_refs: list[JsonValue] = list(dict.fromkeys((
                    *(ref for chain in path.paths for hop in chain.hops for ref in hop.edge_refs),
                    *(ref for segment in path.related_route_segments for ref in (
                        segment.after_report_ref, *segment.ingress_binding_refs,
                        segment.candidate.report_ref, *segment.candidate.binding_refs,
                    )),
                )))
                path_gaps: list[JsonValue] = [gap.reason for gap in path.gaps]
                event.update(
                    structural_completeness=path.completeness,
                    path_states_examined=path.states_examined,
                    path_relation_refs=path_relation_refs,
                    path_gaps=path_gaps,
                )
            if isinstance(inner, SearchEvidenceAction):
                event.update(
                    scanned_range=details["scanned_range"],
                    query_sha256=sha256(inner.query.encode()).hexdigest(),
                )

            def commit(tx: DomainTransaction) -> None:
                self.persist_budget(tx)

            event.update(binding)
            self.trace.append(event_kind, event, commit=commit)
        except _ACCESS_ERRORS as exc:
            self.discard_feedback()
            code = _access_code(exc)
            self._feedback = {
                "operation": op, "status": "REJECTED", "code": code,
                "stage": (
                    "RESOURCE" if isinstance(exc, BudgetExceeded) or code == "EVIDENCE_ACCESS_DEADLINE"
                    else "EVIDENCE_EXECUTION" if code in {
                        "RAW_OUTPUT_READ_FAILED", "RAW_OUTPUT_DIGEST_MISMATCH",
                        "RAW_OUTPUT_UNSAFE_DIRECTORY", "RAW_OUTPUT_UNSAFE_FILE",
                    } else "EVIDENCE_ADMISSION"
                ),
                "committed": False,
                "remaining": self.remaining(),
                **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            }
            if code == "EVIDENCE_NOT_FOUND":
                self._last_missing_ref = (self.case().case_id, key)
                self._feedback["next_step"] = (
                    "Use a capture_ref from the workbench catalog. "
                    "Search archived text or restore a Host-folded window with look."
                )
            if code == "RAW_OUTPUT_INVALID_RANGE" and bounds is not None:
                self._feedback["archive_range"] = {
                    "observation_id": source.observation_id, "stream": ref.stream,
                    "captured_bytes": ref.captured_bytes, "available_range": [0, ref.captured_bytes],
                    "max_window_bytes": MAX_WINDOW_BYTES,
                }
            if code in {"RAW_CAPTURE_OUTSIDE_ASSIGNMENT", "PEER_VIEW_PROJECTION_UNAVAILABLE",
                        "LOC_RIB_PROJECTION_UNAVAILABLE",
                        "PEER_VIEW_PROJECTION_TOO_LARGE"}:
                self._feedback["next_step"] = (
                    "Choose an allowed read whose physical capture matches the assignment. "
                    "Repeating the same query or changing archive coordinates "
                    "does not authorize broader raw output."
                )
            elif code == "OBSERVATION_OUTSIDE_ASSIGNMENT":
                self._feedback["next_step"] = (
                    "Use an authorized observation from the assignment context. For other devices or "
                    "selectors, request a separate grant from the parent."
                )
            event = {
                **{k: v for k, v in self._feedback.items() if k != "invalid_refs"},
                "actor": self.actor, "action_id": call,
                "parameters_sha256": key,
                # Identifiers are model-supplied strings, so fingerprint them rather
                # than logging arbitrary text or exposing rejected observations.
                "observation_id_sha256": [
                    sha256(identity.encode()).hexdigest()
                    for identity in ((observation_id,) if observation_id else getattr(inner, "observation_ids", ()))
                ],
                "usage": {
                    key.value: value for key, value in self.budget.completed.get(call, {}).items()
                },
            }
            self.trace.append(event_kind, {**event, **binding}, commit=self.persist_budget)
            return False

        self._feedback_origin = self.case().case_id, action, key, offset
        if requested_source is not None:
            row, self._feedback_raw_ref = requested_source
            self._feedback_epoch = self._epoch_snapshot(row)
        self._feedback = {
            "operation": op, "status": "OK", **details, "remaining": self.remaining(),
        }
        reused = details.get("status") in {"REUSED", "ALREADY_IN_CONTEXT", "REUSED_QUERY"}
        progress = op != "recall" and not reused and self._progress(op, key, offset, index, details)
        if op in {"query_topology", "restore", "search"}:
            self._feedback["new_knowledge"] = progress
        if op == "query_topology" and not progress and not reused:
            path = details.get("path_result")
            if details.get("gap") == "NO_MATCH_IN_VISIBLE_KNOWLEDGE" or (
                path and not any(path.get(field) for field in (
                    "paths", "route_candidates", "related_route_segments",
                ))
            ):
                self._feedback["meaning"] = (
                    "The requested structure is still unknown in the available topology."
                )
            elif not isinstance(inner, QueryTopologyAction) or inner.mode != "LIST_COMMANDS":
                self._feedback["meaning"] = "This query added no new topology. Use the returned structure where applicable."
        return progress

    def topology_progress(self, details: dict, *, confirm: bool = False) -> bool:
        """Count new structural content, independently of which selector returned it."""
        if details.get("status", "OK") != "OK":
            return False
        rows = [
            *details.get("devices", ()), *details.get("edges", ()), *details.get("nodes", ()),
            *details.get("references", ()),
        ]
        if node := details.get("node"):
            rows.append(node)
        keys = {
            ("topology_entity", row["id"], dumps({name: (
                row[name]
            ) for name in (
                "object", "source_object", "target_object", "relation_type", "open_semantics", "attributes",
                "conflicting_relation_refs", "compositions", "resolution", "reported_target",
            ) if name in row}, sort_keys=True))
            for row in rows
        }
        if path := details.get("path_result"):
            related = path.get("related_route_segments", ())
            keys.update((
                "route_candidate", row["report_ref"], row["resolution"],
                dumps(row.get("resolved_endpoint"), sort_keys=True),
            ) for row in (
                *path.get("route_candidates", ()), *(segment["candidate"] for segment in related),
            ))
            keys.update((
                "related_route_segment", segment["after_report_ref"], segment["candidate"]["report_ref"],
                dumps(segment["ingress_endpoint"], sort_keys=True), segment["continuity"],
            ) for segment in related)
        if path and path.get("paths"):
            result = PathResult.model_validate(path)
            keys.add(("topology_path", result.completeness, tuple(
                (chain.completeness, chain.joint_applicability, tuple(
                    (hop.start.model_dump_json(), hop.end.model_dump_json() if hop.end else "",
                     hop.prefix_list, hop.origin, hop.corroborated)
                    for hop in chain.hops
                )) for chain in result.paths
            ), tuple((gap.reason, gap.frontier.model_dump_json()) for gap in result.gaps)))
        new = bool(keys - self._presented)
        if confirm:
            self._presented.update(keys)
        return new

    def _progress(
        self, op: str, key: str, offset: int, index: int, details: dict[str, JsonValue],
    ) -> bool:
        if (row := self._projected_feedback(details)) is not None:
            return (
                "route_projection", self.case().task.revision, row["evidence_id"],
            ) not in self._presented
        if op == "search" and not self._pending:
            return False
        if op == "query_topology":
            return self.topology_progress(details)
        if op in {"restore", "search"} and "windows" in details:
            return any(
                self._new_coverage_bytes(self._pending[window["receipt_id"]]) > 0
                for window in details["windows"]
                if window["receipt_id"] in self._pending and _substantive_text(window["text"])
            )
        marker = (op, self.case().task.revision, key, offset, index)
        novel = marker not in self._presented
        self._presented.add(marker)
        return novel

    def _sources(
        self, action: EvidenceAction,
    ) -> tuple[tuple[ObservationRecord, RawOutputRef], ...]:
        inner = action.root
        assert isinstance(inner, (ReadEvidenceAction, SearchEvidenceAction))
        sources = tuple(self._select_stream(oid, inner.stream) for oid in inner.observation_ids)
        if inner.stream is None and any(raw.stream != "stdout" for _, raw in sources):
            raise ContractViolation("EVIDENCE_STREAM_REQUIRED")
        return sources

    def _select_stream(
        self, observation_id: str, stream: OutputStream | None,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        if stream is not None:
            return self._raw_ref(observation_id, stream)
        with self.store.transaction(write=False) as tx:
            row = tx.observation(self.case().case_id, observation_id)
        if row is None or not self._admits(row):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        permitted = []
        for raw in row.raw_output_refs:
            if not raw.captured_bytes:
                continue
            try:
                permitted.append(self._raw_ref(observation_id, raw.stream))
            except PermissionDenied:
                continue
        if len(permitted) > 1:
            raise ContractViolation("EVIDENCE_STREAM_AMBIGUOUS")
        if permitted:
            if permitted[0][1].stream != "stdout":
                raise ContractViolation("EVIDENCE_STREAM_REQUIRED")
            return permitted[0]
        return self._raw_ref(observation_id, "stdout")

    @staticmethod
    def _restore_near_match(obs: str, stream: OutputStream, line: int) -> dict:
        return {"operation": "restore", "observation_ids": [obs], "stream": stream,
                "line": line, "before": 1, "after": 1}

    def _read(
        self, action: EvidenceAction, key: str,
        sources: tuple[tuple[ObservationRecord, RawOutputRef], ...],
        index: int, offset: int, capacity: int, account: Callable[[int], None],
    ) -> tuple[dict[str, JsonValue], int]:
        row, ref = sources[index]
        inner = action.root
        def read(**kwargs):
            return self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream, account=account, **kwargs,
            )

        if isinstance(inner, SearchEvidenceAction):
            needle = inner.query.encode()
            start, end = inner.byte_range or (0, ref.captured_bytes)
            start = offset if inner.cursor and offset else start
            locate = self.actor.startswith("diagnosis.general:")
            archive = self.store.raw_outputs(row.case_id) if locate else None
            before = archive.archive_stamp(ref.digest, ref.captured_bytes) if archive else None
            page = self.store.search_raw_output(
                self.case(), row.observation_id, ref.stream, needle, start, end, account=account,
            )
            text_bytes = 0
            windows: list[JsonValue] = []
            omitted = []
            for match, window in page.windows:
                result, used = self._window(row, ref, window, capacity - text_bytes)
                result.update(match_start=match, match_end=match + len(needle))
                if used:
                    windows.append(result)
                if result["end_byte"] < window.start_byte + len(window.data):
                    omitted.append([result["end_byte"], window.start_byte + len(window.data)])
                text_bytes += used
            cursor = None
            locations = []
            if archive is not None and before is not None and page.windows:
                if archive.archive_stamp(ref.digest, ref.captured_bytes) != before:
                    raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
                locations = [{
                    "match_range": [match, match + len(needle)],
                    "restore": self._restore_near_match(row.observation_id, ref.stream, line),
                } for (match, _), line in zip(page.windows, page.match_lines, strict=True)]
                self._verified_archive_stamps[row.observation_id, ref.stream, ref.digest] = before
            digests = tuple(item.digest for _, item in sources)
            if page.next_offset is not None:
                cursor = self._cursor(key, index, page.next_offset, digests)
            elif index + 1 < len(sources):
                cursor = self._cursor(key, index + 1, 0, digests)
            return {
                "query": inner.query, "matching": "literal",
                "observation_id": row.observation_id, "stream": ref.stream,
                "windows": windows, "next_cursor": cursor, "truncated": ref.truncated,
                "scanned_range": [start, page.scanned_until], "verified_bytes": ref.captured_bytes,
                "meaning": (
                    "Literal matches in the reported archive range only." if page.windows else
                    "No matching text was found in the reported range. This does not exclude "
                    "semantically applicable rules, prefixes, defaults, or configuration."
                ),
                **({
                    "match_locations": locations, "blob_digest": ref.digest,
                    "locator_semantics": "Verified literal locations, not raw delivery or citation.",
                } if locations else {}),
                **({"matches": []} if not page.windows else {}),
                **({"status": "PARTIAL", "code": "RAW_RANGE_INCOMPLETE",
                    "undelivered_ranges": omitted} if omitted else {}),
            }, text_bytes

        assert isinstance(inner, ReadEvidenceAction)
        if inner.line is None:
            bounds = inner.byte_range or (0, min(ref.captured_bytes, capacity))
            if not ref.captured_bytes:
                raise ContractViolation("EVIDENCE_ARCHIVE_STREAM_EMPTY")
            window = read(byte_range=bounds)
        elif inner.byte_range:
            window = read(byte_range=inner.byte_range)
        else:
            window = read(line=inner.line, before=inner.before, after=inner.after)
        result, used = self._window(row, ref, window, capacity)
        details = {"windows": [result], "span_id": None, "verified_bytes": ref.captured_bytes}
        end = window.start_byte + len(window.data)
        if inner.byte_range:
            end = inner.byte_range[1]
        if result["end_byte"] < end:
            details.update(status="PARTIAL", code="RAW_RANGE_INCOMPLETE",
                           undelivered_ranges=[[result["end_byte"], end]])
        return details, used


def _substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)


def _access_code(exc: Exception) -> str:
    # Only fixed/typed reason codes leave the Host. Never echo output or search terms.
    if isinstance(exc, ReferenceIssue):
        return exc.code
    reason = str(exc)
    if reason.isascii() and reason.replace("_", "").isalnum() and len(reason) <= 96:
        return reason
    if isinstance(exc, PermissionDenied):
        return "EVIDENCE_ACCESS_DENIED"
    if isinstance(exc, BudgetExceeded):
        return "EVIDENCE_ACCESS_BUDGET"
    return "EVIDENCE_ACCESS_REJECTED"
