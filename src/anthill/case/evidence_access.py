"""Bounded, shared access to committed Case material for one Agent invocation."""

from collections import OrderedDict
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import ReferenceIssue, require_reference, resolve_evidence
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
    EvidenceSpan,
    GetReasoningGraphAction,
    InspectMaterialAction,
    QueryTopologyAction,
    ReadEvidenceAction,
    RetainEvidenceAction,
    SearchEvidenceAction,
    SelectStructureAction,
)
from anthill.contracts.explanation import ExplanationGraphSummary
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.relations import RELATION_SPECS
from anthill.evidence.observations import observation_version_scope
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputWindow
from anthill.network.relation_projection import RelationProjection, object_within_devices
from anthill.network.route_projection import (
    LOC_RIB_PROJECTION_VERSION,
    PEER_PROJECTION_VERSION,
    ROUTE_PROJECTION_VERSIONS,
    project_loc_rib_route,
    project_peer_route,
)

ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: 64,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    BudgetResource.MODEL_RAW_BYTES: 128 * 1024,
}
MODEL_RAW_TURN_BYTES = 16 * 1024
# A bounded index of recent locators. The archive remains the only text cache.
AUTO_CARRY_CONFIRMED_ROUNDS = 2
WORKING_SET_LOCATORS = 256

_TEXT_OPERATIONS = {"search", "read", "retain", "select_structure"}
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


