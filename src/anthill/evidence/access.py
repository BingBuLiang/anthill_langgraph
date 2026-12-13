"""One grantee's authoritative source checks, receipts and archived evidence."""

from collections.abc import Callable, Collection
from dataclasses import replace
from hashlib import sha256
from json import dumps
from re import fullmatch
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.records import CaseRecord
from anthill.evidence.epochs import ContextEpochs, current_epochs
from anthill.host.resources import BudgetResource
from anthill.evidence.status import ObservationStatus
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.errors import UnsupportedCapability
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.agents.inspection import EvidenceAction
from anthill.evidence.excerpts import EvidenceQuote, EvidenceSpan
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.evidence.observation_records import ObservationRecord, OutputStream, RawOutputRef
from anthill.topology.relations import RouteObservation
from anthill.evidence.access_errors import _ACCESS_ERRORS, _access_code
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.citations import merge_ranges
from anthill.evidence.coverage import range_gaps
from anthill.evidence.ledger import InvalidationKind
from anthill.evidence.observation_records import observation_version_scope
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id
from anthill.evidence.references import ReferenceIssue, require_reference, resolve_evidence
from anthill.evidence.topology_sources import topology_source_lookup
from anthill.host.budget import BudgetLedger
from anthill.host.permissions import ReadPermissionPolicy
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.cli_topology import (
    archived_cli_source,
    scoped_public_ipv4_route,
)
from anthill.network.raw_outputs import (
    MAX_CAPTURE_BYTES,
    MAX_WINDOW_BYTES,
    RawOutputError,
    RawOutputWindow,
)
from anthill.network.route_projection import (
    LOC_RIB_PROJECTION_VERSION,
    ROUTE_PROJECTION_VERSIONS,
    project_loc_rib_route,
    project_peer_route,
    route_projection_version,
)
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT



def archive_source(tx, case_id, oid, *, expected_epochs=None):
    """Resolve a lawful, current stdout capture, without asserting delivery of its contents."""
    case = tx.get(case_id)
    row = tx.observation(case_id, oid)
    if (row is None or row.request is None or not row.matches_request(row.request)
            or not capture_within_projection(row)):
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    ReadPermissionPolicy.for_task(case.task).check(case.task, row.request)
    epochs = current_epochs(tx, case_id)
    if expected_epochs is not None and epochs != expected_epochs:
        raise PermissionDenied("ARCHIVE_SOURCE_STALE")
    if tx.invalidations(case_id, f"ev:{oid}:raw-cli") or any(
        value is not None and row.payload.get(name) != value
        for name, value in epochs.model_dump().items()
    ):
        raise PermissionDenied("ARCHIVE_SOURCE_STALE")
    ref = next((item for item in row.raw_output_refs if item.stream == "stdout"), None)
    if ref is None or not 0 < ref.captured_bytes <= MAX_CAPTURE_BYTES:
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    return ref


