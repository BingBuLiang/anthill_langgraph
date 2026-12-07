"""Bounded, shared access to committed Case material for one Agent invocation."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from re import fullmatch
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import ReferenceIssue, require_reference, resolve_evidence, present_topology_versions
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, ObservationStatus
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
    GetCognitionGraphAction,
    InspectMaterialAction,
    QueryTopologyAction,
    ReadEvidenceAction,
    SearchEvidenceAction,
    SelectStructureAction,
)
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.paths import PathQuery, PathResult
from anthill.contracts.relations import RELATION_SPECS
from anthill.evidence.observations import observation_version_scope
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES, RawOutputWindow
from anthill.network.topology_query import TopologySelection, object_within_devices
from anthill.network.route_projection import (
    LOC_RIB_PROJECTION_VERSION,
    PEER_PROJECTION_VERSION,
    ROUTE_PROJECTION_VERSIONS,
    project_loc_rib_route,
    project_peer_route,
)

from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: 64,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    BudgetResource.MODEL_RAW_BYTES: 128 * 1024,
}
ROLE_RAW_TURN_BYTES = {"scoping": 8192, "general": 16384, "verifier": 12288}

_TEXT_OPERATIONS = {"search", "read", "select_structure"}
_ACCESS_ERRORS = (BudgetExceeded, PermissionDenied, ContractViolation, UnsupportedCapability)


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
        structured = False
        if ref.startswith("ev:"):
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
        availability: Callable[[BudgetResource], int] | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
        cognition_graph: Callable[[tuple[str, ...]], dict | None] | None = None,
        publish_evidence: Callable[[EvidenceRecord], None] | None = None,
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
        self.cognition_graph = cognition_graph
        self.path_query = path_query
        self.publish_evidence = publish_evidence
        self.topology_devices: Callable[[], frozenset[str]] | None = None
        self.permits_observation = permits_observation
        self.permits_raw = permits_raw
        self.raw_turn_bytes = raw_turn_bytes
        self.available = availability or budget.available
        self.observation_is_fresh = observation_is_fresh
        self._substantive_receipts: set[str] = set()
        self._working_set: dict[str, tuple[int, int]] = {}
        self._working_plan: dict[str, tuple[Receipt, int, int]] = {}
        self._access_sequence = 0
        self._working_set_omissions: list[dict] = []
        self._visible_receipts: tuple[str, ...] = ()
        self._unavailable_windows: set[tuple[object, ...]] = set()
        self._retained_deliveries: dict[str, bool] = {}
        self.used_spans: set[str] = set()
        self.receipts: dict[str, Receipt] = {}
        self._pending: dict[str, Receipt] = {}
        self._staged_spans: dict[str, EvidenceSpan] = {}
        self._cursors: dict[str, tuple[str, int, int, tuple[str, ...]]] = {}
        self._presented: set[tuple[object, ...]] = set()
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

    def archived_stdout_hint(
        self, observation_id: str, *, include_incomplete: bool = False,
    ) -> dict[str, JsonValue] | None:
        """Describe a reusable stream through the same authorization as a window read."""
        if not self.allow_text:
            return None
        try:
            row, ref = self._raw_ref(observation_id, "stdout")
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
            "INSPECT_EVIDENCE to retrieve the needed archive range and cite its receipt."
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
            scan_limit=self.budget.limits.get(BudgetResource.ARCHIVE_SCAN_BYTES, MAX_CAPTURE_BYTES),
            permits_observation=self.permits_observation, permits_raw=self.permits_raw,
            observation_is_fresh=self.observation_is_fresh,
        )

    def confirmed_topology_fact(self, evidence_id: str, fact: object) -> bool:
        """Check the complete structured fact actually received through inspect_evidence."""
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
            if cost > self.available(key):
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
        if self.available(BudgetResource.EVIDENCE_ACCESS) < 1:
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
        return min(self.raw_turn_bytes, self.available(BudgetResource.MODEL_RAW_BYTES))

    def _active_window(self, identity: str) -> dict:
        receipt = self.receipts[identity]
        spent: dict[BudgetResource, int] = {}
        reason = None
        try:
            row, ref = self._current_receipt_source(receipt)
            data = self._scan_receipt(receipt, spent)
            return {
                **receipt.audit(identity), "text": data.decode(), "device": row.device,
                "operation": row.operation, "captured_bytes": ref.captured_bytes,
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
    ) -> list[dict]:
        """Select one request's locators and remove inline text from tool results."""
        self._working_plan = {}
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        capacity = self.raw_turn_capacity()
        byte_limit = ("MODEL_RAW_BYTES_EXHAUSTED"
                      if capacity < self.raw_turn_bytes else "WORKING_SET_CAPACITY")
        candidates = []
        requested = []
        active = self._working_set if not terminal else {}
        materialized: dict[str, dict] = {}

        def active_window(identity: str) -> dict:
            if identity not in materialized:
                materialized[identity] = self._active_window(identity)
            return materialized[identity]

        original_windows = [(feedback, feedback.pop("windows", [])) for feedback in feedbacks]
        for feedback, original in original_windows:
            demand = list(original)
            source = feedback.pop("_projection_source", "ACCESS")
            if not terminal and feedback.get("requested_range"):
                bounds = tuple(feedback["requested_range"])
                for identity in self._visible_receipts:
                    prior = self.receipts[identity]
                    if (prior.observation_id, prior.stream) != (
                        feedback.get("observation_id"), feedback.get("stream"),
                    ) or not prior.start < bounds[1] or not bounds[0] < prior.end:
                        continue
                    try:
                        piece = self._working_piece(
                            active_window(identity), max(prior.start, bounds[0]), min(prior.end, bounds[1]),
                        )
                    except _ACCESS_ERRORS:
                        continue
                    if piece is not None:
                        demand.append(piece)
            projection = self.projection_bytes(feedback)
            if projection:
                if projection <= capacity and fits([]):
                    capacity -= projection
                else:
                    operation = feedback.get("operation")
                    feedback.clear()
                    feedback.update(operation=operation, status="REJECTED",
                                    code=byte_limit if projection > capacity else "MODEL_INPUT_CAPACITY")
            requests = []
            for window in demand:
                try:
                    receipt = self._window_receipt(window)
                except _ACCESS_ERRORS as exc:
                    feedback.update(status="REJECTED", code=_access_code(exc))
                    continue
                kind = window.get("projection_source", source)
                historical = self._historical_ranges(receipt)
                gaps = self._range_gaps((receipt.start, receipt.end), historical)
                if terminal and not gaps:
                    continue
                if terminal or kind == "HANDOFF":
                    for left, right in gaps:
                        if (piece := self._working_piece(window, left, right)) is not None:
                            candidates.append((1 if kind == "HANDOFF" else 2, len(candidates), receipt,
                                               {**piece, "projection_source": kind}))
                    if terminal:
                        requests.append(receipt)
                        continue
                priority = 0 if kind == "TOOL_RESULT" else 2
                candidates.append((priority, len(candidates), receipt,
                                   {**window, "projection_source": kind}))
                requests.append(receipt)
            requested.append((feedback, requests, feedback.copy()))

        # Historical order is LRU. Display order is derived separately from old membership.
        for identity, (_, order) in sorted(active.items(), key=lambda item: (-item[1][0], item[1][1])):
            receipt = self.receipts[identity]
            candidates.append((3, order, receipt, identity))

        confirmed_locators = {receipt.locator: (identity, receipt.slice_digest)
                              for identity, receipt in self.receipts.items()}
        selected: list[tuple[int, int, dict]] = []
        coverage: dict[tuple, list[tuple[int, int, str]]] = {}
        selection_order = []
        omitted = []
        for priority, index, receipt, candidate in sorted(
            candidates, key=lambda item: (item[0], 0 if item[0] == 3 else item[1]),
        ):
            ranges = coverage.setdefault(receipt.source, [])
            bounds = ((receipt.start, receipt.end) if isinstance(candidate, str)
                      else (candidate["start_byte"], candidate["end_byte"]))
            for left, right in self._range_gaps(bounds, ranges):
                selected_end = right
                if right - left > capacity:
                    prefix = left + capacity if priority == 0 else left
                    if prefix > left and isinstance(candidate, dict) and not candidate.get("text_lossy"):
                        data = candidate["text"].encode()
                        offset = candidate["start_byte"]
                        while prefix > left and data[prefix - offset] & 0xC0 == 0x80:
                            prefix -= 1
                    else:
                        prefix = left
                    selected_end = prefix
                    omitted.append({**receipt.audit(""), "start_byte": selected_end, "end_byte": right,
                                    "code": byte_limit})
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
                    continue
                size = len(piece["text"].encode())
                if size > capacity:
                    omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                    "code": byte_limit})
                    continue
                overlaps = [
                    (access, order) for identity, (access, order) in active.items()
                    if (old := self.receipts[identity]).source == receipt.source
                    and old.start < right and left < old.end
                ]
                display = min((order for _, order in overlaps), default=len(active) + index)
                touched = (self._access_sequence + 1 if priority < 3 else
                           active[candidate][0])
                prior = confirmed_locators.get((*receipt.source, left, right))
                if piece.get("receipt_id") and receipt.stream == "stdout" and _substantive_text(piece["text"]):
                    position = replace(receipt, start=left, end=right, slice_digest=piece["slice_digest"])
                    piece = {**piece, "capture_ref": receipt.observation_id,
                             **self._window_evidence_ref(position)}
                if prior is not None and prior[1] == piece["slice_digest"] and piece["receipt_id"]:
                    piece = {**piece, "receipt_id": prior[0]}
                entry = display, left, piece
                trial = sorted([*selected, entry], key=lambda item: item[:2])
                if not fits([item[2] for item in trial]):
                    omitted.append({**receipt.audit(""), "start_byte": left, "end_byte": right,
                                    "code": "MODEL_INPUT_CAPACITY"})
                    continue
                if identity := piece["receipt_id"]:
                    if receipt.stream == "stdout" and _substantive_text(piece["text"]):
                        piece["source_ref"] = f"receipt:{identity}"
                    self._working_plan[identity] = (
                        replace(receipt, start=left, end=right, slice_digest=piece["slice_digest"]),
                        touched, display,
                    )
                selected = trial
                selection_order.append((receipt.source, piece))
                ranges.append((left, right, piece.get("receipt_id") or ""))
                capacity -= size

        self._annotate_window_delivery(requested, coverage, omitted, terminal=terminal)
        while selected and not fits([entry[2] for entry in selected]):
            source, removed = selection_order.pop()
            selected = [entry for entry in selected if entry[2] is not removed]
            coverage[source].remove((removed["start_byte"], removed["end_byte"], removed["receipt_id"] or ""))
            self._working_plan.pop(removed["receipt_id"], None)
            omitted.append({**{key: removed[key] for key in (
                "observation_id", "stream", "blob_digest", "start_byte", "end_byte",
            )}, "code": "MODEL_INPUT_CAPACITY"})
            self._annotate_window_delivery(requested, coverage, omitted, terminal=terminal)

        self._working_set_omissions = omitted
        return [entry[2] for entry in selected]

    def _annotate_window_delivery(
        self, requested: list[tuple[dict, list[Receipt], dict]],
        coverage: dict[tuple, list[tuple[int, int, str]]],
        omissions: list[dict], *, terminal: bool,
    ) -> None:
        for feedback, receipts, original_feedback in requested:
            feedback.clear()
            feedback.update(original_feedback)
            if not receipts:
                if feedback.get("status") == "ALREADY_IN_CONTEXT" and not terminal:
                    feedback.update(delivery_code="EVIDENCE_WORKING_SET_UNAVAILABLE",
                                    ranges_in_this_request=[], undelivered_ranges=[feedback["requested_range"]])
                elif terminal and feedback.get("requested_range"):
                    feedback.update(status="OMITTED", code="TERMINAL_NO_NEW_COVERAGE")
                continue
            visible = []
            missing = []
            refs = []
            for receipt in receipts:
                ranges = coverage[receipt.source]
                visible.extend((max(left, receipt.start), min(right, receipt.end))
                               for left, right, _ in ranges
                               if left < receipt.end and receipt.start < right)
                refs.extend("receipt:" + ref for left, right, ref in ranges
                            if ref and left < receipt.end and receipt.start < right)
                missing.extend(self._range_gaps((receipt.start, receipt.end), ranges))
            if (bounds := feedback.get("requested_range")) and len({r.source for r in receipts}) == 1:
                missing = self._range_gaps(tuple(bounds), coverage[receipts[0].source])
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
                    "unread": [list(gap) for gap in self._range_gaps(archive, historical + actual)],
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
                if feedback.get("status") == "ALREADY_IN_CONTEXT":
                    feedback["delivery_code"] = reason
                else:
                    feedback.update(status="PARTIAL" if visible else "REJECTED", code=reason)
            else:
                feedback.pop("undelivered_ranges", None)
                if feedback.get("code") == "RAW_RANGE_INCOMPLETE":
                    feedback.update(status="OK")
                    feedback.pop("code")

    def _historical_ranges(self, receipt: Receipt) -> list[tuple[int, int, str]]:
        return [(other.start, other.end, identity) for identity, other in self.receipts.items()
                if other.source == receipt.source]

    def fold_committed_windows(self, refs: Collection[str]) -> None:
        """Stop carrying cited excerpts after a commit. Keep their delivery and locators."""
        for ref in refs:
            if ref.startswith("receipt:"):
                self._working_set.pop(ref.removeprefix("receipt:"), None)
            elif ref.startswith("span:"):
                for identity in tuple(self._working_set):
                    if self._window_evidence_ref(self.receipts[identity]).get("evidence_ref") == ref:
                        self._working_set.pop(identity, None)

    def release_working_set(self) -> None:
        self._working_set.clear()
        self._working_plan.clear()
        self._visible_receipts = ()

    def dispatch_working_set(
        self, invocation: str, windows: list[dict], *, feedbacks: Collection[dict] = (),
    ) -> None:
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        raw_bytes = self.raw_bytes({"windows": windows})
        charged = raw_bytes + sum(self.projection_bytes(row) for row in feedbacks)
        if not charged:
            return
        if charged > self.raw_turn_capacity():
            raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
        coverage: dict[tuple, list[tuple[int, int, str]]] = {}
        reprojected = 0
        for window in windows:
            receipt = self._window_receipt(window)
            if window["receipt_id"] and self._working_plan.get(window["receipt_id"], (None,))[0] != receipt:
                raise ContractViolation("EVIDENCE_WORKING_SET_CHANGED")
            ranges = coverage.setdefault(receipt.source, [])
            if any(left < receipt.end and receipt.start < right for left, right, _ in ranges):
                raise ContractViolation("DUPLICATE_MODEL_WINDOW")
            ranges.append((receipt.start, receipt.end, ""))
            if not window.get("text_lossy"):
                historical = self._historical_ranges(receipt)
                reprojected += receipt.end - receipt.start - sum(
                    right - left for left, right in self._range_gaps((receipt.start, receipt.end), historical)
                )
        quota = {BudgetResource.MODEL_RAW_BYTES: charged}
        call = f"{self.actor}:{invocation}:raw"
        self.budget.reserve(call, quota)
        self.budget.commit(call, quota)
        self.trace.append("evidence_working_set_dispatched", {
            "actor": self.actor, "invocation": invocation, "raw_bytes": raw_bytes,
            "charged_bytes": charged, "reprojected_bytes": reprojected,
            "unconfirmed_at_dispatch_bytes": raw_bytes - reprojected,
            "windows": [
                {**{key: window.get(key) for key in (
                    "receipt_id", "observation_id", "stream", "start_byte", "end_byte",
                    "blob_digest", "slice_digest",
                )}, **{key: window[key] for key in ("tool_call_id", "query_invocation") if key in window},
                 "source": window.get("projection_source", "ACCESS")}
                for window in windows
            ],
            "omitted_windows": self._working_set_omissions,
            "remaining": self.remaining(),
        }, commit=self.persist_budget)

    def planned_new_handoff(self, windows: list[dict]) -> bool:
        """Check the receiver's selected, unconfirmed portion of the final request."""
        return any(
            window.get("projection_source") == "HANDOFF"
            and (plan := self._working_plan.get(window.get("receipt_id"))) is not None
            and plan[0].epoch_match == "MATCH" and _substantive_text(window["text"])
            and self._new_coverage_bytes(plan[0]) > 0
            for window in windows
        )

    def confirm_working_set(
        self, invocation: str, windows: list[dict], *, fold_idle: bool = False,
        idle_turns: int = 1,
    ) -> tuple[str, ...]:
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
        if windows:
            self.trace.append("evidence_working_set_confirmed", {
                "actor": self.actor, "invocation": invocation,
                "receipt_ids": list(visible), "new_confirmed_bytes": newly_confirmed,
            })
        elif self._working_set_omissions:
            self.trace.append("evidence_working_set_omitted", {
                "actor": self.actor, "invocation": invocation, "windows": self._working_set_omissions,
            })
        self._visible_receipts = tuple(visible)
        # Keep a bounded follow-up for an explicit selection. Passive replay
        # never refreshes age. Automatic handoff is an initial view.
        self._working_set = {
            identity: visible[identity] for window in windows
            if (identity := window.get("receipt_id")) in visible
            and window.get("projection_source") != "HANDOFF"
            and visible[identity][0] > self._access_sequence - idle_turns + 1
        } if fold_idle else visible
        self._working_plan.clear()
        self._access_sequence += 1
        return new_refs

    def current_range(self, row: ObservationRecord, ref: RawOutputRef, bounds: tuple[int, int]) -> dict:
        return self._range_feedback(row, ref, bounds, current=True, verify_archive=True)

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
            # The archive reader verifies the entire blob even when requesting one slice.
            identity = spans[0][2]
            spent: dict[BudgetResource, int] = {}
            try:
                self._scan_receipt(self.receipts[identity], spent)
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

    def authorize_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        """Check the actual raw windows and archive locators against live role authority."""
        _, observations, windows = self._wire_archives(payload, results)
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
                    if source is None or source.request is None or not self._admits(source):
                        raise PermissionDenied("MODEL_WIRE_OBSERVATION_UNAUTHORIZED")
                    policy.check(case.task, source.request)
                    seen.add(ref)
        for row in observations:
            for raw in row.get("raw_output_refs", ()):
                _, source = self._raw_ref(row["observation_id"], raw["stream"])
                if (source.digest, source.captured_bytes) != (raw["digest"], raw["captured_bytes"]):
                    raise ContractViolation("MODEL_WIRE_ARCHIVE_CHANGED")

    def annotate_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        """Project confirmation history against the exact selected wire windows."""
        workbench, observations, windows = self._wire_archives(payload, results)
        displayed: dict[tuple[str, str], dict] = {}
        for row in observations:
            if "observation_id" not in row:
                continue
            ref = row["observation_id"]
            streams = []
            for stream in row.get("raw_output_refs", ()):
                key = ref, stream["stream"]
                if key not in displayed:
                    try:
                        if not self.allow_text:
                            continue
                        _, archived = self._raw_ref(*key)
                    except _ACCESS_ERRORS:
                        continue
                    confirmed = self.merge_ranges([
                        (receipt.start, receipt.end) for receipt in self.receipts.values()
                        if (receipt.observation_id, receipt.stream, receipt.blob_digest)
                        == (*key, archived.digest)
                    ])
                    present = [
                        window for window in windows
                        if (window["observation_id"], window["stream"], window["blob_digest"])
                        == (*key, archived.digest) and window.get("text")
                    ]
                    complete = (
                        archived.capture_complete and not archived.truncated
                        and confirmed == [[0, archived.captured_bytes]]
                    )
                    displayed[key] = {
                        **stream, "seen": "FULL" if complete else "PARTIAL" if confirmed else "UNSEEN",
                        "visibility": "PRESENT" if present else "FOLDED",
                        "confirmed_ranges": confirmed,
                        "present_ranges": self.merge_ranges([
                            (window["start_byte"], window["end_byte"]) for window in present
                        ]),
                        "present_evidence_refs": list(dict.fromkeys(
                            window["evidence_ref"] for window in present if window.get("evidence_ref")
                        )),
                    }
                streams.append(displayed[key])
            if "raw_output_refs" in row:
                row["raw_output_refs"] = streams
        for row in workbench.get("evidence_catalog", ()):
            if row.get("content_kind") == "RAW_CAPTURE":
                stdout = displayed.get((row["observation_id"], "stdout"))
                if stdout:
                    row.update(seen=stdout["seen"], visibility=stdout["visibility"])

    def delivered_windows(self) -> list[dict[str, JsonValue]]:
        """Project bounded locators for your already delivered, reusable raw windows."""
        windows: list[dict[str, JsonValue]] = []
        for identity, receipt in reversed(self.receipts.items()):
            if self.delivered_answer_receipts(identity):
                row, source = self._raw_ref(receipt.observation_id, receipt.stream)
                windows.append({
                    "receipt_id": identity, "device": row.device, "operation": row.operation,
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
        return {key.value: self.available(key) for key in ACCESS_LIMITS}

    @property
    def rejection_code(self) -> str | None:
        feedback = self._feedback or {}
        code = feedback.get("code")
        return code if feedback.get("status") == "REJECTED" and isinstance(code, str) else None

    @property
    def exhausted_empty_search(self) -> bool:
        feedback = self._feedback or {}
        return (
            feedback.get("operation") == "search" and feedback.get("status") == "OK"
            and feedback.get("windows") == [] and feedback.get("next_cursor") is None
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

    def prepare_handoff(self, observation_id: str, end: int, *, start: int = 0):
        """Stage a receiver-owned window without replacing its active tool result."""
        staged = self.detach_feedback()
        try:
            self.execute(EvidenceAction(root=ReadEvidenceAction(
                observation_ids=(observation_id,), stream="stdout", byte_range=(start, end),
            )), automatic=True)
            return self.detach_feedback()
        finally:
            if staged is not None:
                (self._feedback, self._pending, self._feedback_origin, self._feedback_raw_ref,
                 self._feedback_epoch) = staged

    def revalidate_detached(
        self, state, invocation: str = "scoping:dispatch",
    ):
        """Recheck authorization and archive identity immediately before tool dispatch."""
        feedback, pending, origin, original_ref, original_epoch = state
        if origin is None or feedback.get("status") not in {"OK", "PARTIAL", "ALREADY_IN_CONTEXT"}:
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
                sources, _ = self._sources(origin[1])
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
        if feedback.get("status") not in {"OK", "PARTIAL"}:
            prepared = {**feedback, "remaining": self.remaining()}
            if feedback.get("status") == "ALREADY_IN_CONTEXT":
                try:
                    row, ref = self._raw_ref(feedback["observation_id"], feedback["stream"])
                    if ref != self._feedback_raw_ref or self._epoch_snapshot(row) != self._feedback_epoch:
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
            if self._feedback_raw_ref is not None:
                result = self._prepare_raw_delivery(action, feedback, invocation, quota, spent)
            elif isinstance(inner, GetCognitionGraphAction):
                result = self._reasoning(inner)
            elif isinstance(inner, InspectMaterialAction):
                if (projected := self._projected_feedback(feedback)) is not None:
                    row, observation, active = self._resolve_pool_evidence(projected["evidence_id"])
                    if not active or row.parser_version not in ROUTE_PROJECTION_VERSIONS:
                        raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
                    _, capture = self._route_source(observation.observation_id)
                    resource = BudgetResource.ARCHIVE_SCAN_BYTES
                    if capture.captured_bytes > self.available(resource):
                        raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                    self.budget.reserve(invocation + ":scan", {resource: capture.captured_bytes})
                    quota[resource] = capture.captured_bytes

                    def account_projection(count: int) -> None:
                        spent[resource] = count

                    self.store.raw_outputs(observation.case_id).read_capture(
                        capture.digest, capture.captured_bytes, account=account_projection,
                    )
                    result = self._normalized(row, observation, active)
                else:
                    result, observation_id, _ = self._inspect(inner)
                    if observation_id is not None:
                        raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            elif inner.operation == "list_observations":
                result = self._inventory(action, key, offset)
            elif isinstance(inner, QueryTopologyAction):
                result = self._topology(inner, key, offset)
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
        if spent or prepared["status"] == "REJECTED":
            self.trace.append("evidence_feedback_revalidated", {
                "actor": self.actor, "invocation": invocation,
                "operation": prepared["operation"], "status": prepared["status"],
                "code": prepared.get("code"),
                "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
            }, commit=self.persist_budget)
        return prepared

    def _reasoning(self, action: GetCognitionGraphAction) -> dict[str, JsonValue]:
        if self.cognition_graph is None:
            raise ContractViolation("COGNITION_GRAPH_UNAVAILABLE")
        graph = self.cognition_graph(action.refs)
        if graph is None or not (graph["nodes"] or graph.get("verification_reports")):
            raise ContractViolation("COGNITION_REFERENCE_NOT_AVAILABLE")
        result = {"cognition_graph": {key: graph[key] for key in ("nodes", "relations")}}
        if reports := graph.get("verification_reports"):
            result["verification_reports"] = reports
        return result

    def _prepare_raw_delivery(
        self, action: EvidenceAction, feedback: dict[str, JsonValue], invocation: str,
        quota: dict[BudgetResource, int], spent: dict[BudgetResource, int],
    ) -> dict[str, JsonValue]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        sources, span = self._sources(action)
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
            if isinstance(action.root, InspectMaterialAction) and span is not None and (
                (span.start_byte, span.end_byte) != (start, end)
                or sha256(text.encode()).hexdigest() != span.slice_digest
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_SPAN_CHANGED")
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
        if span is not None:
            result["epoch_match"] = epoch
        scan_bytes = ref.captured_bytes
        if scan_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
            raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
        resource = BudgetResource.ARCHIVE_SCAN_BYTES
        self.budget.reserve(invocation + ":scan", {resource: scan_bytes})
        quota[resource] = scan_bytes
        archive = self.store.raw_outputs(row.case_id)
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

    def delivered(self, feedback: object, invocation: str) -> tuple[str, ...]:
        """Acknowledge the matching windows in the confirmed Provider request."""
        if not isinstance(feedback, dict):
            return ()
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
            if new_coverage:
                new_refs.append(fact["evidence_id"])
        windows = feedback.get("windows")
        if feedback.get("operation") == "query_topology" and feedback.get("status") == "OK":
            self.trace.append("topology_delivered", {
                "actor": self.actor, "invocation": invocation, "case_revision": self.case().revision,
                "mode": feedback.get("mode"),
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
            (max(other.start, receipt.start), min(other.end, receipt.end))
            for identity in self._substantive_receipts
            if (other := self.receipts[identity]).source == receipt.source
            and other.start < receipt.end and receipt.start < other.end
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
            "epoch_match": self._epoch(row),
            "next_byte": end if end < ref.captured_bytes else None,
            "window_limited": len(data) < len(window.data) or len(data) == MAX_WINDOW_BYTES,
            "text_lossy": text.encode() != data,
        }, len(text.encode())

    def _inventory(
        self, action: EvidenceAction, key: str, offset: int,
    ) -> dict[str, JsonValue]:
        case = self.case()
        inner = action.root
        filters = {
            name: value for name in (
                "device", "capability", "vrf", "afi_safi", "table", "section", "stream",
                "archive_status",
            )
            if (value := getattr(inner, name, None)) is not None
        }
        if "device" in filters:
            filters["device"] = filters["device"].upper()
        with self.store.transaction(write=False) as tx:
            page = tx.observation_page(case.case_id, offset, filters)
            evidence = tuple(
                row for row in tx.evidence(case.case_id) if row.fact.get("kind") != "raw_cli"
            )[:12]
        policy = ReadPermissionPolicy.for_task(case.task)
        rows: list[JsonValue] = []
        for _, item in page[:12]:
            if item.request is None or not self._admits(item):
                continue
            try:
                policy.check(case.task, item.request)
            except (PermissionDenied, ContractViolation, UnsupportedCapability):
                continue
            rows.append(item.model_dump(mode="json", exclude={"payload"}) | {
                "capture_ref": item.observation_id,
                "epoch_match": self._epoch(item),
            })
        if self.permits_observation is not None:
            with self.store.transaction(write=False) as tx:
                evidence = tuple(
                    item for item in evidence
                    if (origin := tx.observation(case.case_id, item.observation_id)) is not None
                    and self._admits(origin)
                )
        return {
            "observations": rows,
            "span_refs": [span.span_id for span in self.spans()],
            "normalized_evidence_refs": [row.evidence_id for row in evidence],
            "next_cursor": self._cursor(key, 0, page[11][0]) if len(page) > 12 else None,
        }

    def _inspect(
        self, action: InspectMaterialAction,
    ) -> tuple[dict[str, JsonValue], str | None, EvidenceSpan | None]:
        ref = action.ref
        has_coordinates = action.stream is not None or action.byte_range is not None
        if ref.startswith("span:"):
            if has_coordinates:
                raise ContractViolation("EVIDENCE_INSPECT_USE_SPAN_COORDINATES")
            span = self._span(ref)
            return {}, span.observation_id, span
        if ref.startswith("obs:"):
            return {}, ref, None
        record, origin, active = self._resolve_pool_evidence(ref)
        if record.fact.get("kind") == "raw_cli":
            require_reference(
                "EVIDENCE", "ref", ref, exists=True,
                applicable=active and self._epoch(origin) != "HISTORICAL",
            )
            return {"raw_evidence_ref": ref}, origin.observation_id, None
        if has_coordinates:
            raise ContractViolation("EVIDENCE_INSPECT_COORDINATES_REQUIRE_RAW_SOURCE")
        return self._normalized(record, origin, active), None, None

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

    def _normalized(self, row: EvidenceRecord, origin: ObservationRecord, active: bool) -> dict[str, JsonValue]:
        data = row.model_dump(mode="json", exclude={"fact"}) | {"evidence_ref": row.evidence_id}
        # Bound the existing normalized fact projection separately from raw text.
        fact = row.fact
        if len(dumps(fact, ensure_ascii=False).encode()) <= MAX_WINDOW_BYTES:
            data["fact"] = fact
        else:
            data["fact_omitted"] = True
        return {"normalized_evidence": data, "active": active, "epoch_match": self._epoch(origin)}

    def _topology(
        self, query: QueryTopologyAction, key: str, offset: int,
    ) -> dict[str, JsonValue]:
        if self.topology_devices is None or self.relations is None:
            raise ContractViolation("TOPOLOGY_UNAVAILABLE")
        devices = self.topology_devices()
        device = query.device.upper() if query.device else None
        if device and device not in devices:
            raise PermissionDenied("TOPOLOGY_DEVICE_OUTSIDE_SCOPE")
        coverage = "CURRENT_CASE_STRUCTURAL_KNOWLEDGE"
        if query.path_query is not None:
            if not all(object_within_devices(obj, devices) for obj in (
                query.path_query.start, query.path_query.target,
            ) if obj is not None):
                raise PermissionDenied("TOPOLOGY_PATH_OUTSIDE_SCOPE")
            if self.path_query is None:
                raise ContractViolation("PATH_QUERY_UNAVAILABLE")
            path = self.path_query(query.path_query)
            return {
                "mode": query.mode, "coverage": coverage, "path_kind": query.path_query.kind.value,
                "interpretation": "Structural relationships only. Forwarding requires separate evidence.",
                "path_result": path.model_dump(mode="json", exclude_defaults=True),
            }
        selection = self.relations()
        if query.mode == "LIST_DEVICES":
            rows = [
                node.model_dump(mode="json", include={"id", "object"})
                for node in selection.nodes if node.object.object_type.value == "DEVICE"
                and (not device or node.object.identity.get("device") == device)
            ]
            return {
                "mode": query.mode, "coverage": coverage, "devices": rows[offset:offset + 12],
                "next_cursor": self._cursor(key, 0, offset + 12) if len(rows) > offset + 12 else None,
            }
        if query.mode == "GET_NODE":
            node = next((item for item in selection.nodes if item.id == query.node_ref), None)
            return present_topology_versions({
                "mode": query.mode, "coverage": coverage,
                "node": node.model_dump(mode="json") if node else None,
                "gap": None if node else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            }, selection.citation_basis())
        rows = selection.select_edges(
            mode=query.mode, device=device,
            relation_type=query.relation_type.upper() if query.relation_type else None,
            offset=offset, edge_ref=query.relation_ref,
        )
        more = (
            bool(rows and any((rows[0].omitted_sources, rows[0].omitted_conflicts, rows[0].omitted_compositions)))
            if query.relation_ref else len(rows) > 12
        )
        page_size = 4 if query.relation_ref else 12
        return present_topology_versions({
            "mode": query.mode,
            "coverage": coverage,
            "gap": None if rows else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            "edges": [
                {**row.model_dump(mode="json", exclude_defaults=True),
                 "direction": "DIRECTED" if RELATION_SPECS[row.relation_type].directed else "UNDIRECTED"}
                for row in rows[:12]
            ],
            "next_cursor": self._cursor(key, 0, offset + page_size) if more else None,
        }, selection.citation_basis())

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
        key = sha256(action.model_dump_json(exclude={"cursor"}).encode()).hexdigest()
        self.discard_feedback()
        observation_id = None
        bounds = None
        requested_source = None
        repeated_unchanged = False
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
            if not automatic and self.available(BudgetResource.EVIDENCE_ACCESS) < 1:
                raise BudgetExceeded("EVIDENCE_ACCESS_EXHAUSTED")
            if (isinstance(inner, InspectMaterialAction)
                    and self._last_missing_ref == (self.case().case_id, key)):
                with self.store.transaction(write=False) as tx:
                    current = tx.get(self.case().case_id)
                    exists = any(row.evidence_id == inner.ref
                                 for row in tx.evidence(current.case_id, include_invalid=True))
                if not exists and current.task == self.case().task:
                    repeated_unchanged = True
                    raise ReferenceIssue("EVIDENCE", "NOT_FOUND", "evidence_id", inner.ref)
            self._last_missing_ref = None
            spent = {} if automatic else {BudgetResource.EVIDENCE_ACCESS: 1}
            quota = dict(spent)
            sources: tuple[tuple[ObservationRecord, RawOutputRef], ...] = ()
            span = None
            capacity = 0
            details: dict[str, JsonValue] = {}
            route_source = None
            projection = None
            if isinstance(inner, InspectMaterialAction):
                details, observation_id, span = self._inspect(inner)
                if observation_id is not None:
                    explicit_raw = span is not None or inner.stream is not None or inner.byte_range is not None
                    if self.publish_evidence is not None and not explicit_raw:
                        with self.store.transaction(write=False) as tx:
                            source = tx.observation(self.case().case_id, observation_id)
                        if source is not None and self._route_version(source) == LOC_RIB_PROJECTION_VERSION:
                            route_source = self._route_source(observation_id)
                    if route_source is None:
                        try:
                            sources = self._inspect_raw_sources(inner, observation_id, span)
                        except PermissionDenied as exc:
                            if (str(exc) != "RAW_CAPTURE_OUTSIDE_ASSIGNMENT"
                                    or self.publish_evidence is None or explicit_raw):
                                raise
                            route_source = self._route_source(observation_id)
            elif op in _TEXT_OPERATIONS:
                sources, span = self._sources(action)
            visible_range = None
            bounds = None
            gaps = []
            capacity_limit = MAX_WINDOW_BYTES if raw_capacity is None else min(MAX_WINDOW_BYTES, raw_capacity)
            if sources:
                source, ref = sources[index]
                requested_source = source, ref
                if isinstance(inner, InspectMaterialAction):
                    bounds = (span.start_byte, span.end_byte) if span else inner.byte_range or (
                        0, min(ref.captured_bytes, MAX_WINDOW_BYTES),
                    )
                elif isinstance(inner, ReadEvidenceAction):
                    bounds = inner.byte_range
                    if bounds is None and inner.line is None:
                        bounds = (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
                if bounds and (
                    not 0 <= bounds[0] < bounds[1] <= ref.captured_bytes
                    or bounds[1] - bounds[0] > MAX_WINDOW_BYTES
                ):
                    raise ContractViolation("RAW_OUTPUT_INVALID_RANGE")
                if bounds and not automatic:
                    visible_range = self._range_feedback(
                        source, ref, bounds, current=True, verify_archive=True,
                    )
                    gaps = visible_range["missing_ranges"]
                    if not gaps:
                        details.update(visible_range, status="ALREADY_IN_CONTEXT")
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
                capacity = min(
                    capacity_limit, self.available(BudgetResource.MODEL_RAW_BYTES),
                )
                if not capacity or (span and capacity < span.end_byte - span.start_byte):
                    raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
            if route_source or self._projected_feedback(details):
                capacity = min(capacity_limit, self.available(BudgetResource.MODEL_RAW_BYTES))
                if not capacity:
                    raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
            if route_source:
                route_row, route_ref = route_source
                evidence_id = self._route_id(route_row, route_ref)
                try:
                    projection, _, active = self._resolve_pool_evidence(evidence_id)
                except ReferenceIssue as exc:
                    if exc.code != "EVIDENCE_NOT_FOUND":
                        raise
                    if route_ref.captured_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
                        raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                    quota[BudgetResource.ARCHIVE_SCAN_BYTES] = route_ref.captured_bytes
            self.budget.reserve(call, quota)
            try:
                if route_source:
                    if projection is None:
                        def account_projection(count: int) -> None:
                            spent[BudgetResource.ARCHIVE_SCAN_BYTES] = count

                        projection = self._route_record(route_row, route_ref, account_projection)
                    details = self._normalized(projection, route_row, True)
                if route_source or self._projected_feedback(details):
                    size = self._projection_size(details)
                    if size > capacity:
                        raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
                if sources:
                    def account(count: int) -> None:
                        if count:
                            spent[BudgetResource.ARCHIVE_SCAN_BYTES] = count

                    if gaps and visible_range["visible_ranges"] and span is None:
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
                            action, key, sources, span, index, offset, capacity, account,
                        )
                        details.update(window_result)
                elif op == "list_observations":
                    details = self._inventory(action, key, offset)
                elif isinstance(inner, GetCognitionGraphAction):
                    details = self._reasoning(inner)
                elif isinstance(inner, QueryTopologyAction):
                    details = self._topology(inner, key, offset)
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
                if in_context and op == "inspect" and not self._pending:
                    reused = self._current_reuse(details, in_context)
                    if reused:
                        details = reused
            finally:
                self.budget.commit(call, spent)

            event: dict[str, JsonValue] = {
                "operation": op, "status": details.get("status", "OK"), "actor": self.actor, "action_id": call,
                "usage": {key.value: value for key, value in spent.items()},
                "windows": [r.audit(identity) for identity, r in self._pending.items()],
                "observation_ids": [observation_id] if observation_id else list(getattr(inner, "observation_ids", ())),
                "span_id": span.span_id if span else None, "case_revision": self.case().revision,
                "relation_ref": getattr(inner, "relation_ref", None),
                **({"material_refs": details["material_refs"], "new_coverage": False}
                   if details.get("status") == "REUSED" else {}),
            }

            if isinstance(inner, GetCognitionGraphAction):
                event["requested_refs"] = list(inner.refs)
            if "path_result" in details:
                path = PathResult.model_validate(details["path_result"])
                path_relation_refs: list[JsonValue] = list(dict.fromkeys(
                    ref for chain in path.paths for hop in chain.hops for ref in hop.edge_refs
                ))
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
                if projection is not None:
                    tx.append_evidence(projection)
                    event["projected_evidence_id"] = projection.evidence_id
                self.persist_budget(tx)

            event.update(binding)
            self.trace.append(event_kind, event, commit=commit)
            if projection is not None:
                assert self.publish_evidence is not None
                self.publish_evidence(projection)
        except _ACCESS_ERRORS as exc:
            self.discard_feedback()
            code = _access_code(exc)
            self._feedback = {
                "operation": op, "status": "REJECTED", "code": code,
                "stage": "EVIDENCE_ADMISSION", "committed": False,
                "remaining": self.remaining(),
                **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            }
            if code == "EVIDENCE_NOT_FOUND":
                self._last_missing_ref = (self.case().case_id, key)
                self._feedback["next_step"] = (
                    "Use an exact Evidence ID from the current Evidence Pool. Call inspect_evidence "
                    "with operation=list_observations to locate an authorized Observation, then "
                    "inspect that Observation or search its authorized stdout."
                )
            if code == "RAW_OUTPUT_INVALID_RANGE" and bounds is not None:
                self._feedback["archive_range"] = {
                    "observation_id": source.observation_id, "stream": ref.stream,
                    "captured_bytes": ref.captured_bytes, "available_range": [0, ref.captured_bytes],
                    "max_window_bytes": MAX_WINDOW_BYTES,
                    "default_inspect_range": [0, min(ref.captured_bytes, MAX_WINDOW_BYTES)],
                }
            if repeated_unchanged:
                self._feedback["repeated_unchanged"] = True
            if code in {"RAW_CAPTURE_OUTSIDE_ASSIGNMENT", "PEER_VIEW_PROJECTION_UNAVAILABLE",
                        "LOC_RIB_PROJECTION_UNAVAILABLE",
                        "PEER_VIEW_PROJECTION_TOO_LARGE"}:
                self._feedback["next_step"] = (
                    "Inspect authorized structured evidence or choose an allowed read whose physical capture "
                    "matches the assignment. Repeating the same query or changing archive coordinates "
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
        if op == "inspect" and isinstance(event["span_id"], str):
            self.used_spans.add(event["span_id"])
        if details.get("status") in {"REUSED", "ALREADY_IN_CONTEXT"}:
            return False
        return self._progress(op, key, offset, index, details)

    def _current_reuse(
        self, details: dict[str, JsonValue], in_context: Collection[str],
    ) -> dict[str, JsonValue]:
        fact = details.get("normalized_evidence")
        if (isinstance(fact, dict) and details.get("active") is True and fact.get("fact")
                and details.get("epoch_match") != "HISTORICAL" and fact.get("evidence_id") in in_context):
            refs = [fact["evidence_id"]]
        else:
            return {}
        return {
            "status": "REUSED", "material_refs": refs, "already_delivered": True, "new_coverage": False,
            "next_step": "Cite the applicable material in an assessment or investigate a different unresolved question.",
        }

    def _progress(
        self, op: str, key: str, offset: int, index: int, details: dict[str, JsonValue],
    ) -> bool:
        if (row := self._projected_feedback(details)) is not None:
            return (
                "route_projection", self.case().task.revision, row["evidence_id"],
            ) not in self._presented
        if op == "list_observations" or (op == "search" and not self._pending):
            return False
        if "path_result" in details:
            path = PathResult.model_validate(details["path_result"])
            signature = (
                op, key, path.completeness,
                tuple(
                    (chain.completeness, chain.joint_applicability, tuple(
                        (hop.start.model_dump_json(), hop.end.model_dump_json() if hop.end else "",
                         hop.prefix_list, hop.origin, hop.corroborated)
                        for hop in chain.hops
                    )) for chain in path.paths
                ),
                tuple((gap.reason, gap.frontier.model_dump_json()) for gap in path.gaps),
            )
            if signature in self._presented:
                return False
            self._presented.add(signature)
            return True
        if op in {"read", "search", "inspect", "select_structure"} and "windows" in details:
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
    ) -> tuple[tuple[tuple[ObservationRecord, RawOutputRef], ...], EvidenceSpan | None]:
        inner = action.root
        if isinstance(inner, InspectMaterialAction):
            _, observation_id, span = self._inspect(inner)
            if observation_id is None:
                raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            return self._inspect_raw_sources(inner, observation_id, span), span
        assert isinstance(inner, (ReadEvidenceAction, SearchEvidenceAction, SelectStructureAction))
        sources = tuple(self._select_stream(oid, inner.stream) for oid in inner.observation_ids)
        if inner.stream is None and any(raw.stream != "stdout" for _, raw in sources):
            raise ContractViolation("EVIDENCE_STREAM_REQUIRED")
        return sources, None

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

    def _inspect_raw_sources(
        self, action: InspectMaterialAction, observation_id: str, span: EvidenceSpan | None,
    ) -> tuple[tuple[ObservationRecord, RawOutputRef], ...]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        row, raw_ref = self._select_stream(observation_id, span.stream if span else action.stream)
        return ((row, raw_ref),)

    def _read(
        self, action: EvidenceAction, key: str,
        sources: tuple[tuple[ObservationRecord, RawOutputRef], ...],
        span: EvidenceSpan | None,
        index: int, offset: int, capacity: int, account: Callable[[int], None],
    ) -> tuple[dict[str, JsonValue], int]:
        row, ref = sources[index]
        inner = action.root
        def read(**kwargs):
            return self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream, account=account, **kwargs,
            )

        if isinstance(inner, SelectStructureAction):
            data, start, end = self.store.raw_outputs(self.case().case_id).structure_range(
                ref.digest, ref.captured_bytes, inner.kind, inner.anchor_byte, account=account,
            )
            position = offset if inner.cursor else start
            if not start <= position < end:
                raise ContractViolation("EVIDENCE_CURSOR_SOURCE_CHANGED")
            page_end = min(end, position + capacity)
            # A page must end at an actual UTF-8 boundary to be retainable.
            while page_end > position and page_end < end and data[page_end] & 0xC0 == 0x80:
                page_end -= 1
            if page_end == position:
                # Invalid continuation bytes must not prevent forward progress.
                page_end = min(end, position + capacity)
            window = RawOutputWindow(position, data[position:page_end], ref.captured_bytes)
            result, used = self._window(row, ref, window, capacity)
            delivered_end = result["end_byte"]
            assert isinstance(delivered_end, int)
            if delivered_end <= position:
                raise ContractViolation("MODEL_RAW_BYTES_EXHAUSTED")
            cursor = self._cursor(key, index, delivered_end, tuple(item.digest for _, item in sources)) if delivered_end < end else None
            return {
                "windows": [result], "structure_kind": inner.kind,
                "structure_range": [start, end], "next_cursor": cursor,
                "archive_complete": ref.capture_complete and not ref.truncated,
                "meaning": "Contiguous archive bytes; configuration boundaries are heuristic.",
            }, used

        if isinstance(inner, SearchEvidenceAction):
            needle = inner.query.encode()
            start, end = inner.byte_range or (0, ref.captured_bytes)
            start = offset if inner.cursor and offset else start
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
            digests = tuple(item.digest for _, item in sources)
            if page.next_offset is not None:
                cursor = self._cursor(key, index, page.next_offset, digests)
            elif index + 1 < len(sources):
                cursor = self._cursor(key, index + 1, 0, digests)
            return {
                "query": inner.query, "observation_id": row.observation_id, "stream": ref.stream,
                "windows": windows, "next_cursor": cursor, "truncated": ref.truncated,
                "scanned_range": [start, page.scanned_until], "verified_bytes": ref.captured_bytes,
                "meaning": "Literal matches in the reported archive range only.",
                **({"status": "PARTIAL", "code": "RAW_RANGE_INCOMPLETE",
                    "undelivered_ranges": omitted} if omitted else {}),
            }, text_bytes

        if span:
            window = read(byte_range=(span.start_byte, span.end_byte))
            if sha256(window.data).hexdigest() != span.slice_digest:
                raise ContractViolation("EVIDENCE_SPAN_DIGEST_MISMATCH")
        elif (
            isinstance(inner, InspectMaterialAction)
            or isinstance(inner, ReadEvidenceAction)
            and inner.line is None
        ):
            bounds = inner.byte_range or (0, min(ref.captured_bytes, capacity))
            if not ref.captured_bytes:
                raise ContractViolation("EVIDENCE_ARCHIVE_STREAM_EMPTY")
            window = read(byte_range=bounds)
        elif isinstance(inner, ReadEvidenceAction) and inner.byte_range:
            window = read(byte_range=inner.byte_range)
        else:
            assert isinstance(inner, ReadEvidenceAction)
            window = read(line=inner.line, before=inner.before, after=inner.after)
        result, used = self._window(row, ref, window, capacity)
        details = {"windows": [result], "span_id": span.span_id if span else None,
                   "verified_bytes": ref.captured_bytes}
        end = window.start_byte + len(window.data)
        if isinstance(inner, (ReadEvidenceAction, InspectMaterialAction)) and inner.byte_range:
            end = inner.byte_range[1]
        elif isinstance(inner, InspectMaterialAction) and span is None:
            end = min(ref.captured_bytes, MAX_WINDOW_BYTES)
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
