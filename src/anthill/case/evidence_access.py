"""Bounded, shared access to committed Case material for one Agent invocation."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps, loads
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    QuestionActionLink,
    QuestionInvestigationResult,
)
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence_access import (
    EvidenceAction,
    EvidenceSpan,
    GetEvidenceAction,
    GetRelationAction,
    ListRelationsAction,
    ReadEvidenceAction,
    ReconstructPathAction,
    RetainEvidenceAction,
    SearchEvidenceAction,
    SelectedEvidenceAction,
)
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.paths import PathGoal, PathResult
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputWindow
from anthill.network.relation_projection import RelationProjection

ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: 64,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    BudgetResource.MODEL_RAW_BYTES: 128 * 1024,
}
_TEXT_OPERATIONS = {"search", "read", "retain", "selected"}
_ACCESS_ERRORS = (BudgetExceeded, PermissionDenied, ContractViolation, UnsupportedCapability)


@dataclass(frozen=True, slots=True)
class Receipt:
    observation_id: str
    stream: OutputStream
    start: int
    end: int
    blob_digest: str
    slice_digest: str

    def audit(self, identity: str) -> dict[str, JsonValue]:
        return {
            "receipt_id": identity, "observation_id": self.observation_id, "stream": self.stream,
            "start_byte": self.start, "end_byte": self.end, "blob_digest": self.blob_digest,
            "slice_digest": self.slice_digest,
        }


def _retained_span_id(case_id: str, receipt: Receipt) -> str:
    return "span:" + sha256(dumps([
        case_id, receipt.observation_id, receipt.stream,
        receipt.start, receipt.end, receipt.slice_digest,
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
        permits_raw: Callable[[ObservationRecord], bool] | None = None,
        project_retained_text: bool = False,
        carry_delivered_text: bool = False,
        availability: Callable[[BudgetResource], int] | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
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
        self.path_query = path_query
        self.permits_observation = permits_observation
        self.permits_raw = permits_raw
        self.project_retained_text = project_retained_text
        self.carry_delivered_text = carry_delivered_text
        self.available = availability or budget.available
        self.observation_is_fresh = observation_is_fresh
        self._substantive_receipts: set[str] = set()
        self._delivered_text: dict[str, str] = {}
        self._delivered_reads: dict[str, set[str]] = {}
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
        self._prepared_redelivery: tuple[str, dict[str, JsonValue], int] | None = None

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
        case = self.case()
        with self.store.transaction(write=False) as tx:
            span = tx.span(case.case_id, span_id)
        if span is None:
            raise ContractViolation("EVIDENCE_SPAN_NOT_COMMITTED")
        _, ref = self._raw_ref(span.observation_id, span.stream)
        if ref.digest != span.blob_digest:
            raise ContractViolation("EVIDENCE_SPAN_SOURCE_CHANGED")
        return span

    def _admits(self, row: ObservationRecord) -> bool:
        return self.permits_observation is None or self.permits_observation(row)

    def _raw_ref(
        self, observation_id: str, stream: OutputStream,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        row, ref = self.store.authorized_raw_ref(self.case(), observation_id, stream)
        if not self._admits(row) or (self.permits_raw is not None and not self.permits_raw(row)):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        return row, ref

    def archived_stdout_hint(self, observation_id: str) -> dict[str, JsonValue] | None:
        """Describe a reusable stream through the same authorization as a window read."""
        if not self.allow_text:
            return None
        try:
            _, ref = self._raw_ref(observation_id, "stdout")
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return None
        if not ref.capture_complete or not ref.captured_bytes:
            return None
        return {
            "observation_ids": [observation_id],
            "stream": ref.stream,
            "captured_bytes": ref.captured_bytes,
        }

    def delivered_span(self, span_id: str, *, substantive: bool = False) -> bool:
        span = self.visible_span(span_id)
        if span is None:
            return False
        row, _ = self._raw_ref(span.observation_id, span.stream)
        return self._epoch(row) != "HISTORICAL" and self._delivered(span, row, substantive)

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

    def assessment_span_source(self, span_id: str) -> ObservationRecord | None:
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
            span = self._span(span_id)
            row, _ = self._raw_ref(span.observation_id, span.stream)
            if not self._delivered(span, row, substantive=True):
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

    def delivered_answer_receipts(self, ref: str) -> tuple[str, ...]:
        """Resolve a reference to actual, substantive windows delivered to this actor."""
        if not self.allow_text:
            return ()
        allowed = []
        for identity, receipt in reversed(self.receipts.items()):
            canonical = f"receipt:{identity}"
            if ref not in {identity, canonical, receipt.observation_id} or (
                identity not in self._substantive_receipts or receipt.stream != "stdout"
            ):
                continue
            try:
                row, blob = self._raw_ref(receipt.observation_id, receipt.stream)
            except (ContractViolation, PermissionDenied, UnsupportedCapability):
                continue
            if (
                row.status is ObservationStatus.SUCCEEDED and self._epoch(row) != "HISTORICAL"
                and blob.digest == receipt.blob_digest
            ):
                allowed.append(canonical)
                if len(allowed) == 8:
                    break
        return tuple(allowed)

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
        span_id = _retained_span_id(self.case().case_id, receipt)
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

    def carried_windows(
        self, feedback: dict[str, JsonValue] | None, *, require_distinct_devices: bool = False,
    ) -> list[dict[str, JsonValue]]:
        """Include recent delivered excerpts from distinct sources under the raw byte limit."""
        supplied = (feedback or {}).get("windows", [])
        current = [
            window for window in supplied
            if isinstance(window, dict) and isinstance(window.get("text"), str)
        ] if isinstance(supplied, list) else []
        seen = {window["observation_id"] for window in current}
        capacity = self.available(BudgetResource.MODEL_RAW_BYTES) - sum(
            len(str(window["text"]).encode()) for window in current
        )
        delivered = [
            locator for locator in self.delivered_windows()
            if locator["receipt_id"] in self._delivered_text
        ]
        if len(seen | {locator["observation_id"] for locator in delivered}) < 2:
            return []
        if require_distinct_devices:
            devices = {window["device"] for window in delivered}
            for window in current:
                try:
                    row, _ = self._raw_ref(str(window["observation_id"]), "stdout")
                except _ACCESS_ERRORS:
                    continue
                devices.add(row.device)
            if len(devices) < 2:
                return []
        windows: list[dict[str, JsonValue]] = []
        for locator in delivered:
            identity = str(locator["receipt_id"])
            source = locator["observation_id"]
            text = self._delivered_text.get(identity)
            if text is None or source in seen or len(text.encode()) > capacity:
                continue
            windows.append({**locator, "text": text})
            seen.add(source)
            capacity -= len(text.encode())
            if len(windows) == 3:
                break
        return windows

    def dispatch_carried_windows(
        self, invocation: str, windows: list[dict[str, JsonValue]],
    ) -> None:
        if not windows:
            return
        for window in windows:
            if not self.delivered_answer_receipts(str(window["receipt_id"])):
                raise PermissionDenied("CARRIED_WINDOW_NO_LONGER_AVAILABLE")
        quota = {BudgetResource.MODEL_RAW_BYTES: sum(
            len(str(window["text"]).encode()) for window in windows
        )}
        call = invocation + ":carried"
        self.budget.reserve(call, quota)
        self.budget.commit(call, quota)
        self.trace.append("evidence_windows_carried", {
            "actor": self.actor, "invocation": invocation,
            "receipt_ids": [window["receipt_id"] for window in windows],
            "raw_bytes": quota[BudgetResource.MODEL_RAW_BYTES],
        }, commit=self.persist_budget)

    def delivered_windows(self) -> list[dict[str, JsonValue]]:
        """Project bounded locators for your already delivered, reusable raw windows."""
        windows: list[dict[str, JsonValue]] = []
        for identity, receipt in reversed(self.receipts.items()):
            if self.delivered_answer_receipts(identity):
                row, _ = self._raw_ref(receipt.observation_id, receipt.stream)
                windows.append({
                    "receipt_id": identity, "device": row.device, "operation": row.operation,
                    "observation_id": receipt.observation_id,
                    "stream": receipt.stream,
                    "start_byte": receipt.start,
                    "end_byte": receipt.end,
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

    def remaining(self) -> dict[str, JsonValue]:
        return {key.value: self.available(key) for key in ACCESS_LIMITS}

    @property
    def rejection_code(self) -> str | None:
        feedback = self._feedback or {}
        code = feedback.get("code")
        return code if feedback.get("status") == "REJECTED" and isinstance(code, str) else None

    def take_feedback(self) -> dict[str, JsonValue] | None:
        feedback, self._feedback = self._feedback, None
        return feedback

    def discard_feedback(self) -> None:
        self._pending.clear()
        self._feedback = None
        self._feedback_origin = None
        self._feedback_raw_ref = None
        self._prepared_redelivery = None

    def prepare_delivery(
        self, feedback: dict[str, JsonValue], invocation: str, redelivery: bool,
    ) -> dict[str, JsonValue]:
        """Refresh an acquired projection without executing its EvidenceAction again."""
        if feedback.get("status") != "OK":
            prepared = {**feedback, "remaining": self.remaining()}
            if redelivery:
                self._prepared_redelivery = invocation, prepared, 0
            return prepared
        quota: dict[BudgetResource, int] = {}
        spent: dict[BudgetResource, int] = {}
        size = 0
        try:
            origin = self._feedback_origin
            if origin is None or origin[0] != self.case().case_id:
                raise PermissionDenied("EVIDENCE_FEEDBACK_CASE_CHANGED")
            _, action, key, offset = origin
            inner = action.root
            if inner.operation in _TEXT_OPERATIONS:
                result, size = self._prepare_raw_delivery(
                    action, feedback, invocation, quota, spent, redelivery=redelivery,
                )
            elif not redelivery:
                result = dict(feedback)
            elif isinstance(inner, GetEvidenceAction):
                result = self._normalized(inner.evidence_id)
            elif inner.operation == "list_observations":
                result = self._inventory(action, key, offset)
            elif isinstance(inner, (GetRelationAction, ListRelationsAction)):
                result = self._relation(action, key, offset)
            else:
                raise ContractViolation("EVIDENCE_FEEDBACK_REVALIDATION_UNAVAILABLE")
        except _ACCESS_ERRORS as exc:
            self._pending.clear()
            result, size = {"status": "REJECTED", "code": _access_code(exc)}, 0
        finally:
            if quota:
                self.budget.commit(invocation + ":scan", spent)
        prepared: dict[str, JsonValue] = {
            "operation": feedback.get("operation"), "status": "OK", **result,
            "remaining": self.remaining(),
        }
        if redelivery:
            self._prepared_redelivery = invocation, prepared, size
            if spent or prepared["status"] == "REJECTED":
                self.trace.append("evidence_feedback_revalidated", {
                    "actor": self.actor, "invocation": invocation,
                    "operation": prepared["operation"], "status": prepared["status"],
                    "code": prepared.get("code"),
                    "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
                }, commit=self.persist_budget)
        return prepared

    def dispatch_redelivery(self, invocation: str) -> None:
        if self._prepared_redelivery is None:
            return
        prepared_id, feedback, size = self._prepared_redelivery
        if prepared_id != invocation:
            raise ContractViolation("EVIDENCE_FEEDBACK_INVOCATION_MISMATCH")
        self._prepared_redelivery = None
        if size:
            quota = {BudgetResource.MODEL_RAW_BYTES: size}
            self.budget.reserve(invocation + ":raw", quota)
            self.budget.commit(invocation + ":raw", quota)
        self.trace.append("evidence_feedback_redelivery", {
            "actor": self.actor, "invocation": invocation, "operation": feedback["operation"],
            "status": feedback["status"], "code": feedback.get("code"), "raw_bytes": size,
            "receipt_ids": list(self._pending), "remaining": self.remaining(),
        }, commit=self.persist_budget)

    def _prepare_raw_delivery(
        self, action: EvidenceAction, feedback: dict[str, JsonValue], invocation: str,
        quota: dict[BudgetResource, int], spent: dict[BudgetResource, int], *, redelivery: bool,
    ) -> tuple[dict[str, JsonValue], int]:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        sources, span, _ = self._sources(action)
        original = self._feedback_raw_ref
        source = next((pair for pair in sources if pair[1] == original
                       and pair[0].observation_id == self._feedback_observation_id(feedback)), None)
        if source is None:
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        row, ref = source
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
            ):
                raise ContractViolation("EVIDENCE_FEEDBACK_SOURCE_CHANGED")
            if isinstance(action.root, SelectedEvidenceAction) and span is not None and (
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
        if not redelivery:
            return result, 0
        size = sum(len(text.encode()) for _, _, text, _ in ranges)
        if size > self.available(BudgetResource.MODEL_RAW_BYTES):
            raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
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
        return result, size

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

    def delivered(self, feedback: object, invocation: str) -> None:
        """Acknowledge only windows in an actual, successful StructuredModel invocation."""
        if not isinstance(feedback, dict):
            return
        windows = feedback.get("windows")
        if not isinstance(windows, list):
            return
        for window in windows:
            if not isinstance(window, dict):
                continue
            identity = window.get("receipt_id")
            if not isinstance(identity, str) or identity not in self._pending:
                continue
            receipt = self._pending.pop(identity)
            text = window.get("text")
            if (
                not isinstance(text, str)
                or window.get("observation_id") != receipt.observation_id
                or window.get("stream") != receipt.stream
                or (window.get("start_byte"), window.get("end_byte"))
                != (receipt.start, receipt.end)
                or sha256(text.encode()).hexdigest() != receipt.slice_digest
            ):
                continue
            substantive = _substantive_text(text)
            self.trace.append("evidence_window_delivered", {
                **receipt.audit(identity), "actor": self.actor, "invocation": invocation,
                "case_revision": self.case().revision, "substantive": substantive,
            })
            self.receipts[identity] = receipt
            if substantive:
                self._substantive_receipts.add(identity)
                if len(text.encode()) <= 2048 and self.carry_delivered_text:
                    self._delivered_text[identity] = text
                    origin = self._feedback_origin
                    if origin is not None and origin[1].operation == "read":
                        key = origin[1].model_dump_json(exclude_defaults=True)
                        self._delivered_reads.setdefault(key, set()).add(identity)

    def reuse_delivered_read(self, action: EvidenceAction) -> bool:
        if action.operation != "read":
            return False
        refs = self._delivered_reads.get(action.model_dump_json(exclude_defaults=True))
        if not refs:
            return False
        carried = [
            {key: value for key, value in window.items() if key != "text"}
            for window in self.carried_windows(None) if window["receipt_id"] in refs
        ]
        if not carried:
            return False
        self._feedback = {
            "operation": "read", "status": "REJECTED", "code": "EVIDENCE_WINDOW_ALREADY_DELIVERED",
            "delivered_windows": carried, "new_observation": False,
            "guidance": "Use the carried window as basis or investigate a different missing property.",
            "remaining": self.remaining(),
        }
        self.trace.append("evidence_read_reused", {"actor": self.actor, **self._feedback})
        return True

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
                row.observation_id, ref.stream, window.start_byte, end,
                ref.digest, sha256(data).hexdigest(),
            )
        return {
            "observation_id": row.observation_id, "stream": ref.stream, "text": text,
            "start_byte": window.start_byte, "end_byte": end,
            "start_line": window.start_line, "receipt_id": receipt,
            "truncated": ref.truncated, "capture_complete": ref.capture_complete,
            "epoch_match": self._epoch(row),
            "next_byte": end if end < ref.captured_bytes else None,
            "window_limited": len(data) < len(window.data) or len(data) == MAX_WINDOW_BYTES,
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
            evidence = tx.evidence(case.case_id)[:12]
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

    def _normalized(self, evidence_id: str) -> dict[str, JsonValue]:
        case = self.case()
        with self.store.transaction(write=False) as tx:
            row = next(
                (item for item in tx.evidence(case.case_id, include_invalid=True)
                 if item.evidence_id == evidence_id), None,
            )
            if row is None:
                raise ContractViolation("NORMALIZED_EVIDENCE_NOT_FOUND")
            origin = tx.observation(case.case_id, row.observation_id)
            active = not tx.invalidations(case.case_id, row.evidence_id)
        if origin is None or origin.request is None or not self._admits(origin):
            raise ContractViolation("NORMALIZED_EVIDENCE_SOURCE_UNAVAILABLE")
        ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations),
        ).check(case.task, origin.request)
        data = row.model_dump(mode="json", exclude={"fact"})
        # Bound the existing normalized fact projection separately from raw text.
        fact = row.fact
        if len(dumps(fact, ensure_ascii=False).encode()) <= MAX_WINDOW_BYTES:
            data["fact"] = fact
        else:
            data["fact_omitted"] = True
        return {"normalized_evidence": data, "active": active, "epoch_match": self._epoch(origin)}

    def _relation(self, action: EvidenceAction, key: str, offset: int) -> dict[str, JsonValue]:
        if self.relations is None:
            raise ContractViolation("RELATION_ACCESS_UNAVAILABLE")
        projection = self.relations()
        inner = action.root
        if isinstance(inner, ListRelationsAction):
            page = projection.inventory(
                device=inner.device, relation_type=inner.relation_type, offset=offset,
            )
            return {
                "relation_inventory": [row for row in page[:12]],
                "next_cursor": self._cursor(key, 0, offset + 12) if len(page) > 12 else None,
            }
        assert isinstance(inner, GetRelationAction)
        detail = projection.detail(inner.relation_ref, offset)
        if detail is None:
            raise ContractViolation("RELATION_NOT_AVAILABLE")
        next_offset = offset + 4
        more = (
            detail.record_count > next_offset or detail.omitted_conflicts > 0
            or detail.omitted_compositions > 0 or detail.omitted_selected_authority_refs > 0
        )
        cursor = self._cursor(key, 0, next_offset) if more else None
        return {"relation_group": detail.model_dump(mode="json"), "next_cursor": cursor}

    def source_observation_refs(self, action: EvidenceAction) -> tuple[str, ...]:
        """Find a continuation's sources without executing or disclosing material."""
        inner = action.root
        if isinstance(inner, RetainEvidenceAction):
            receipt = self.receipts.get(inner.receipt_id)
            return (receipt.observation_id,) if receipt is not None else ()
        if isinstance(inner, SelectedEvidenceAction):
            span = self.visible_span(inner.span_id)
            return (span.observation_id,) if span is not None else ()
        return tuple(getattr(inner, "observation_ids", ()))

    def execute(
        self, action: EvidenceAction, *,
        question: QuestionActionLink | None = None,
        record_question_result: Callable[[QuestionInvestigationResult], None] | None = None,
    ) -> bool:
        """Stage model feedback. Return whether the action revealed new material."""
        inner = action.root
        op = inner.operation
        spent: dict[BudgetResource, int] = {}
        call = uuid4().hex
        key = sha256(action.model_dump_json(exclude={"cursor"}).encode()).hexdigest()
        self.discard_feedback()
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
            if self.available(BudgetResource.EVIDENCE_ACCESS) < 1:
                raise BudgetExceeded("EVIDENCE_ACCESS_EXHAUSTED")
            spent = {BudgetResource.EVIDENCE_ACCESS: 1}
            quota = dict(spent)
            sources: tuple[tuple[ObservationRecord, RawOutputRef], ...] = ()
            span = receipt = None
            capacity = 0
            if op in _TEXT_OPERATIONS:
                sources, span, receipt = self._sources(action)
                _, ref = sources[index]
                current_digests = tuple(item.digest for _, item in sources)
                if digests and current_digests != digests:
                    raise ContractViolation("EVIDENCE_CURSOR_SOURCE_CHANGED")
                if ref.captured_bytes > self.available(BudgetResource.ARCHIVE_SCAN_BYTES):
                    raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                if ref.captured_bytes:
                    quota[BudgetResource.ARCHIVE_SCAN_BYTES] = ref.captured_bytes
                capacity = min(
                    MAX_WINDOW_BYTES, self.available(BudgetResource.MODEL_RAW_BYTES),
                )
                if op != "retain":
                    if not capacity or (span and capacity < span.end_byte - span.start_byte):
                        raise BudgetExceeded("MODEL_RAW_BYTES_EXHAUSTED")
                    quota[BudgetResource.MODEL_RAW_BYTES] = capacity
                elif self.project_retained_text and capacity:
                    quota[BudgetResource.MODEL_RAW_BYTES] = capacity
            candidate = None
            path = None
            details: dict[str, JsonValue]
            self.budget.reserve(call, quota)
            try:
                if sources:
                    def account(count: int) -> None:
                        if count:
                            spent[BudgetResource.ARCHIVE_SCAN_BYTES] = count

                    details, size, candidate = self._read(
                        action, key, sources, span, receipt, index, offset, capacity, account,
                    )
                    if size:
                        spent[BudgetResource.MODEL_RAW_BYTES] = size
                elif op == "list_observations":
                    details = self._inventory(action, key, offset)
                elif isinstance(inner, ReconstructPathAction):
                    if self.path_query is None:
                        raise ContractViolation("PATH_QUERY_UNAVAILABLE")
                    path = self.path_query(inner.path_goal)
                    details = {"path_result": path.model_dump(mode="json", exclude_defaults=True)}
                elif isinstance(inner, (GetRelationAction, ListRelationsAction)):
                    details = self._relation(action, key, offset)
                else:
                    assert isinstance(inner, GetEvidenceAction)
                    details = self._normalized(inner.evidence_id)
            finally:
                self.budget.commit(call, spent)

            substantive = details.pop("_retained_substantive", False)
            event: dict[str, JsonValue] = {
                "operation": op, "status": "OK", "actor": self.actor, "action_id": call,
                "usage": {key.value: value for key, value in spent.items()},
                "windows": [r.audit(identity) for identity, r in self._pending.items()],
                "observation_ids": list(getattr(inner, "observation_ids", ())),
                "span_id": getattr(inner, "span_id", None), "case_revision": self.case().revision,
                "relation_ref": getattr(inner, "relation_ref", None),
            }

            if path is not None:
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

            question_result = None
            if question is not None:
                normalized = details.get("normalized_evidence")
                question_result = QuestionInvestigationResult(
                    link=question, outcome="EXECUTED", status="OK",
                    observation_refs=((sources[index][0].observation_id,) if sources else ())
                    or ((str(normalized["observation_id"]),) if isinstance(normalized, dict) else ()),
                    evidence_refs=(inner.evidence_id,) if isinstance(inner, GetEvidenceAction) else (),
                    span_refs=(span.span_id,) if span else (),
                    requires_disposition=(
                        isinstance(normalized, dict) and details.get("active") is True
                        and details.get("epoch_match") != "HISTORICAL"
                    ) or (
                        op in {"read", "selected"} and any(
                            isinstance(window, dict) and isinstance(window.get("text"), str)
                            and _substantive_text(window["text"])
                            for window in (details.get("windows") or [])
                        )
                    ),
                )
                event["question_result"] = question_result.model_dump(mode="json")

            def commit(tx: DomainTransaction) -> None:
                nonlocal question_result
                if candidate is not None:
                    saved, created = tx.retain_span(self.case().case_id, candidate)
                    details.update(span=saved.model_dump(mode="json"), created=created)
                    event.update(span_id=saved.span_id, receipt_id=candidate.receipt_id,
                                 created=created)
                    if question_result is not None:
                        question_result = question_result.model_copy(
                            update={"span_refs": (saved.span_id,)},
                        )
                        event["question_result"] = question_result.model_dump(mode="json")
                self.persist_budget(tx)

            self.trace.append("evidence_access", event, commit=commit)
            if question_result is not None and record_question_result is not None:
                record_question_result(question_result)
            if candidate is not None:
                self._retained_deliveries[candidate.span_id] = substantive is True
        except _ACCESS_ERRORS as exc:
            self.discard_feedback()
            code = _access_code(exc)
            self._feedback = {
                "operation": op, "status": "REJECTED", "code": code,
                "remaining": self.remaining(),
            }
            event = {
                **self._feedback, "actor": self.actor, "action_id": call,
                "usage": {
                    key.value: value for key, value in self.budget.completed.get(call, {}).items()
                },
            }
            if question is not None:
                question_result = QuestionInvestigationResult(
                    link=question, outcome="REJECTED", status="REJECTED", error_code=code,
                )
                event["question_result"] = question_result.model_dump(mode="json")
            self.trace.append("evidence_access", event, commit=self.persist_budget)
            if question is not None and record_question_result is not None:
                record_question_result(question_result)
            return False

        self._feedback_origin = self.case().case_id, action, key, offset
        self._feedback_raw_ref = sources[index][1] if sources else None
        self._feedback = {
            "operation": op, "status": "OK", **details, "remaining": self.remaining(),
        }
        if op in {"retain", "selected"} and isinstance(event["span_id"], str):
            self.used_spans.add(event["span_id"])
        progress = self._progress(op, key, offset, index, details)
        return progress

    def _progress(
        self, op: str, key: str, offset: int, index: int, details: dict[str, JsonValue],
    ) -> bool:
        if op == "retain":
            return details["created"] is True
        if op == "reconstruct_path":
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
        if op in {"read", "search", "selected"} and self._pending:
            markers = [
                (row.observation_id, row.stream, row.start, row.end)
                for row in self._pending.values()
            ]
        else:
            markers = [(op, key, offset, index)]
        novel = False
        for marker in markers:
            if isinstance(marker[1], str) and marker[1] in {"stdout", "stderr"}:
                oid, stream, start, end = marker
                covered = any(
                    len(old) == 4 and old[:2] == (oid, stream)
                    and isinstance(old[2], int) and isinstance(old[3], int)
                    and old[2] <= start <= end <= old[3]
                    for old in self._presented
                )
            else:
                covered = marker in self._presented
            novel |= not covered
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
        elif isinstance(inner, SelectedEvidenceAction):
            span = self._span(inner.span_id)
            targets = ((span.observation_id, span.stream),)
        else:
            assert isinstance(inner, (ReadEvidenceAction, SearchEvidenceAction))
            targets = tuple((oid, inner.stream) for oid in inner.observation_ids)
        sources = tuple(
            self._raw_ref(oid, stream) for oid, stream in targets
        )
        return sources, span, receipt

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

        if isinstance(inner, SearchEvidenceAction):
            needle = inner.query.encode()
            start, end = inner.byte_range or (0, ref.captured_bytes)
            start = offset if inner.cursor and offset else start
            page = self.store.search_raw_output(
                self.case(), row.observation_id, ref.stream, needle, start, end, account=account,
            )
            text_bytes = 0
            windows: list[JsonValue] = []
            for match, window in page.windows:
                result, used = self._window(row, ref, window, capacity - text_bytes)
                result.update(match_start=match, match_end=match + len(needle))
                windows.append(result)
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
            }, text_bytes, None

        if receipt:
            assert isinstance(inner, RetainEvidenceAction)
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
            span_id = _retained_span_id(
                self.case().case_id, replace(receipt, start=start, end=end, slice_digest=digest),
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

        structure_meta: dict[str, JsonValue] = {}
        if span:
            window = read(byte_range=(span.start_byte, span.end_byte))
            if sha256(window.data).hexdigest() != span.slice_digest:
                raise ContractViolation("EVIDENCE_SPAN_DIGEST_MISMATCH")
        elif isinstance(inner, ReadEvidenceAction) and inner.byte_range:
            window = read(byte_range=inner.byte_range)
        else:
            assert isinstance(inner, ReadEvidenceAction)
            if (mode := inner.structure_mode) == "config_block" or mode == "json_object":
                assert inner.line is not None
                probe, target, plain = self.store.read_raw_line_windows(
                    self.case(), row.observation_id, ref.stream, line=inner.line,
                    contexts=((max(inner.before, 20), max(inner.after, 40)),
                              (0, 0), (inner.before, inner.after)),
                    account=account,
                )
                window, fallback = self._structured_window(
                    probe, target, plain, mode=mode, capacity=capacity,
                )
                structure_meta = {
                    "structure_mode": inner.structure_mode,
                    "structure_fallback": fallback,
                }
            else:
                window = read(line=inner.line, before=inner.before, after=inner.after)
        result, used = self._window(row, ref, window, capacity)
        if structure_meta:
            result.update(structure_meta)
        return {"windows": [result], "span_id": getattr(inner, "span_id", None),
                "verified_bytes": ref.captured_bytes}, used, None

    @staticmethod
    def _structured_window(
        probe: RawOutputWindow,
        target: RawOutputWindow,
        plain: RawOutputWindow,
        *,
        mode: Literal["config_block", "json_object"],
        capacity: int,
    ) -> tuple[RawOutputWindow, bool]:
        """Expand a bounded structural window while preserving exact raw archive coordinates."""
        rel_target = target.start_byte - probe.start_byte
        assert probe.start_line is not None
        raw = probe.data
        if not (0 <= rel_target < len(raw)):
            return plain, True

        if mode == "config_block":
            lines = raw.splitlines(keepends=True)
            offsets: list[tuple[int, int, bytes]] = []
            pos = 0
            for ln in lines:
                offsets.append((pos, pos + len(ln), ln))
                pos += len(ln)
            target_idx = next(
                (i for i, (s, e, _) in enumerate(offsets) if s <= rel_target < e), None
            )
            if target_idx is None:
                return plain, True

            def _is_top_header(ln: bytes) -> bool:
                stripped = ln.rstrip(b"\r\n")
                return bool(stripped) and stripped != b"!" and not stripped[:1].isspace()

            start_idx = target_idx
            while start_idx > 0 and not _is_top_header(offsets[start_idx][2]):
                if offsets[start_idx][2].strip() == b"!":
                    break
                start_idx -= 1
            if not _is_top_header(offsets[start_idx][2]):
                return plain, True

            end_idx = target_idx + 1
            while end_idx < len(offsets):
                ln = offsets[end_idx][2]
                if ln.strip() == b"!" or _is_top_header(ln):
                    break
                end_idx += 1
            s_byte = offsets[start_idx][0]
            e_byte = offsets[end_idx - 1][1]
            if 0 < e_byte - s_byte <= capacity:
                return replace(
                    probe,
                    start_byte=probe.start_byte + s_byte,
                    start_line=probe.start_line + start_idx,
                    data=raw[s_byte:e_byte],
                ), False
            return plain, True

        # mode == "json_object"
        open_pos = rel_target
        while open_pos >= 0 and raw[open_pos : open_pos + 1] not in {b"{", b"["}:
            open_pos -= 1
        if open_pos < 0:
            return plain, True
        open_ch = raw[open_pos : open_pos + 1]
        close_ch = b"}" if open_ch == b"{" else b"]"
        depth = 0
        in_str = False
        escaped = False
        end_pos = None
        for idx in range(open_pos, len(raw)):
            ch = raw[idx : idx + 1]
            if escaped:
                escaped = False
                continue
            if ch == b"\\" and in_str:
                escaped = True
                continue
            if ch == b'"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    end_pos = idx + 1
                    break
        if end_pos is not None and 0 < end_pos - open_pos <= capacity:
            prefix_lines = raw[:open_pos].count(b"\n")
            return replace(
                probe,
                start_byte=probe.start_byte + open_pos,
                start_line=probe.start_line + prefix_lines,
                data=raw[open_pos:end_pos],
            ), False
        return plain, True


def _substantive_text(text: str) -> bool:
    try:
        pending = [loads(text)]
    except RecursionError:
        return False
    except ValueError:
        return any(not char.isspace() and char not in '[]{},:"' for char in text)
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif value not in ("", None):
            return True
    return False


def _access_code(exc: Exception) -> str:
    # Only fixed/typed reason codes leave the Host. Never echo output or search terms.
    reason = str(exc)
    if reason.isascii() and reason.replace("_", "").isalnum() and len(reason) <= 96:
        return reason
    if isinstance(exc, PermissionDenied):
        return "EVIDENCE_ACCESS_DENIED"
    if isinstance(exc, BudgetExceeded):
        return "EVIDENCE_ACCESS_BUDGET"
    return "EVIDENCE_ACCESS_REJECTED"