def prepare_archive_search(tx, case_id, actor, selection, *, store, allow_text, epochs, reserve):
    """Prepare a verified literal locator page; it is not delivery of raw evidence."""
    if store is None or not allow_text or selection.stream not in (None, "stdout"):
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")

    captures = tuple(archive_source(tx, case_id, oid, expected_epochs=epochs) for oid in selection.observation_ids)
    needle = selection.query.encode()
    key = (case_id, actor, selection.model_dump(mode="json", exclude={"cursor"}),
           tuple(ref.digest for ref in captures))

    def cursor(index, position):
        signature = sha256(dumps((key, index, position), sort_keys=True).encode()).hexdigest()[:32]
        return f"{index}.{position}.{signature}"

    index = offset = 0
    if selection.cursor:
        parts = selection.cursor.split(".")
        if len(parts) != 3 or not parts[0].isdecimal() or not parts[1].isdecimal():
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
        index, offset = map(int, parts[:2])
        if not (index < len(captures) and selection.cursor == cursor(index, offset)
                and any(event.get("result", {}).get("next_cursor") == selection.cursor
                        for _, events in tx.history(case_id, actor)
                        for event in events if event.get("name") == "search_evidence"
                        and isinstance(event.get("result"), dict))):
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
    ref, oid = captures[index], selection.observation_ids[index]
    start, end = selection.byte_range or (0, ref.captured_bytes)
    start = offset or start
    if not 0 <= start < end <= ref.captured_bytes:
        raise ContractViolation("ARCHIVE_RANGE_INVALID")
    case = tx.get(case_id)
    reservation = f"archive:{actor}:{uuid4().hex}"
    acknowledged = next((
        e["payload"].get("acknowledged_feedback", ())
        for e in reversed(tx.diagnosis_events(case_id))
        if e["kind"] == "provider_response" and e["payload"].get("actor") == actor
    ), ())
    cached = None
    history = tx.history(case_id, actor)
    for reply, actions in history[-1:]:
        for item in actions:
            result = item.get("result")
            ordinal = item["ordinal"]
            if (item["name"] != "search_evidence" or not isinstance(result, dict)
                    or [item["turn"], ordinal] not in acknowledged
                    or "archive_revision" not in result):
                continue
            submitted = reply["tool_calls"][ordinal]["function"]["arguments"]
            if (SearchEvidenceAction.model_validate_json(submitted) == selection
                    and search_locator_current(tx, case_id, result)):
                cached = result
                break
    quotas = {BudgetResource.EVIDENCE_ACCESS: 1}
    if cached is None:
        quotas[BudgetResource.ARCHIVE_SCAN_BYTES] = ref.captured_bytes
    reserve(tx, case_id, quotas, reservation)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    async def perform():
        if cached is not None:
            return cached
        archive = store.raw_outputs(case_id)
        before = archive.archive_stamp(ref.digest, ref.captured_bytes)
        page = store.search_raw_output(case, oid, "stdout", needle, start, end, account=account)
        if archive.archive_stamp(ref.digest, ref.captured_bytes) != before:
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        return page, sha256(dumps(before).encode()).hexdigest()

    def commit(fresh, value, error):
        revision, ledger = fresh.budget(case_id)
        used = {BudgetResource.EVIDENCE_ACCESS: 1}
        if cached is None:
            used[BudgetResource.ARCHIVE_SCAN_BYTES] = scanned
        ledger.commit(reservation, used)
        fresh.replace_budget(case_id, ledger, expected_revision=revision)
        try:
            current = (archive_source(fresh, case_id, oid, expected_epochs=epochs) == ref
                       and fresh.get(case_id) == case)
        except (PermissionDenied, UnsupportedCapability):
            current = False
        if value is None or not current:
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        if cached is not None:
            if not search_locator_current(fresh, case_id, cached):
                return {"status": "ARCHIVE_SOURCE_STALE"}
            return {**cached, "status": "REUSED_QUERY"}
        page, stamp = value
        next_cursor = (
            cursor(index, page.next_offset) if page.next_offset is not None
            else cursor(index + 1, 0) if index + 1 < len(captures) else None
        )
        return {
            "status": "OK", "observation_id": oid, "stream": "stdout",
            "blob_digest": ref.digest, "archive_revision": stamp,
            "matching": "literal", "scanned_range": [start, page.scanned_until],
            "truncated": ref.truncated, "next_cursor": next_cursor,
            "match_locations": [{
                "match_range": [match, match + len(needle)],
                "restore": AuthorizedEvidence.restore_near_match(oid, "stdout", line),
            } for (match, _), line in zip(page.windows, page.match_lines, strict=True)],
            "meaning": "Literal locations in the verified capture only, not a citation or absence.",
        }

    return perform, commit


def search_locator_current(tx, case_id, result):
    """Recheck that locator-only feedback still identifies the original capture."""
    if result.get("stream") != "stdout" or not result.get("observation_id"):
        return False
    try:
        ref = archive_source(tx, case_id, result["observation_id"])
        if ref.digest != result.get("blob_digest"):
            return False
        stamp = tx.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
    except (PermissionDenied, UnsupportedCapability, RawOutputError):
        return False
    return sha256(dumps(stamp).encode()).hexdigest() == result.get("archive_revision")