class EvidenceAccess:
    def __init__(
        self, *, store: SQLiteDomainStore, case: Callable[[], CaseRecord], actor: str,
        allow_text: bool, budget: BudgetLedger, trace: DiagnosisTrace, epochs: ContextEpochs,
        remaining_seconds: Callable[[], float],
        persist_budget: Callable[[DomainTransaction], None],
        relations: Callable[[], RelationProjection] | None = None,
        path_query: Callable[[PathGoal | None], PathResult] | None = None,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
        project_retained_text: bool = False,
        carry_delivered_windows: bool = False,
        availability: Callable[[BudgetResource], int] | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
        reasoning_graph: Callable[[tuple[str, ...]], ExplanationGraphSummary] | None = None,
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
        self.reasoning_graph = reasoning_graph
        self.path_query = path_query
        self.publish_evidence = publish_evidence
        self.topology_devices: Callable[[], frozenset[str]] | None = None
        self.permits_observation = permits_observation
        self.permits_raw = permits_raw
        self.project_retained_text = project_retained_text
        self.carry_delivered_windows = carry_delivered_windows
        self.available = availability or budget.available
        self.observation_is_fresh = observation_is_fresh
        self._substantive_receipts: set[str] = set()
        self._recent_windows: OrderedDict[tuple[object, ...], str] = OrderedDict()
        self._confirmed_round = 0
        self._fresh_window_round: dict[str, int] = {}
        self._visible_receipts: tuple[str, ...] = ()
        self._unavailable_windows: set[tuple[object, ...]] = set()
        self._retained_deliveries: dict[str, bool] = {}
        self.used_spans: set[str] = set()
        self.receipts: dict[str, Receipt] = {}
        self._pending: dict[str, Receipt] = {}
        self._assessment_windows: dict[str, EvidenceSpan] = {}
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
            span = tx.span(case.case_id, span_id)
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
        require_reference(
            "EVIDENCE_SPAN", field, span_id, exists=True,
            applicable=not current or self._epoch(row) != "HISTORICAL",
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
            and (receipt.start, receipt.end, receipt.slice_digest)
            == (span.start_byte, span.end_byte, span.slice_digest)
            and (not substantive or identity in self._substantive_receipts)
            for identity, receipt in self.receipts.items()
        )

    def assessment_span_source(
        self, span_id: str, *, substantive: bool = False,
    ) -> ObservationRecord | None:
        """Recheck the committed slice and its original source for current consumption."""
        try:
            if not self.allow_text:
                return None
            span = self._assessment_windows.get(span_id)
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

    def scan_confirmed_stdout(self, ref: str) -> bytes | None:
        """Read exactly the cited actor-delivered window for host-side extraction."""
        receipt = self.confirmed_stdout_receipt(ref)
        if receipt is None:
            return None
        spent: dict[BudgetResource, int] = {}
        try:
            return self._scan_receipt(receipt, spent)
        except _ACCESS_ERRORS:
            return None
        finally:
            if spent:
                self.trace.append("evidence_reference_revalidated", {
                    "actor": self.actor, **receipt.audit(ref.removeprefix("receipt:")),
                    "archive_scan_bytes": spent[BudgetResource.ARCHIVE_SCAN_BYTES],
                }, commit=self.persist_budget)

    def stdout_coverage(self, observation_id: str) -> dict | None:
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
        if row.status is not ObservationStatus.SUCCEEDED or self._epoch(row) != "MATCH":
            return None
        return {
            "observation_id": observation_id, "captured_bytes": raw.captured_bytes,
            "capture_complete": raw.capture_complete,
            "unread_ranges": [
                list(gap) for gap in self._receipt_coverage(row, raw, (0, raw.captured_bytes))[1]
            ],
        }

    def permits_discovery_window(self, observation_id: str, digest: str) -> bool:
        if not self.allow_text:
            return False
        try:
            row, raw = self._raw_ref(observation_id, "stdout")
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
            return raw.digest == digest
        except _ACCESS_ERRORS:
            return False

    def assessment_window(self, reference: str) -> str:
        """Prepare a verified, metered window for atomic assessment persistence."""
        receipts = self.delivered_answer_receipts(reference)
        if len(receipts) != 1:
            if receipts:
                raise ContractViolation(
                    "AMBIGUOUS_DELIVERED_WINDOW: cite one exact receipt_id from "
                    + ", ".join(receipts)
                )
            examples = [
                receipt for row in self.delivered_windows()
                if isinstance(receipt := row.get("receipt_id"), str)
                and self.delivered_answer_receipts(receipt)
            ]
            raise ContractViolation(
                "ASSESSMENT_WINDOW_NOT_DELIVERED: cite delivered receipt_id values "
                f"({', '.join(examples[:5]) or 'none currently available'}) for raw windows, "
                "or cite a delivered Evidence ID for a normalized fact."
            )
        if self.seconds() <= 0:
            raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
        identity = receipts[0].removeprefix("receipt:")
        receipt = self.receipts[identity]
        if receipt.end - receipt.start > 2048:
            raise ContractViolation("ASSESSMENT_WINDOW_TOO_WIDE: use a narrower delivered window")
        row, ref = self._raw_ref(receipt.observation_id, receipt.stream)
        if any(expected is not None and row.payload.get(key) != expected
               for key, expected in self.epochs.model_dump().items()):
            raise ContractViolation("ASSESSMENT_WINDOW_EPOCH_NOT_CURRENT")
        span_id = self._span_identity(receipt)
        if (
            span_id in self._retained_deliveries and self.assessment_span_source(span_id)
            or span_id in self._assessment_windows
        ):
            return span_id
        call = uuid4().hex
        spent = {BudgetResource.EVIDENCE_ACCESS: 1}
        self.budget.reserve(call, {**spent, BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes})
        try:
            def account(count: int) -> None:
                spent[BudgetResource.ARCHIVE_SCAN_BYTES] = count

            _, _, span = self._read(
                EvidenceAction(root=RetainEvidenceAction(operation="retain", receipt_id=identity)),
                "", ((row, ref),), None, receipt, 0, 0, 0, account,
            )
            assert span is not None
            if self.seconds() <= 0:
                raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
            self._assessment_windows[span_id] = span
        finally:
            self.budget.commit(call, spent)
        return span_id

    def commit_assessment_windows(self, tx: DomainTransaction, refs: Collection[str]) -> None:
        for ref in sorted(self._assessment_windows.keys() & refs):
            tx.retain_span(self.case().case_id, self._assessment_windows[ref])

    def assessment_windows_committed(self, refs: Collection[str]) -> None:
        for ref in self._assessment_windows.keys() & refs:
            self._retained_deliveries[ref] = True
            del self._assessment_windows[ref]

    @staticmethod
    def raw_bytes(feedback: dict | None) -> int:
        if not feedback:
            return 0
        return (
            sum(len(window["text"].encode()) for window in feedback.get("windows", [])
                if isinstance(window.get("text"), str))
            + len(feedback.get("retained_text", "").encode())
        )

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

    @classmethod
    def bound_feedback(cls, feedback: dict, seen: set[tuple], capacity: int) -> dict:
        """Preserve tool metadata and explicitly mark raw material omitted from this request."""
        windows = feedback.get("windows", [])
        span = feedback.get("span")
        if isinstance(span, dict) and isinstance(feedback.get("retained_text"), str):
            key = cls.window_key(span)
            if key in seen:
                feedback = {key: value for key, value in feedback.items() if key != "retained_text"}
                feedback["retained_text_omitted"] = True
            elif cls.raw_bytes({"retained_text": feedback["retained_text"]}) <= capacity:
                seen.add(key)
        selected = []
        room = capacity - cls.projection_bytes({**feedback, "windows": []})
        if room < 0:
            return {"operation": feedback.get("operation"), "status": "REJECTED",
                    "code": "MODEL_RAW_BYTES_EXHAUSTED"}
        omissions = []
        for window in windows:
            key = cls.window_key(window)
            size = cls.raw_bytes({"windows": [window]})
            if key in seen or size > room:
                omissions.append({
                    **{field: window.get(field) for field in (
                        "receipt_id", "observation_id", "stream", "start_byte", "end_byte",
                    )},
                    "code": "WINDOW_ALREADY_PROJECTED" if key in seen else "MODEL_RAW_BYTES_EXHAUSTED",
                })
                continue
            selected.append(window)
            seen.add(key)
            room -= size
        if omissions:
            if not selected and all(row["code"] == "MODEL_RAW_BYTES_EXHAUSTED" for row in omissions):
                return {"operation": feedback.get("operation"), "status": "REJECTED",
                        "code": "MODEL_RAW_BYTES_EXHAUSTED", "omitted_windows": omissions}
            return {**feedback, "windows": selected, "omitted_windows": omissions}
        return feedback

    def raw_turn_capacity(self) -> int:
        return min(MODEL_RAW_TURN_BYTES, self.available(BudgetResource.MODEL_RAW_BYTES))

    def carried_windows(
        self, feedback: dict[str, JsonValue] | None, *,
        priority: Collection[str] = (), capacity: int | None = None,
        tool_feedback: Collection[dict] = (), reserve: int = 0,
        carry_rounds: int | None = None,
    ) -> list[dict[str, JsonValue]]:
        """Select current, authorized excerpts by locator under the remaining capacity."""
        if not self.allow_text or self.seconds() <= 0:
            return []
        projections = (feedback or {}, *tool_feedback)
        capacity = self.raw_turn_capacity() if capacity is None else capacity
        capacity = max(0, min(
            capacity, self.available(BudgetResource.MODEL_RAW_BYTES) - reserve,
        ) - sum(self.projection_bytes(row) for row in projections))
        seen = {self.window_key(window) for row in projections for window in row.get("windows", [])}
        seen.update(
            self.window_key(row["span"]) for row in projections
            if isinstance(row.get("retained_text"), str)
        )
        identities = sorted(
            reversed(self._recent_windows.values()),
            key=lambda identity: not (
                identity in priority or self.receipts[identity].observation_id in priority
            ),
        )
        windows: list[dict[str, JsonValue]] = []
        for identity in identities:
            if (
                carry_rounds is not None
                and self._confirmed_round - self._fresh_window_round[identity] > carry_rounds
            ):
                continue
            receipt = self.receipts[identity]
            coordinates = (receipt.observation_id, receipt.stream, receipt.blob_digest,
                           receipt.start, receipt.end)
            size = receipt.end - receipt.start
            if not capacity:
                break
            if coordinates in seen or size > capacity:
                continue
            spent: dict[BudgetResource, int] = {}
            try:
                row, ref = self._current_receipt_source(receipt)
                data = self._scan_receipt(receipt, spent)
                windows.append({
                    **receipt.audit(identity), "text": data.decode("utf-8"),
                    "device": row.device, "operation": row.operation,
                    "captured_bytes": ref.captured_bytes, "capture_complete": ref.capture_complete,
                    "epoch_match": receipt.epoch_match, "task_revision": receipt.task_revision,
                    "projection_source": "REPROJECT",
                })
                seen.add(coordinates)
                capacity -= size
                reason = None
            except _ACCESS_ERRORS as exc:
                reason = _access_code(exc)
            self.trace.append("evidence_carry_revalidated", {
                "actor": self.actor, **receipt.audit(identity), "code": reason,
                "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
            }, commit=self.persist_budget)
        return windows

    def dispatch_working_set(
        self, invocation: str, feedback: dict | None, windows: list[dict], *,
        tool_feedback: Collection[dict] = (),
    ) -> None:
        projections = ((feedback or {}), *tool_feedback)
        raw_bytes = sum(self.raw_bytes(row) for row in projections) + self.raw_bytes({"windows": windows})
        charged = sum(self.projection_bytes(row) for row in projections) + self.raw_bytes({"windows": windows})
        manifest = [
            (source, window)
            for source, rows in (
                ("ACCESS", (feedback or {}).get("windows", [])),
                ("TOOL_RESULT", [item for row in tool_feedback for item in row.get("windows", [])]),
                ("HANDOFF", windows),
                ("RETAINED", [
                    {**row["span"], "text": row["retained_text"]}
                    for row in projections if isinstance(row.get("retained_text"), str)
                ]),
            )
            for window in rows
        ]
        seen = set()
        for _, window in manifest:
            key = self.window_key(window)
            if key in seen:
                raise ContractViolation("DUPLICATE_MODEL_WINDOW")
            seen.add(key)
            if not self.allow_text:
                raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
            row, ref = self._raw_ref(window["observation_id"], window["stream"])
            if (
                ref.digest != window["blob_digest"] or window["end_byte"] > ref.captured_bytes
                or ("epoch_match" in window and window["epoch_match"] != self._epoch(row))
                or ("task_revision" in window and window["task_revision"] != self.case().task.revision)
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
            if not window.get("text_lossy") and sha256(window["text"].encode()).hexdigest() != window["slice_digest"]:
                raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
        if charged:
            if charged > self.raw_turn_capacity():
                raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
            quota = {BudgetResource.MODEL_RAW_BYTES: charged}
            call = f"{self.actor}:{invocation}:raw"
            self.budget.reserve(call, quota)
            self.budget.commit(call, quota)
        if feedback is not None and ":retry:" in invocation:
            self.trace.append("evidence_feedback_redelivery", {
                "actor": self.actor, "invocation": invocation,
                "operation": feedback.get("operation"), "status": feedback.get("status"),
                "code": feedback.get("code"), "raw_bytes": self.raw_bytes(feedback),
                "receipt_ids": [row.get("receipt_id") for row in feedback.get("windows", [])],
                "remaining": self.remaining(),
            }, commit=self.persist_budget)
        if not charged:
            return
        self.trace.append("evidence_working_set_dispatched", {
            "actor": self.actor, "invocation": invocation, "raw_bytes": raw_bytes,
            "charged_bytes": charged,
            "windows": [
                {**{key: window.get(key) for key in (
                    "receipt_id", "observation_id", "stream", "start_byte", "end_byte",
                    "blob_digest", "slice_digest",
                )}, **{key: window[key] for key in ("tool_call_id", "query_invocation") if key in window},
                 "source": (
                    window.get("projection_source", source)
                )}
                for source, window in manifest
            ],
            "remaining": self.remaining(),
        }, commit=self.persist_budget)

    def confirm_request(self, windows: list[dict]) -> None:
        """Advance only on a trusted response and retain its exact visible receipt identities."""
        self._confirmed_round += 1
        self._visible_receipts = tuple(dict.fromkeys(
            identity for window in windows
            if (receipt := self.receipts.get(identity := window.get("receipt_id"))) is not None
            and isinstance(text := window.get("text"), str)
            and sha256(text.encode()).hexdigest() == receipt.slice_digest
            and self.window_key(window) == (
                receipt.observation_id, receipt.stream, receipt.blob_digest, receipt.start, receipt.end,
            )
        ))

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

    def _scoping_reuse(
        self, row: ObservationRecord, raw: RawOutputRef, ranges: list[tuple[int, int]],
    ) -> dict:
        """Return receipt locators when every selected byte was already delivered."""
        matches = [self._receipt_coverage(row, raw, bounds) for bounds in ranges]
        if not matches or any(missing for _, missing in matches):
            return {}
        current = all(not self._receipt_coverage(row, raw, bounds, current=True)[1]
                      for bounds in ranges)
        return {
            "status": "ALREADY_IN_CONTEXT" if current else "ALREADY_DELIVERED",
            "receipt_refs": list(dict.fromkeys(
                "receipt:" + identity for spans, _ in matches for _, _, identity in spans
            )),
            "unread_ranges": [
                list(gap) for gap in self._receipt_coverage(row, raw, (0, raw.captured_bytes))[1]
            ],
            "next_step": "Cite a confirmed receipt, read an unread range, or set force_reproject on read.",
        }

    def confirm_carried_windows(self, invocation: str, windows: list[dict]) -> None:
        carried = [window for window in windows if window.get("receipt_id") in self.receipts]
        if carried:
            self.trace.append("evidence_windows_carried", {
                "actor": self.actor, "invocation": invocation,
                "receipt_ids": [window["receipt_id"] for window in carried],
                "raw_bytes": self.projection_bytes({"windows": carried}),
                "new_coverage": False,
            })

    def delivered_windows(self) -> list[dict[str, JsonValue]]:
        """Project bounded locators for your already delivered, reusable raw windows."""
        windows: list[dict[str, JsonValue]] = []
        for identity, receipt in reversed(self.receipts.items()):
            if self.delivered_answer_receipts(identity):
                row, source = self._raw_ref(receipt.observation_id, receipt.stream)
                windows.append({
                    "receipt_id": identity, "device": row.device, "operation": row.operation,
                    "observation_id": receipt.observation_id,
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

    def prepare_handoff(self, observation_id: str, end: int):
        """Stage a receiver-owned window without replacing its active tool result."""
        staged = self.detach_feedback()
        try:
            self.execute(EvidenceAction(root=ReadEvidenceAction(
                observation_ids=(observation_id,), stream="stdout", byte_range=(0, end),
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
        if origin is None or feedback.get("status") not in {"OK", "PARTIAL"}:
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
                sources, _, _ = self._sources(origin[1])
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

    def deliver_detached(
        self, state, invocation: str, *, sent: object,
    ) -> tuple[tuple[str, ...], str | None]:
        _, pending, origin, raw_ref, _ = state
        old_pending, old_origin, old_ref = self._pending, self._feedback_origin, self._feedback_raw_ref
        try:
            self._pending, self._feedback_origin, self._feedback_raw_ref = pending, origin, raw_ref
            new_refs = self.delivered(sent, invocation)
            return new_refs, self.delivered_inspected_evidence(sent)
        finally:
            self._pending, self._feedback_origin, self._feedback_raw_ref = old_pending, old_origin, old_ref

    def knows_cursor(self, action: EvidenceAction) -> bool:
        cursor = getattr(action.root, "cursor", None)
        return not cursor or cursor in self._cursors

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
            elif isinstance(inner, GetReasoningGraphAction):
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

    def _reasoning(self, action: GetReasoningGraphAction) -> dict[str, JsonValue]:
        if self.reasoning_graph is None:
            raise ContractViolation("REASONING_GRAPH_UNAVAILABLE")
        graph = self.reasoning_graph(action.refs)
        return {"reasoning_graph": graph.model_dump(mode="json", exclude_defaults=True)}

    def _prepare_raw_delivery(
        self, action: EvidenceAction, feedback: dict[str, JsonValue], invocation: str,
        quota: dict[BudgetResource, int], spent: dict[BudgetResource, int],
    ) -> dict[str, JsonValue]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        sources, span, _ = self._sources(action)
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
        retained = feedback.get("span")
        if isinstance(retained, dict):
            span_id = retained.get("span_id")
            assert isinstance(span_id, str)
            span = self._span(span_id)
            if span.model_dump(mode="json") != retained:
                raise ContractViolation("EVIDENCE_FEEDBACK_SPAN_CHANGED")
        if span is not None:
            if isinstance(text := feedback.get("retained_text"), str):
                ranges.append((span.start_byte, span.end_byte, text, span.slice_digest))
            result["epoch_match"] = epoch
        # RawOutputStore verifies the entire blob, including on an empty search result.
        scans = ranges or [(0, 0, "", None)]
        scan_bytes = ref.captured_bytes * len(scans)
        if scan_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
            raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
        self.budget.reserve(invocation + ":scan", {BudgetResource.ARCHIVE_SCAN_BYTES: scan_bytes})
        quota[BudgetResource.ARCHIVE_SCAN_BYTES] = scan_bytes

        def account(count: int) -> None:
            resource = BudgetResource.ARCHIVE_SCAN_BYTES
            spent[resource] = spent.get(resource, 0) + count

        for start, end, text, digest in scans:
            window = self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream,
                byte_range=(start, end), account=account,
            )
            if (
                window.ref != ref or window.data.decode("utf-8", errors="replace") != text
                or (digest is not None and sha256(window.data).hexdigest() != digest)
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
            self._presented.add(marker)
            if new_coverage:
                new_refs.append(fact["evidence_id"])
            self.trace.append("evidence_projection_delivered", {
                "actor": self.actor, "invocation": invocation,
                "evidence_id": fact["evidence_id"], "observation_id": fact["observation_id"],
                "parser_version": fact["parser_version"],
                "archive_digest": fact["fact"]["archive_digest"],
                "projection_sha256": sha256(dumps(fact, sort_keys=True).encode()).hexdigest(),
                "new_coverage": new_coverage,
            })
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
                if self.carry_delivered_windows and receipt.epoch_match != "HISTORICAL":
                    if previous := self._recent_windows.get(receipt.locator):
                        self._fresh_window_round.pop(previous, None)
                    self._fresh_window_round[identity] = self._confirmed_round
                    self._recent_windows[receipt.locator] = identity
                    self._recent_windows.move_to_end(receipt.locator)
                    if len(self._recent_windows) > WORKING_SET_LOCATORS:
                        _, expired = self._recent_windows.popitem(last=False)
                        self._fresh_window_round.pop(expired, None)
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
        origin = self._feedback_origin
        if (
            not isinstance(ref, str) or origin is None
            or not isinstance(origin[1].root, InspectMaterialAction)
            or ref != origin[1].root.ref or self._feedback_raw_ref is None
        ):
            return None
        observation_id = self._feedback_observation_id(feedback)
        if not isinstance(observation_id, str):
            return None
        delivered = self.delivered_answer_receipts(observation_id)
        return ref if any(
            f"receipt:{window.get('receipt_id')}" in delivered for window in feedback.get("windows", ())
            if isinstance(window, dict)
        ) else None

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
            "observation_id": row.observation_id, "stream": ref.stream, "text": text,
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
            findings = tx.findings(case.case_id)[-12:]
        policy = ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations),
        )
        rows: list[JsonValue] = []
        for _, item in page[:12]:
            if item.request is None or not self._admits(item):
                continue
            try:
                policy.check(case.task, item.request)
            except (PermissionDenied, ContractViolation, UnsupportedCapability):
                continue
            rows.append(item.model_dump(mode="json", exclude={"payload"}) | {
                "epoch_match": self._epoch(item),
            })
        if self.permits_observation is not None:
            with self.store.transaction(write=False) as tx:
                evidence = tuple(
                    item for item in evidence
                    if (origin := tx.observation(case.case_id, item.observation_id)) is not None
                    and self._admits(origin)
                )
            # The assignment planner projects current applicable Findings separately.
            findings = ()
        return {
            "observations": rows,
            "span_refs": [span.span_id for span in self.spans()],
            "normalized_evidence_refs": [row.evidence_id for row in evidence],
            "finding_refs": [row.finding_id for row in findings],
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
        if ref.startswith("assess:"):
            if has_coordinates:
                raise ContractViolation("EVIDENCE_INSPECT_COORDINATES_REQUIRE_RAW_SOURCE")
            result = self._reasoning(GetReasoningGraphAction.model_construct(refs=(ref,)))
            graph = result["reasoning_graph"]
            assert isinstance(graph, dict)
            if not any(node["id"] == ref for node in graph.get("nodes", ())):
                raise ReferenceIssue("ASSESSMENT", "NOT_FOUND", "ref", ref)
            return result, None, None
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
        policy = ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations),
            set(case.task.allowed_config_sections), set(case.task.denied_config_sections),
        )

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
        data = row.model_dump(mode="json", exclude={"fact"})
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
        if query.path_goal is not None:
            if not all(object_within_devices(obj, devices) for obj in (
                query.path_goal.start, query.path_goal.target,
            ) if obj is not None):
                raise PermissionDenied("TOPOLOGY_PATH_OUTSIDE_SCOPE")
            if self.path_query is None:
                raise ContractViolation("PATH_QUERY_UNAVAILABLE")
            path = self.path_query(query.path_goal)
            return {
                "mode": query.mode, "coverage": coverage, "path_kind": query.path_goal.kind.value,
                "interpretation": "Structural relationships only. Forwarding requires separate evidence.",
                "path_result": path.model_dump(mode="json", exclude_defaults=True),
            }
        if query.mode == "LIST_DEVICES":
            rows = sorted({device} if device else devices)
            return {
                "mode": query.mode, "coverage": coverage, "devices": rows[offset:offset + 12],
                "next_cursor": self._cursor(key, 0, offset + 12) if len(rows) > offset + 12 else None,
            }
        projection = self.relations()
        groups = projection.topology_groups(
            mode=query.mode, device=device,
            relation_type=query.relation_type.upper() if query.relation_type else None,
            historical=query.include_historical, offset=offset, relation_ref=query.relation_ref,
        )
        if query.relation_ref:
            more = bool(groups and (
                groups[0].record_count > offset + 4 or groups[0].omitted_conflicts
                or groups[0].omitted_compositions or groups[0].omitted_selected_authority_refs
            ))
            page_size = 4
        else:
            more = len(groups) > 12
            page_size = 12
        discovery_rows = (
            projection.historical_discoveries if query.include_historical else projection.discoveries
        )
        if query.relation_ref:
            discoveries = [row for row in discovery_rows if row.ref == query.relation_ref]
        elif query.mode in {"GET_RELATIONS", "GET_DEPENDENCIES", "GET_NEIGHBORS"}:
            discoveries = [
                row for row in discovery_rows
                if (not device or any(obj.identity.get("device") == device for obj in row.objects))
                and (not query.relation_type
                     or row.content.get("relation_type") == query.relation_type.upper())
                and (query.mode != "GET_NEIGHBORS" or row.content.get("relation_type") in {
                    "NEIGHBOR_REPORTED", "PHYSICAL_LINK", "REPORTED_CONNECTIVITY",
                })
            ]
        else:
            discoveries = []
        more = more or len(discoveries) > offset + page_size
        current_refs = {row.ref for row in projection.discoveries}
        return {
            "mode": query.mode,
            "coverage": coverage,
            "gap": None if groups or discoveries else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            "relations": [
                {
                    **group.model_dump(mode="json", exclude_defaults=True),
                    "direction": (
                        ("DIRECTED" if spec.directed else "UNDIRECTED")
                        if (spec := RELATION_SPECS.get(group.relation_type)) is not None
                        else "PROPOSED_SOURCE_TO_TARGET"
                    ),
                }
                for group in groups[:12]
            ],
            **({"discoveries": [
                {**row.model_dump(mode="json"), "current": row.ref in current_refs}
                for row in discoveries[offset:offset + page_size]
            ]} if discoveries else {}),
            "next_cursor": self._cursor(key, 0, offset + page_size) if more else None,
        }

    def execute(
        self, action: EvidenceAction, *, in_context: Collection[str] = (), automatic: bool = False,
        tool_call: tuple[str, str] | None = None, raw_capacity: int | None = None,
        prefer_unread: bool = False,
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
            span = receipt = None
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
                sources, span, receipt = self._sources(action)
            visible_range = None
            requested_source = None
            narrowed_range: tuple[int, int] | None = None
            capacity_limit = (
                MAX_WINDOW_BYTES if raw_capacity is None else min(MAX_WINDOW_BYTES, raw_capacity)
            )
            if sources:
                source, ref = sources[index]
                requested_source = source, ref
                bounds = getattr(inner, "byte_range", None)
                if prefer_unread and isinstance(inner, InspectMaterialAction):
                    bounds = (span.start_byte, span.end_byte) if span else bounds or (
                        0, min(ref.captured_bytes, MAX_WINDOW_BYTES)
                    )
                if (
                    (isinstance(inner, ReadEvidenceAction) or (
                        prefer_unread and isinstance(inner, InspectMaterialAction)
                    )) and bounds
                    and 0 <= bounds[0] < bounds[1] <= ref.captured_bytes
                    and not automatic and not getattr(inner, "force_reproject", False)
                ):
                    visible_range = self._range_feedback(
                        source, ref, bounds, current=True, verify_archive=not prefer_unread,
                    )
                    if not visible_range["missing_ranges"]:
                        details.update(
                            visible_range, status="ALREADY_IN_CONTEXT", reprojection_guaranteed=False,
                        )
                        sources = ()
                    elif prefer_unread:
                        covered, gaps = self._receipt_coverage(source, ref, bounds)
                        if not gaps:
                            details.update(self._scoping_reuse(source, ref, [bounds]))
                            sources = ()
                        elif covered and span is None:
                            # A range that overlaps earlier deliveries starts at its first gap.
                            left, right = gaps[0]
                            capacity_limit = min(capacity_limit, right - left)
                            action = EvidenceAction(inner.model_copy(
                                update={"byte_range": (left, right)},
                            ))
                            narrowed_range = bounds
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
                if op != "retain":
                    if not capacity or (span and capacity < span.end_byte - span.start_byte):
                        raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
            candidate = None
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

                    window_result, _, candidate = self._read(
                        action, key, sources, span, receipt, index, offset, capacity, account,
                    )
                    details.update(window_result)
                    if narrowed_range is not None:
                        source, raw = sources[index]
                        details["requested_range"] = list(narrowed_range)
                        covered = self._receipt_coverage(source, raw, narrowed_range)[0]
                        staged = [(window.start, window.end, "") for window in self._pending.values()]
                        unread = self._range_gaps(narrowed_range, [*covered, *staged])
                        if unread:
                            undelivered_ranges: list[JsonValue] = [list(gap) for gap in unread]
                            details.update(
                                status="PARTIAL", code="RAW_RANGE_INCOMPLETE",
                                undelivered_ranges=undelivered_ranges,
                            )
                elif op == "list_observations":
                    details = self._inventory(action, key, offset)
                elif isinstance(inner, GetReasoningGraphAction):
                    details = self._reasoning(inner)
                elif isinstance(inner, QueryTopologyAction):
                    details = self._topology(inner, key, offset)
                if visible_range is not None:
                    details.update(visible_range)
                if isinstance(inner, ReadEvidenceAction) and inner.byte_range and requested_source:
                    source, raw = requested_source
                    bounds = inner.byte_range
                    historical, unread = self._receipt_coverage(source, raw, bounds)
                    staged = list(self._pending.values())
                    details.update(
                        requested_range=list(bounds),
                        previously_delivered_ranges=self.merge_ranges([
                            (left, right) for left, right, _ in historical
                        ]),
                        not_yet_confirmed_ranges=[list(gap) for gap in unread],
                        new_confirmed_coverage_bytes=0,
                        next_delivery=(
                            "PENDING_REQUEST_CONFIRMATION" if staged else "NO_NEW_WINDOW_SCHEDULED"
                        ),
                    )
                if (
                    prefer_unread and self._pending and op != "retain"
                    and not getattr(inner, "force_reproject", False)
                ):
                    # Search and line-based selections only identify exact offsets after scanning.
                    source, raw = sources[index]
                    ranges = [(window.start, window.end) for window in self._pending.values()]
                    if reuse := self._scoping_reuse(source, raw, ranges):
                        details.pop("windows", None)
                        details.update(reuse)
                        self._pending.clear()
                if in_context and op in {"inspect", "read"} and not getattr(inner, "force_reproject", False):
                    reused = self._current_reuse(details, in_context)
                    if reused:
                        details = reused
                        self._pending.clear()
            finally:
                self.budget.commit(call, spent)

            substantive = details.pop("_retained_substantive", False)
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

            if isinstance(inner, GetReasoningGraphAction):
                event["requested_refs"] = list(inner.refs)
            if "path_result" in details:
                path = PathResult.model_validate(details["path_result"])
                path_relation_refs: list[JsonValue] = list(dict.fromkeys(
                    ref for chain in path.paths for hop in chain.hops for ref in hop.record_refs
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
                if candidate is not None:
                    saved, created = tx.retain_span(self.case().case_id, candidate)
                    details.update(span=saved.model_dump(mode="json"), created=created)
                    event.update(span_id=saved.span_id, receipt_id=candidate.receipt_id,
                                 created=created)
                self.persist_budget(tx)

            event.update(binding)
            self.trace.append(event_kind, event, commit=commit)
            if projection is not None:
                assert self.publish_evidence is not None
                self.publish_evidence(projection)
            if candidate is not None:
                self._retained_deliveries[candidate.span_id] = substantive is True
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
        self._feedback_raw_ref = sources[index][1] if sources else None
        self._feedback_epoch = self._epoch_snapshot(sources[index][0]) if sources else None
        self._feedback = {
            "operation": op, "status": "OK", **details, "remaining": self.remaining(),
        }
        if op in {"retain", "inspect"} and isinstance(event["span_id"], str):
            self.used_spans.add(event["span_id"])
        if details.get("status") in {"REUSED", "ALREADY_IN_CONTEXT", "ALREADY_DELIVERED"}:
            return False
        return self._progress(op, key, offset, index, details)

    def _current_reuse(
        self, details: dict[str, JsonValue], in_context: Collection[str],
    ) -> dict[str, JsonValue]:
        fact = details.get("normalized_evidence")
        if (isinstance(fact, dict) and details.get("active") is True and fact.get("fact")
                and details.get("epoch_match") != "HISTORICAL" and fact.get("evidence_id") in in_context):
            refs = [fact["evidence_id"]]
        elif self._pending:
            current = {
                identity: self.receipts[identity] for identity in self._substantive_receipts
                if identity in in_context and self.delivered_answer_receipts(identity)
            }
            matches = [
                next((identity for identity, receipt in current.items() if receipt.covers(window)), None)
                for window in self._pending.values()
            ]
            if None in matches:
                return {}
            refs = ["receipt:" + identity for identity in dict.fromkeys(matches)]
        else:
            return {}
        return {
            "status": "REUSED", "material_refs": refs, "already_delivered": True, "new_coverage": False,
            "next_step": "Cite the applicable material in an assessment or investigate a different unresolved question.",
        }

    def _progress(
        self, op: str, key: str, offset: int, index: int, details: dict[str, JsonValue],
    ) -> bool:
        if op == "retain":
            return details["created"] is True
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
    ) -> tuple[
        tuple[tuple[ObservationRecord, RawOutputRef], ...], EvidenceSpan | None, Receipt | None,
    ]:
        inner = action.root
        targets: tuple[tuple[str, OutputStream], ...]
        span = None
        receipt = None
        if isinstance(inner, RetainEvidenceAction):
            receipt = self.receipts.get(inner.receipt_id)
            if receipt is None:
                raise ContractViolation("EVIDENCE_RECEIPT_NOT_DELIVERED")
            targets = ((receipt.observation_id, receipt.stream),)
        elif isinstance(inner, InspectMaterialAction):
            _, observation_id, span = self._inspect(inner)
            if observation_id is None:
                raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            return self._inspect_raw_sources(inner, observation_id, span), span, None
        else:
            assert isinstance(inner, (ReadEvidenceAction, SearchEvidenceAction, SelectStructureAction))
            targets = tuple((oid, inner.stream) for oid in inner.observation_ids)
        sources = tuple(
            self._raw_ref(oid, stream) for oid, stream in targets
        )
        return sources, span, receipt

    def _inspect_raw_sources(
        self, action: InspectMaterialAction, observation_id: str, span: EvidenceSpan | None,
    ) -> tuple[tuple[ObservationRecord, RawOutputRef], ...]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        row, raw_ref = self._raw_ref(observation_id, span.stream if span else action.stream or "stdout")
        return ((row, raw_ref),)

    def _read(
        self, action: EvidenceAction, key: str,
        sources: tuple[tuple[ObservationRecord, RawOutputRef], ...],
        span: EvidenceSpan | None, receipt: Receipt | None,
        index: int, offset: int, capacity: int, account: Callable[[int], None],
    ) -> tuple[dict[str, JsonValue], int, EvidenceSpan | None]:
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
            }, used, None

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
            }, text_bytes, None

        if receipt:
            assert isinstance(inner, RetainEvidenceAction)
            if (ref != receipt.raw_ref or self._epoch(row) != receipt.epoch_match
                    or tuple(row.payload.get(key) for key in ContextEpochs.model_fields) != receipt.epochs):
                raise ContractViolation("EVIDENCE_RECEIPT_SOURCE_CHANGED")
            start, end = inner.byte_range or (receipt.start, receipt.end)
            if not receipt.start <= start < end <= receipt.end or end - start > 2048:
                raise ContractViolation("EVIDENCE_RETAIN_RANGE_NOT_DELIVERED")
            original = read(byte_range=(receipt.start, receipt.end))
            if (ref.digest != receipt.blob_digest
                    or sha256(original.data).hexdigest() != receipt.slice_digest):
                raise ContractViolation("EVIDENCE_RECEIPT_CONTENT_CHANGED")
            data = original.data[start-receipt.start:end-receipt.start]
            # A selected subrange must align to actual UTF-8 text boundaries.
            try:
                selected_text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ContractViolation("EVIDENCE_RETAIN_TEXT_BOUNDARY") from exc
            digest = sha256(data).hexdigest()
            span_id = self._span_identity(
                replace(receipt, start=start, end=end, slice_digest=digest),
            )
            candidate = EvidenceSpan(
                span_id=span_id, observation_id=row.observation_id, stream=ref.stream,
                start_byte=start, end_byte=end, blob_digest=ref.digest, slice_digest=digest,
                retained_by=self.actor, receipt_id=inner.receipt_id,
            )
            details: dict[str, JsonValue] = {
                "_retained_substantive": _substantive_text(selected_text),
            }
            if self.project_retained_text:
                if len(data) <= capacity:
                    details["retained_text"] = selected_text
                    return details, len(data), candidate
                details["retained_text_omitted"] = True
            return details, 0, candidate

        if span:
            window = read(byte_range=(span.start_byte, span.end_byte))
            if sha256(window.data).hexdigest() != span.slice_digest:
                raise ContractViolation("EVIDENCE_SPAN_DIGEST_MISMATCH")
        elif isinstance(inner, InspectMaterialAction):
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
        elif isinstance(inner, InspectMaterialAction) and span is None and receipt is None:
            end = min(ref.captured_bytes, MAX_WINDOW_BYTES)
        if result["end_byte"] < end:
            details.update(status="PARTIAL", code="RAW_RANGE_INCOMPLETE",
                           undelivered_ranges=[[result["end_byte"], end]])
        return details, used, None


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