class AuthorizedEvidence:
    """A receipt grants citation only to the grantee whose delivery was confirmed."""

    def __init__(
        self, *, store: SQLiteDomainStore, case: Callable[[], CaseRecord], actor: str,
        allow_text: bool, budget: BudgetLedger, trace: DiagnosisTrace, epochs: ContextEpochs,
        remaining_seconds: Callable[[], float], persist_budget: Callable[[DomainTransaction], None],
        permits_observation: Callable[[ObservationRecord], bool] | None,
        permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None,
        availability: Callable[[BudgetResource], int | float | None] | None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None,
        publish_evidence: Callable[[EvidenceRecord], None] | None,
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
        self.publish_evidence = publish_evidence
        self.permits_observation = permits_observation
        self.permits_raw = permits_raw
        self.available = availability or (
            lambda resource: budget.remaining(resource) if resource == BudgetResource.EVIDENCE_ACCESS
            else budget.available(resource)
        )
        self.observation_is_fresh = observation_is_fresh
        self._substantive_receipts: set[str] = set()
        self._unavailable_windows: set[tuple[object, ...]] = set()
        self.receipts: dict[str, Receipt] = {}
        self._staged_spans: dict[str, EvidenceSpan] = {}

    def access_events(self) -> tuple[dict, ...]:
        """Read the committed Evidence audit and receipts without a shadow trace."""
        case_id = self.case().case_id
        with self.store.transaction(write=False) as tx:
            return tx.diagnosis_events(case_id)

    def record_access(self, kind, payload, *, commit=None):
        """Append actual Evidence work together with its local budget/source changes."""
        with self.store.transaction() as tx:
            if commit:
                commit(tx)
            tx.record(self.case().case_id, kind=kind, payload=payload)

    def record_delivery(self, identity: str, receipt: Receipt, *, substantive: bool) -> None:
        """Register a confirmed, byte-checked transmission, never an outstanding dispatch."""
        case = self.case()
        if receipt.case_id != case.case_id or receipt.task_revision != case.task.revision:
            raise PermissionDenied("EVIDENCE_RECEIPT_CONTEXT_CHANGED")
        if identity in self.receipts and self.receipts[identity] != receipt:
            raise ContractViolation("EVIDENCE_RECEIPT_SOURCE_CHANGED")
        self.receipts[identity] = receipt
        if substantive:
            self._substantive_receipts.add(identity)
            self._unavailable_windows.discard(receipt.locator)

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
            return self.resolve_span(span_id, "span_id", current=False)[0]
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return None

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
            row, ref = self.authorized_raw_ref(span.observation_id, span.stream)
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
            applicable=not current or active and self.epoch_match(row) != "HISTORICAL",
            delivered=not delivered or bool(self.span_citation_receipts(span, row)),
        )
        return span, row

    def admits_observation(self, row: ObservationRecord) -> bool:
        return self.permits_observation is None or self.permits_observation(row)

    def authorized_raw_ref(
        self, observation_id: str, stream: OutputStream,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        row, ref = self.store.authorized_raw_ref(self.case(), observation_id, stream)
        if not self.admits_observation(row):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        # A previous receipt or provenance link cannot authorize a capture that
        # has since been declared unreliable. Ordinary version replacement is
        # separate; current-only consumers already enforce their own validity.
        with self.store.transaction(write=False) as tx:
            if any(event.kind is not InvalidationKind.SUPERSEDED
                   for event in tx.invalidations(row.case_id, f"ev:{observation_id}:raw-cli")):
                raise PermissionDenied("EVIDENCE_ARCHIVE_SOURCE_INVALIDATED")
        if self.permits_raw is not None and not self.permits_raw(row, stream):
            if self.epoch_match(row) == "HISTORICAL":
                raise ContractViolation("EVIDENCE_ARCHIVE_STALE")
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        return row, ref

    def _route_source(self, observation_id: str) -> tuple[ObservationRecord, RawOutputRef]:
        row, ref = self.store.authorized_raw_ref(self.case(), observation_id, "stdout")
        if (
            not self.allow_text or not self.admits_observation(row) or row.operation != "READ_BGP_ROUTE"
            or row.status is not ObservationStatus.SUCCEEDED or row.truncated
            or row.normalization_status in {"FAILED", "UNSUPPORTED"}
            or self.epoch_match(row) == "HISTORICAL"
            or (self.observation_is_fresh is not None and not self.observation_is_fresh(row))
            or any(expected is None or row.payload.get(name) != expected
                   for name, expected in self.epochs.model_dump().items())
            or route_projection_version(row) is None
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
        version = route_projection_version(row)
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

    def _route_id(self, row: ObservationRecord, ref: RawOutputRef) -> str:
        return f"ev:{row.observation_id}:{route_projection_version(row)}:{ref.digest}"

    def publish_route_projection(self, observation_id: str) -> bool:
        """Host publishes loc-rib/peer projection from an authorized capture. Not an Agent look."""
        if self.publish_evidence is None or self.seconds() <= 0:
            return False
        try:
            row, ref = self._route_source(observation_id)
        except _ACCESS_ERRORS:
            return False
        if route_projection_version(row) != LOC_RIB_PROJECTION_VERSION:
            return False
        evidence_id = self._route_id(row, ref)
        try:
            self.resolve_pool_evidence(evidence_id)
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

        self.record_access("evidence_access", event, commit=commit)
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
                self.require_current_stdout(observation_id) if current_only
                else self.authorized_raw_ref(observation_id, "stdout")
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

    def delivered_span(self, span_id: str) -> bool:
        try:
            self.resolve_span(span_id, "span_id", delivered=True)
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return False
        return True

    def verified_span_source(self, span_id: str) -> ObservationRecord | None:
        """Recheck the committed slice and its original source for current consumption."""
        try:
            if not self.allow_text:
                return None
            span = self._staged_spans.get(span_id)
            if span is not None:
                row, ref = self.authorized_raw_ref(span.observation_id, span.stream)
                if self.epoch_match(row) != "HISTORICAL" and ref.digest == span.blob_digest:
                    return row
                return None
            span, row = self.resolve_span(span_id, "span_refs", delivered=True)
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
        if row.status is not ObservationStatus.SUCCEEDED or span.stream != "stdout":
            return ()
        epoch = self.epoch_snapshot(row)
        revision = self.case().task.revision
        exact = []
        coverage = []
        for identity, receipt in self.receipts.items():
            if (identity not in self._substantive_receipts or receipt.case_id != row.case_id
                    or receipt.locator in self._unavailable_windows
                    or receipt.observation_id != row.observation_id
                    or receipt.stream != span.stream or receipt.blob_digest != span.blob_digest
                    or receipt.task_revision != revision or (receipt.epoch_match, receipt.epochs) != epoch):
                continue
            if (receipt.start, receipt.end, receipt.slice_digest) == (
                span.start_byte, span.end_byte, span.slice_digest,
            ):
                exact.append(identity)
            elif receipt.start < span.end_byte and span.start_byte < receipt.end:
                coverage.append((receipt.start, receipt.end, identity))
        if exact:
            return (exact[-1],)
        if (span.retained_by == self.actor
                and span.receipt_id in self._substantive_receipts
                and any(identity == span.receipt_id for _, _, identity in coverage)
                and not range_gaps((span.start_byte, span.end_byte), coverage)):
            return tuple(identity for _, _, identity in coverage)
        return ()

    def complete_stdout_receipts(self, row: ObservationRecord, ref: RawOutputRef) -> tuple[str, ...]:
        """Cover one immutable stdout using only this actor's applicable, confirmed windows."""
        bounds = (0, ref.captured_bytes)
        spans, _ = self.receipt_coverage(row, ref, bounds)
        spans = [part for part in spans if part[2] in self._substantive_receipts]
        if range_gaps(bounds, spans):
            return ()
        return tuple(identity for _, _, identity in spans)

    def citation_receipts(self, ref: str, field: str) -> tuple[str, ...]:
        """Capture this actor's receipt at citation time, after the material gate."""
        if ref.startswith("receipt:"):
            return (ref.removeprefix("receipt:"),)
        if ref.startswith("span:"):
            span, row = self.resolve_span(ref, field)
            receipts = self.span_citation_receipts(span, row)
            require_reference("EVIDENCE_SPAN", field, ref, exists=True, delivered=bool(receipts))
            return receipts
        return ()

    def current_receipt_source(
        self, receipt: Receipt, *, for_projection: bool = False,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        if (
            not self.allow_text or receipt.case_id != self.case().case_id
            or receipt.task_revision != self.case().task.revision
        ):
            raise PermissionDenied("EVIDENCE_RECEIPT_CONTEXT_CHANGED")
        row, blob = self.authorized_raw_ref(receipt.observation_id, receipt.stream)
        if (
            self.epoch_match(row) == "HISTORICAL" or blob != receipt.raw_ref
            or self.epoch_snapshot(row) != (receipt.epoch_match, receipt.epochs)
        ):
            raise ContractViolation("EVIDENCE_RECEIPT_SOURCE_CHANGED")
        if for_projection:
            with self.store.transaction(write=False) as tx:
                if tx.invalidations(receipt.case_id, f"ev:{receipt.observation_id}:raw-cli"):
                    raise ContractViolation("EVIDENCE_PROJECTION_NOT_CURRENT")
        return row, blob

    def scan_receipt(self, receipt: Receipt, spent: dict[BudgetResource, int]) -> bytes:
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
                row, _ = self.current_receipt_source(receipt)
                if row.status is not ObservationStatus.SUCCEEDED:
                    continue
                if verify_archive:
                    spent: dict[BudgetResource, int] = {}
                    try:
                        self.scan_receipt(receipt, spent)
                    finally:
                        self.record_access("evidence_reference_revalidated", {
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

    def confirmed_stdout_locators(
        self, observations: Collection[str],
    ) -> dict[tuple[str, int, int], str]:
        """Locate confirmed context around report sources without transferring citation rights."""
        return {
            (row.observation_id, row.start, row.end): row.blob_digest
            for identity, row in self.receipts.items()
            if row.observation_id in observations and self.confirmed_stdout_receipt(identity) is not None
        }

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
                row, raw = self.authorized_raw_ref(observation.observation_id, "stdout")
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
                row, raw = self.current_receipt_source(receipt)
                start, end, digest = receipt.start, receipt.end, receipt.slice_digest
            with self.store.transaction(write=False) as tx:
                if tx.get(case.case_id).task != case.task or tx.invalidations(
                    case.case_id, f"ev:{row.observation_id}:raw-cli",
                ):
                    raise PermissionDenied("TOPOLOGY_SOURCE_UNAVAILABLE")
            if (
                row.status is not ObservationStatus.SUCCEEDED or self.epoch_match(row) != "MATCH"
                or not 0 <= start < end <= raw.captured_bytes <= MAX_CAPTURE_BYTES
            ):
                raise ContractViolation("TOPOLOGY_SOURCE_UNAVAILABLE")
            stamp = archive_stamp(raw)
            identity = (
                case.case_id, self.actor, case.task.revision, self.epoch_snapshot(row),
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
                        self.record_access("scoping_assertion_archive_scanned", {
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
            self.current_receipt_source(receipt)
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
            row, raw = self.authorized_raw_ref(observation_id, "stdout")
            if raw.captured_bytes == 0:
                return None
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
        except _ACCESS_ERRORS:
            return None
        if expected_digest is not None and raw.digest != expected_digest:
            return None
        if row.status is not ObservationStatus.SUCCEEDED or self.epoch_match(row) != "MATCH":
            return None
        return {
            "observation_id": observation_id, "captured_bytes": raw.captured_bytes,
            "capture_complete": raw.capture_complete,
            "unread_ranges": [
                list(gap) for gap in self.receipt_coverage(row, raw, (0, raw.captured_bytes))[1]
            ],
        }

    def permits_topology_window(self, observation_id: str, digest: str) -> bool:
        try:
            _, raw = self._topology_capture(observation_id)
            return raw.digest == digest
        except _ACCESS_ERRORS:
            return False

    def _topology_capture(self, observation_id: str) -> tuple[ObservationRecord, RawOutputRef]:
        if not self.allow_text:
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        row, raw = self.authorized_raw_ref(observation_id, "stdout")
        if row.status is not ObservationStatus.SUCCEEDED or self.epoch_match(row) == "HISTORICAL":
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
            row, root, active = self.resolve_pool_evidence(evidence_id)
            return (
                active and row.fact.get("kind") == VRP_TOPOLOGY_FACT and row.fact == fact
                and self.epoch_match(root) == "MATCH" and self.topology_sources()(evidence_id) == root.observation_id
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
                record, origin, active = self.resolve_pool_evidence(source)
                if not active or record.fact.get("kind") != "raw_cli":
                    raise ContractViolation("QUOTE_SOURCE_UNAVAILABLE")
                source = origin.observation_id
            row, raw = self.authorized_raw_ref(source, anchor.stream)
        except (PermissionDenied, ContractViolation, UnsupportedCapability) as exc:
            raise ContractViolation(f"{_access_code(exc)}: {field}.source") from exc
        if row.status is not ObservationStatus.SUCCEEDED or self.epoch_match(row) == "HISTORICAL" or any(
            expected is not None and row.payload.get(key) != expected
            for key, expected in self.epochs.model_dump().items()
        ):
            raise ContractViolation(f"QUOTE_SOURCE_UNAVAILABLE: {field}.source")
        coverage, _ = self.receipt_coverage(row, raw, (0, raw.captured_bytes))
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
            for left, right in merge_ranges([(a, b) for a, b, _ in coverage]):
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
                span_id=retained_span_id(position), observation_id=source, stream=raw.stream,
                start_byte=position.start, end_byte=position.end, blob_digest=raw.digest,
                slice_digest=position.slice_digest, retained_by=self.actor, receipt_id=owner,
            )
            self._staged_spans[span.span_id] = span
            return span
        finally:
            self.budget.commit(call, spent)
            self.record_access("evidence_reference_revalidated", {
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
        row, ref = self.current_receipt_source(receipt)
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
            if range_gaps((start, end), coverage):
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
            span_id = retained_span_id(position)
            if span_id in self._staged_spans:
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
            span_id = retained_span_id(position)
            self._staged_spans[span_id] = EvidenceSpan(
                span_id=span_id, observation_id=row.observation_id, stream=ref.stream,
                start_byte=start, end_byte=end, blob_digest=ref.digest, slice_digest=digest,
                retained_by=self.actor, receipt_id=identity,
            )
        finally:
            self.budget.commit(call, spent)
        return span_id

    def commit_staged_spans(self, tx: DomainTransaction, refs: Collection[str]) -> None:
        for ref in sorted(self._staged_spans.keys() & refs):
            tx.retain_span(self.case().case_id, self._staged_spans[ref])

    def discard_staged_spans(self) -> None:
        self._staged_spans.clear()

    def active_window(self, identity: str, receipt: Receipt | None = None) -> dict:
        receipt = receipt or self.receipts[identity]
        spent: dict[BudgetResource, int] = {}
        reason = None
        try:
            row, ref = self.current_receipt_source(receipt)
            data = self.scan_receipt(receipt, spent)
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
            self.record_access("evidence_carry_revalidated", {
                "actor": self.actor, **receipt.audit(identity), "code": reason,
                "archive_scan_bytes": spent.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0),
            }, commit=self.persist_budget)

    def window_receipt(self, window: dict) -> Receipt:
        if not self.allow_text:
            raise PermissionDenied("MODEL_RAW_OUTPUT_NOT_AUTHORIZED")
        row, ref = self.authorized_raw_ref(window["observation_id"], window["stream"])
        start, end = window["start_byte"], window["end_byte"]
        if (
            ref.digest != window["blob_digest"] or not 0 <= start < end <= ref.captured_bytes
            or end - start > MAX_WINDOW_BYTES
            or window.get("epoch_match", self.epoch_match(row)) != self.epoch_match(row)
            or window.get("task_revision", self.case().task.revision) != self.case().task.revision
        ):
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        if not window.get("text_lossy") and sha256(window["text"].encode()).hexdigest() != window["slice_digest"]:
            raise ContractViolation("EVIDENCE_FEEDBACK_SLICE_CHANGED")
        epoch, epochs = self.epoch_snapshot(row)
        return Receipt(row.case_id, row.observation_id, ref.stream, start, end,
                       ref.digest, window["slice_digest"], ref, epoch, epochs, self.case().task.revision)

    def require_current_stdout(
        self, observation_id: str, *, verify_archive: bool = False,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        row, raw = self.authorized_raw_ref(observation_id, "stdout")
        with self.store.transaction(write=False) as tx:
            active = not tx.invalidations(row.case_id, f"ev:{observation_id}:raw-cli")
        if not self.allow_text or not active or self.epoch_match(row) == "HISTORICAL":
            raise ContractViolation("SETTLEMENT_CAPTURE_UNAVAILABLE")
        if verify_archive:
            self.store.raw_outputs(row.case_id).assert_archived(raw.digest, raw.captured_bytes)
        return row, raw

    def require_confirmed_restore(self, request: object) -> None:
        """Permit only a bounded range of currently usable stdout already delivered to this actor."""
        if (
            not isinstance(request, ReadEvidenceAction) or request.stream != "stdout"
            or request.byte_range is None or request.byte_range[1] - request.byte_range[0] > MAX_WINDOW_BYTES
        ):
            raise ContractViolation("SETTLEMENT_RESTORE_REQUIRES_EXACT_RANGE")
        row, raw = self.require_current_stdout(request.observation_ids[0])
        if self.receipt_coverage(row, raw, request.byte_range)[1]:
            raise ContractViolation("SETTLEMENT_RANGE_NOT_DELIVERED")

    def receipt_coverage(
        self, row: ObservationRecord, ref: RawOutputRef, bounds: tuple[int, int],
        *, visible: Collection[str] | None = None,
    ) -> tuple[list[tuple[int, int, str]], list[tuple[int, int]]]:
        start, end = bounds
        spans = []
        identities = self.receipts if visible is None else visible
        for identity in identities:
            receipt = self.receipts[identity]
            if (receipt.observation_id, receipt.stream, receipt.blob_digest) != (
                row.observation_id, ref.stream, ref.digest,
            ) or receipt.end <= start or receipt.start >= end:
                continue
            if visible is None and receipt.locator in self._unavailable_windows:
                continue
            try:
                self.current_receipt_source(receipt)
            except _ACCESS_ERRORS:
                continue
            spans.append((max(start, receipt.start), min(end, receipt.end), identity))
        return spans, range_gaps(bounds, spans)

    def delivered_windows(self) -> list[dict[str, JsonValue]]:
        """Project bounded locators for your already delivered, reusable raw windows."""
        windows: list[dict[str, JsonValue]] = []
        for identity, receipt in reversed(self.receipts.items()):
            if self.delivered_answer_receipts(identity):
                row, source = self.authorized_raw_ref(receipt.observation_id, receipt.stream)
                windows.append({
                    "receipt_id": identity, "device": row.device, "operation": row.operation,
                    "receipt_ref": f"receipt:{identity}",
                    **({"command": row.request.args["command"]}
                       if row.request is not None and "command" in row.request.args else {}),
                    "observation_id": receipt.observation_id,
                    "capture_ref": receipt.observation_id,
                    "evidence_ref": retained_span_id(receipt),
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

    def epoch_match(self, row: ObservationRecord) -> str:
        actual = row.payload
        pairs = [(actual.get(key), value) for key, value in self.epochs.model_dump().items()]
        if (
            self.observation_is_fresh is not None and not self.observation_is_fresh(row)
        ) or any(old is not None and new is not None and old != new for old, new in pairs):
            return "HISTORICAL"
        if pairs and all(old is not None and old == new for old, new in pairs):
            return "MATCH"
        return "UNKNOWN"

    def epoch_snapshot(self, row: ObservationRecord) -> tuple[str, tuple[object, ...]]:
        return self.epoch_match(row), tuple(row.payload.get(key) for key in ContextEpochs.model_fields)

    def resolve_pool_evidence(self, evidence_id: str) -> tuple[EvidenceRecord, ObservationRecord, bool]:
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
            if source.request is None or not self.admits_observation(source):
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

    def authorized_sources(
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
            return self.authorized_raw_ref(observation_id, stream)
        with self.store.transaction(write=False) as tx:
            row = tx.observation(self.case().case_id, observation_id)
        if row is None or not self.admits_observation(row):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        permitted = []
        for raw in row.raw_output_refs:
            if not raw.captured_bytes:
                continue
            try:
                permitted.append(self.authorized_raw_ref(observation_id, raw.stream))
            except PermissionDenied:
                continue
        if len(permitted) > 1:
            raise ContractViolation("EVIDENCE_STREAM_AMBIGUOUS")
        if permitted:
            if permitted[0][1].stream != "stdout":
                raise ContractViolation("EVIDENCE_STREAM_REQUIRED")
            return permitted[0]
        return self.authorized_raw_ref(observation_id, "stdout")

    def _window(
        self, row: ObservationRecord, ref: RawOutputRef, window: RawOutputWindow,
        remaining: int, stage: Callable[[Receipt], str],
    ) -> tuple[dict[str, JsonValue], int]:
        data = window.data[:remaining]
        text = data.decode("utf-8", errors="replace")
        if len(text.encode()) > remaining:
            data = data[:remaining // 3]
            text = data.decode("utf-8", errors="replace")
        receipt = None
        epoch, epochs = self.epoch_snapshot(row)
        revision = self.case().task.revision
        digest = sha256(data).hexdigest()
        end = window.start_byte + len(data)
        if data and text.encode() == data:
            receipt = Receipt(
                row.case_id, row.observation_id, ref.stream, window.start_byte, end,
                ref.digest, digest, ref, epoch, epochs, revision,
            )
        return {
            "observation_id": row.observation_id, "capture_ref": row.observation_id,
            "stream": ref.stream, "text": text,
            **({"evidence_ref": retained_span_id(receipt)}
               if receipt and ref.stream == "stdout" and _substantive_text(text) else {}),
            "device": row.device, "operation": row.operation,
            **({"command": row.request.args["command"]}
               if row.request is not None and "command" in row.request.args else {}),
            "start_byte": window.start_byte, "end_byte": end,
            "start_line": window.start_line, "receipt_id": stage(receipt) if receipt else None,
            "blob_digest": ref.digest, "slice_digest": digest,
            "task_revision": revision,
            "truncated": ref.truncated, "capture_complete": ref.capture_complete,
            "captured_bytes": ref.captured_bytes,
            "epoch_match": epoch,
            "next_byte": end if end < ref.captured_bytes else None,
            "window_limited": len(data) < len(window.data) or len(data) == MAX_WINDOW_BYTES,
            "text_lossy": text.encode() != data,
        }, len(text.encode())

    @staticmethod
    def restore_near_match(obs: str, stream: OutputStream, line: int) -> dict:
        return {"operation": "restore", "observation_ids": [obs], "stream": stream,
                "line": line, "before": 1, "after": 1}

    def read_archive(
        self, action: EvidenceAction, sources: tuple[tuple[ObservationRecord, RawOutputRef], ...],
        index: int, offset: int, capacity: int, account: Callable[[int], None], *,
        split_capture: bool, bounds: tuple[int, int] | None, gaps: list, visible: dict | None,
        locate: bool, stage: Callable[[Receipt], str], cursor_for: Callable[[int, int, tuple[str, ...]], str],
    ) -> tuple[dict[str, JsonValue], tuple[int, ...] | None]:
        """Return the granted page and its verified locator stamp, never delivery rights."""
        row, ref = sources[index]
        if not self.allow_text or self.authorized_raw_ref(row.observation_id, ref.stream) != (row, ref):
            raise PermissionDenied("RAW_CAPTURE_OUTSIDE_ASSIGNMENT")
        if split_capture:
            capture = self.store.raw_outputs(row.case_id).read_capture(
                ref.digest, ref.captured_bytes, account=account,
            )
            windows = []
            remaining = capacity
            for left, right in gaps if visible is not None else [bounds]:
                while left < right and remaining:
                    end = min(right, left + min(MAX_WINDOW_BYTES, remaining))
                    if end < right:
                        while end > left and capture[end] & 0xC0 == 0x80:
                            end -= 1
                    if end == left:
                        break
                    piece, used = self._window(
                        row, ref,
                        RawOutputWindow(left, capture[left:end], ref.captured_bytes),
                        remaining, stage,
                    )
                    if used:
                        windows.append(piece)
                    remaining -= used
                    left = end
            return {"windows": windows, "verified_bytes": ref.captured_bytes}, None
        if gaps and visible and visible["visible_ranges"]:
            original = self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream,
                byte_range=(gaps[0][0], gaps[-1][1]), account=account,
            )
            windows = []
            remaining = capacity
            for left, right in gaps:
                data = original.data[left-original.start_byte:right-original.start_byte]
                piece, used = self._window(
                    row, ref, RawOutputWindow(left, data, ref.captured_bytes), remaining, stage,
                )
                if used:
                    windows.append(piece)
                remaining -= used
                if not remaining:
                    break
            return {"windows": windows, "verified_bytes": ref.captured_bytes}, None

        inner = action.root
        def read(**kwargs):
            return self.store.read_raw_output(
                self.case(), row.observation_id, ref.stream, account=account, **kwargs,
            )

        if isinstance(inner, SearchEvidenceAction):
            needle = inner.query.encode()
            start, end = inner.byte_range or (0, ref.captured_bytes)
            start = offset if inner.cursor and offset else start
            archive = self.store.raw_outputs(row.case_id) if locate else None
            before = archive.archive_stamp(ref.digest, ref.captured_bytes) if archive else None
            page = self.store.search_raw_output(
                self.case(), row.observation_id, ref.stream, needle, start, end, account=account,
            )
            text_bytes = 0
            windows: list[JsonValue] = []
            omitted = []
            for match, window in page.windows:
                result, used = self._window(row, ref, window, capacity - text_bytes, stage)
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
                    "restore": self.restore_near_match(row.observation_id, ref.stream, line),
                } for (match, _), line in zip(page.windows, page.match_lines, strict=True)]
            digests = tuple(item.digest for _, item in sources)
            if page.next_offset is not None:
                cursor = cursor_for(index, page.next_offset, digests)
            elif index + 1 < len(sources):
                cursor = cursor_for(index + 1, 0, digests)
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
            }, before if locations else None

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
        result, _ = self._window(row, ref, window, capacity, stage)
        details = {"windows": [result], "span_id": None, "verified_bytes": ref.captured_bytes}
        end = window.start_byte + len(window.data)
        if inner.byte_range:
            end = inner.byte_range[1]
        if result["end_byte"] < end:
            details.update(status="PARTIAL", code="RAW_RANGE_INCOMPLETE",
                           undelivered_ranges=[[result["end_byte"], end]])
        return details, None
