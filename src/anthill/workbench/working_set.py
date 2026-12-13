"""Select from authorized receipts for the current invocation."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import replace
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING

from anthill.host.resources import BudgetResource
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.exceptions import BudgetExceeded
from anthill.evidence.requests import ReadEvidenceAction
from anthill.evidence.citations import merge_ranges
from anthill.topology.inspection import topology_content_keys
from anthill.evidence.coverage import range_gaps
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id, window_key
from anthill.evidence.access_errors import _ACCESS_ERRORS, _access_code

if TYPE_CHECKING:
    from anthill.host.evidence_execution import EvidenceAccess

RECENT_EXPLORATION_DECISIONS = 3


class WorkingSet:
    """One grant's projection state. Only range locators can outlive the grant."""

    def __init__(self, role_windows: dict[tuple[str, int, int], str] | None) -> None:
        self.active: dict[str, tuple[int, int]] = {}
        self.role_windows = role_windows
        self.plan: dict[str, tuple[Receipt, int, int]] = {}
        # Projection-local metadata, never a source of Evidence or delivery authority.
        self.recent_exploration: dict[tuple, int] = {}
        self.access_recency: dict[tuple, int] = {}
        self.pending: dict[tuple, tuple[Receipt, str, str, list[tuple[int, int]]]] = {}
        self.exploration: set[tuple] = set()
        self.touches: set[tuple] = set()
        self.sequence = 0
        self.omissions: list[dict] = []
        self.visible: tuple[str, ...] = ()
        self._confirmed_topology: set[tuple] = set()
        self._query_results: dict[str, tuple[object, dict, int | None]] = {}

    def release_projection(self) -> None:
        self.plan.clear()
        self.exploration.clear()
        self.touches.clear()

    def release(self) -> None:
        self.active.clear()
        self._confirmed_topology.clear()
        self._query_results.clear()
        self.visible = ()
        self.pending.clear()
        self.access_recency.clear()
        self.recent_exploration.clear()

    def _query_ranges_visible(self, result: dict, receipts: dict[str, Receipt] | None = None, *, coverage=None) -> bool:
        if coverage is None:
            assert receipts is not None
            coverage = {}
            for identity in self.visible:
                row = receipts[identity]
                coverage.setdefault(row.source, []).append((row.start, row.end, identity))
        for receipt, start, end in result.get("query_ranges", ()):
            ranges = coverage.get(receipt, ())
            if range_gaps((start, end), ranges):
                return False
        return True

    def reused_query(self, key: str, stamp: object, receipts: dict[str, Receipt]) -> dict | None:
        cached = self._query_results.get(key)
        if stamp is None or cached is None or cached[0] != stamp or cached[2] is None:
            return None
        _, result, seen = cached
        empty_search = result.get("operation") == "search" and result.get("matches") == []
        if not empty_search and (seen != self.sequence or not self._query_ranges_visible(result, receipts)):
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

    def annotate_window_delivery(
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
                        and not self._query_ranges_visible(query[1], coverage=coverage)):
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
                missing.extend(range_gaps((receipt.start, receipt.end), ranges))
            if (bounds := feedback.get("requested_range")) and len({r.source for r in receipts}) == 1:
                start, end = bounds
                ranges = coverage[receipts[0].source]
                missing = range_gaps((start, end), ranges)
                visible = [(max(left, start), min(right, end))
                           for left, right, _ in ranges if left < end and start < right]
                refs = ["receipt:" + ref for left, right, ref in ranges
                        if ref and left < end and start < right]
            feedback["ranges_in_this_request"] = merge_ranges(visible)
            feedback["projected_receipt_refs"] = list(dict.fromkeys(refs))
            feedback["next_delivery"] = (
                "PENDING_REQUEST_CONFIRMATION" if visible else "NO_NEW_WINDOW_SCHEDULED"
            )
            if missing:
                reason = next((
                    row["code"] for row in omissions
                    for receipt in receipts
                    if window_key(row)[:3] == (receipt.observation_id, receipt.stream, receipt.blob_digest)
                    and any(row["start_byte"] < end and start < row["end_byte"] for start, end in missing)
                ), "RAW_RANGE_INCOMPLETE")
                feedback["undelivered_ranges"] = merge_ranges(missing)
                feedback.update(status="PARTIAL" if visible else "OMITTED", code=reason)
            else:
                feedback.pop("undelivered_ranges", None)
                if feedback.get("code") == "RAW_RANGE_INCOMPLETE":
                    feedback.update(status="OK")
                    feedback.pop("code")
                if feedback.get("status") == "ALREADY_IN_CONTEXT":
                    feedback["meaning"] = (
                        "The requested text is already visible in materials at these references. "
                        "Use the displayed text and its evidence_ref. This range needs no further restore."
                    )

    def topology_delta(self, details: dict, *, confirm: bool = False) -> bool:
        """Count new structural content, independently of which selector returned it."""
        if details.get("status", "OK") != "OK":
            return False
        keys = topology_content_keys(details)
        new = bool(keys - self._confirmed_topology)
        if confirm:
            self._confirmed_topology.update(keys)
        return new

    def query_stamp(self, key: str | None) -> object | None:
        if key is None:
            return None
        cached = self._query_results.get(key)
        return cached[0] if cached is not None else None

    def stage_query(
        self, key: str, stamp: object, op: str, details: dict, pending: Collection[Receipt],
    ) -> None:
        metadata = {name: value for name, value in details.items()
                    if name not in {"windows", "verified_bytes"}}
        metadata["operation"] = op
        metadata["query_ranges"] = [(receipt.source, receipt.start, receipt.end)
                                    for receipt in pending]
        self._query_results[key] = stamp, metadata, None
        details["query_ref"] = key

    def confirm_query(self, feedback: dict, receipts: dict[str, Receipt]) -> None:
        if (cache_key := feedback.get("query_ref")) and (cached := self._query_results.get(cache_key)):
            stamp, result, seen = cached
            if feedback.get("status") == "OK" or feedback.get("status") == "REUSED_QUERY" and seen is not None:
                if self._query_ranges_visible(result, receipts):
                    self._query_results[cache_key] = stamp, result, self.sequence

    def confirm(
        self, visible: dict[str, tuple[int, int]], receipts: dict[str, Receipt],
        before: dict[str, Receipt],
    ) -> None:
        confirmed_turn = self.sequence + 1
        for identity in visible:
            row = receipts[identity]
            if identity not in before:
                self.access_recency[row.locator] = confirmed_turn
                self.recent_exploration[row.locator] = confirmed_turn
            def overlaps_range(source_key):
                return (source_key[:-2] == row.locator[:-2] and
                        source_key[-2] < row.end and row.start < source_key[-1])
            if any(map(overlaps_range, self.exploration)):
                self.recent_exploration[row.locator] = confirmed_turn
                self.access_recency[row.locator] = confirmed_turn
            elif any(map(overlaps_range, self.touches)):
                self.access_recency[row.locator] = confirmed_turn
        confirmed_ranges = {}
        for identity in visible:
            row = receipts[identity]
            confirmed_ranges.setdefault(row.source, []).append((row.start, row.end, identity))
        for locator, (receipt, identity, kind, remaining) in list(self.pending.items()):
            outstanding = [
                gap for interval in remaining for gap in range_gaps(
                    interval, confirmed_ranges.get(receipt.source, []),
                )
            ]
            if outstanding:
                self.pending[locator] = (receipt, identity, kind, outstanding)
            else:
                del self.pending[locator]
        self.visible = tuple(visible)
        # Visibility is a delivery fact for just this turn. Only an actual
        # selection or explicit displacement can replace resident locators.
        if visible or any(row.get("was_active") for row in self.omissions):
            self.active = visible
            if self.role_windows is not None:
                self.role_windows.clear()
                for identity in visible:
                    receipt = receipts[identity]
                    if receipt.stream == "stdout" and receipt.epoch_match == "MATCH":
                        key = receipt.observation_id, receipt.start, receipt.end
                        self.role_windows[key] = receipt.blob_digest
        self.release_projection()
        self.sequence = confirmed_turn


def settlement_restore_options(access: EvidenceAccess, windows: list[dict]) -> list[dict]:
    """Only show actually missing, currently lawful ranges in the selected Workbench."""
    capacity = access.raw_turn_capacity()
    if access.available(BudgetResource.EVIDENCE_ACCESS) == 0 or not capacity:
        return []
    archive_bytes = access.available(BudgetResource.ARCHIVE_SCAN_BYTES)
    options = []
    for prior in access.delivered_windows():
        if 2 * prior["captured_bytes"] > archive_bytes:
            continue
        observation = prior["observation_id"]
        try:
            _, raw = access.require_current_stdout(observation, verify_archive=True)
        except _ACCESS_ERRORS:
            continue
        covered = [
            (shown["start_byte"], shown["end_byte"], "")
            for shown in windows if window_key(shown)[:3] == (observation, "stdout", raw.digest)
            and shown.get("receipt_id") and not shown.get("text_lossy")
        ]
        bounds = prior["start_byte"], prior["end_byte"]
        for start, end in range_gaps(bounds, covered):
            option = {"observation_id": observation, "byte_range": [start, min(end, start + capacity)]}
            if option not in options:
                options.append(option)
            if len(options) == 8:
                return options
    return options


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


def _working_piece(window: dict, start: int, end: int) -> dict | None:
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
    access: EvidenceAccess, feedbacks: Collection[dict], *,
    fits: Callable[[list[dict]], bool] = lambda _: True,
    terminal: bool = False,
    confirmed_only: bool = False,
    current_stdout_only: bool = False,
    retain_unconfirmed: bool = False,
    decision_refs: Collection[str] = (),
    associated_refs: Collection[str] = (),
) -> list[dict]:
    """Select one request's locators and remove inline text from tool results."""
    working = access.working_set
    working.release_projection()
    if access.seconds() <= 0:
        raise ContractViolation("EVIDENCE_ACCESS_DEADLINE")
    capacity = access.raw_turn_capacity()
    fresh_quota = access.available(BudgetResource.MODEL_RAW_BYTES)
    candidates = []
    requested = []
    active = working.active
    ineligible = []
    decision_refs = frozenset(decision_refs)
    associated_refs = frozenset(associated_refs)

    def links(receipt: Receipt, identity: str) -> set[str]:
        # Aliases refer to the exact window or an explicitly selected capture.
        return {receipt.observation_id, identity, f"receipt:{identity}",
                retained_span_id(receipt), f"ev:{receipt.observation_id}:raw-cli"}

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

    def tier_for(receipt, identity, *, immediate=False):
        if immediate:
            return 0
        refs = links(receipt, identity) if decision_refs or associated_refs else ()
        if decision_refs.intersection(refs):
            return 1
        q = working.recent_exploration.get(receipt.locator)
        if q is not None and 1 <= working.sequence + 1 - q <= RECENT_EXPLORATION_DECISIONS:
            return 2
        return 3 if associated_refs.intersection(refs) else 4
    materialized: dict[str, dict] = {}

    def active_window(identity: str) -> dict:
        if identity not in materialized:
            materialized[identity] = access.active_window(identity)
        return materialized[identity]

    original_windows = [(feedback, feedback.pop("windows", [])) for feedback in feedbacks]
    if (working.role_windows and not access.receipts and access.allow_text
            and not confirmed_only and capacity > 0):
        # Another activation owns new credentials. Resume only previously visible
        # ranges, rechecking current authorization, epoch and immutable identity.
        supplied = {window["observation_id"] for _, windows in original_windows for window in windows}
        for (oid, start, end), digest in working.role_windows.items():
            if oid in supplied:
                continue
            try:
                row, raw = access.require_current_stdout(oid)
                if raw.digest != digest or access.epoch_match(row) != "MATCH":
                    continue
                if access.observation_is_fresh and not access.observation_is_fresh(row):
                    continue
                state = access.prepare_handoff(oid, end, start=start)
            except _ACCESS_ERRORS:
                continue
            if state and state[0].get("windows"):
                original_windows.append(({"_projection_source": "HANDOFF"}, state[0]["windows"]))
    for feedback, original in original_windows:
        demand = list(original)
        source = feedback.pop("_projection_source", "ACCESS")
        if confirmed_only:
            feedback.pop("normalized_evidence", None)
        if feedback.get("requested_range"):
            bounds = tuple(feedback["requested_range"])
            for identity in working.visible:
                prior = access.receipts[identity]
                if (prior.observation_id, prior.stream) != (
                    feedback.get("observation_id"), feedback.get("stream"),
                ) or not prior.start < bounds[1] or not bounds[0] < prior.end:
                    continue
                try:
                    piece = active_window(identity)
                except _ACCESS_ERRORS:
                    continue
                demand.append(piece)
        projection = access.projection_bytes(feedback)
        if projection:
            novel = access.projection_debit(feedback) > 0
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
                receipt = access.window_receipt(window)
            except _ACCESS_ERRORS as exc:
                feedback.update(status="REJECTED", code=_access_code(exc))
                continue
            if confirmed_only:
                try:
                    access.require_confirmed_restore(ReadEvidenceAction(
                        observation_ids=(receipt.observation_id,), stream=receipt.stream,
                        byte_range=(receipt.start, receipt.end),
                    ))
                except _ACCESS_ERRORS as exc:
                    feedback.update(status="REJECTED", code=_access_code(exc))
                    continue
            kind = window.get("projection_source", source)
            identity = window.get("receipt_id", "")
            explicit = feedback.get("operation") in {"restore", "search"} and kind != "HANDOFF"
            gaps = access.uncharged_ranges(receipt)
            immediate = bool(gaps) or (explicit and feedback.get("operation") == "restore")
            tier = tier_for(receipt, identity, immediate=immediate)
            if immediate and identity and not window.get("text_lossy") and receipt.epoch_match != "HISTORICAL":
                working.pending.setdefault(
                    receipt.locator, (receipt, identity, kind, [(receipt.start, receipt.end)]),
                )
            if explicit and feedback.get("status") in {"OK", "ALREADY_IN_CONTEXT", "REUSED_QUERY"}:
                working.touches.add(receipt.locator)
            if kind == "TOOL_RESULT" or (
                explicit and feedback.get("operation") == "restore"
                and feedback.get("status") != "ALREADY_IN_CONTEXT"
            ):
                working.exploration.add(receipt.locator)
            candidates.append((tier, len(candidates), receipt,
                               {**window, "projection_source": kind}))
            requests.append(receipt)
        requested.append((feedback, requests, feedback.copy()))

    queued = {item[2].locator for item in candidates}
    for locator, (receipt, identity, kind, ranges_left) in list(working.pending.items()):
        if locator in queued:
            continue
        try:
            if confirmed_only:
                access.require_confirmed_restore(ReadEvidenceAction(
                    observation_ids=(receipt.observation_id,), stream=receipt.stream,
                    byte_range=(receipt.start, receipt.end),
                ))
            access.current_receipt_source(receipt, for_projection=True)
            if identity not in materialized:
                materialized[identity] = access.active_window(identity, receipt)
            window = materialized[identity]
        except _ACCESS_ERRORS as exc:
            reject_window(receipt, identity, exc)
            if not confirmed_only and not isinstance(exc, BudgetExceeded):
                del working.pending[locator]
            continue
        if kind == "TOOL_RESULT":
            working.exploration.add(locator)
        for left, right in ranges_left:
            if (piece := _working_piece(window, left, right)) is not None:
                candidates.append((0, len(candidates), receipt,
                                   {**piece, "projection_source": kind}))

    for identity, (_, order) in active.items():
        receipt = access.receipts[identity]
        try:
            # Eligibility is evaluated before priority, even when the window cannot fit.
            if (confirmed_only or current_stdout_only) and receipt.stream == "stdout":
                access.require_current_stdout(receipt.observation_id)
            access.current_receipt_source(receipt, for_projection=True)
        except _ACCESS_ERRORS as exc:
            reject_window(receipt, identity, exc)
            continue
        candidates.append((tier_for(receipt, identity), order, receipt, identity))

    supplemental = []
    if terminal:
        for identity, receipt in access.receipts.items():
            if identity in active or not links(receipt, identity) & (decision_refs | associated_refs):
                continue
            try:
                access.current_receipt_source(receipt, for_projection=True)
            except _ACCESS_ERRORS:
                continue
            supplemental.append((tier_for(receipt, identity), len(active), receipt, identity))

    def rank(item):
        tier, _, receipt, candidate = item
        size = (receipt.end - receipt.start if isinstance(candidate, str)
                else len(candidate["text"].encode()))
        active_at = working.access_recency.get(receipt.locator, -1)
        return tier, -active_at, size, (
            receipt.observation_id, str(receipt.stream),
            receipt.start if isinstance(candidate, str) else candidate["start_byte"],
            receipt.end if isinstance(candidate, str) else candidate["end_byte"],
            receipt.blob_digest, receipt.slice_digest,
        )

    confirmed_locators = {receipt.locator: (identity, receipt.slice_digest)
                          for identity, receipt in access.receipts.items()}
    initial_capacity, initial_quota = capacity, fresh_quota

    def choose(*, pressure, closing=False):
        working.plan.clear()
        capacity, fresh_quota = initial_capacity, initial_quota
        selected: list[tuple[int, int, dict]] = []
        coverage: dict[tuple, list[tuple[int, int, str]]] = {}
        source_order: dict[tuple, int] = {}
        selection_order = []
        omitted = list(ineligible)
        pending = access.unconfirmed_dispatch_windows() if retain_unconfirmed else {}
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
                gap for permitted in range_gaps(bounds, blocked)
                for gap in range_gaps(permitted, ranges)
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
                    piece = _working_piece(window, left, right)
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
                        for gap_left, gap_right in access.uncharged_ranges(receipt, (left, right))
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
                    piece = _working_piece(window if isinstance(candidate, str) else candidate, left, right)
                    if piece is None:
                        continue
                    size = len(piece["text"].encode())
                    fresh = 0 if piece.get("text_lossy") else sum(
                        gap_right - gap_left
                        for gap_left, gap_right in access.uncharged_ranges(receipt, (left, right))
                    )
                # Selection priority is per range; display is grouped by
                # immutable source and ordered by offset within that source.
                display = source_order.setdefault(
                    receipt.source,
                    min((order for identity, (_, order) in active.items()
                         if access.receipts[identity].source == receipt.source),
                        default=len(active) + (selection_index if pressure else index)),
                )
                touched = working.access_recency.get(receipt.locator, -1)
                def presentation(piece, end):
                    # Material and references used by fits are the ones actually sent.
                    identity = piece.get("receipt_id")
                    prior = confirmed_locators.get((*receipt.source, left, end))
                    if identity and prior is not None and prior[1] == piece["slice_digest"]:
                        identity = prior[0]
                    if identity and receipt.stream == "stdout" and _substantive_text(piece["text"]):
                        position = replace(receipt, start=left, end=end, slice_digest=piece["slice_digest"])
                        piece = {**piece, "capture_ref": receipt.observation_id,
                                 "evidence_ref": retained_span_id(position), "source_ref": f"receipt:{identity}"}
                    piece = {**piece, "receipt_id": identity}
                    trial = sorted([*selected, (display, left, piece)], key=lambda item: (
                        *item[:2], str(item[2]["observation_id"]), str(item[2]["stream"])
                    ))
                    return piece, trial

                piece, trial = presentation(piece, right)
                # The default pass checks the complete annotated request once.
                # Only pressure requires incremental priority and prefix trials.
                if pressure and not fits([item[2] for item in trial]):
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
                            prefix = _working_piece(window, left, end)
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
                    fresh = sum(b - a for a, b in access.uncharged_ranges(receipt, (left, right)))
                if identity := piece["receipt_id"]:
                    working.plan[identity] = (
                        replace(receipt, start=left, end=right, slice_digest=piece["slice_digest"]),
                        touched, display,
                    )
                selected = trial
                selection_order.append((receipt.source, piece))
                ranges.append((left, right, piece.get("receipt_id") or ""))
                capacity -= size
                fresh_quota -= fresh

        working.annotate_window_delivery(requested, coverage, omitted)
        while selected and not fits([entry[2] for entry in selected]):
            source, removed = selection_order.pop()
            selected = [entry for entry in selected if entry[2] is not removed]
            coverage[source].remove((removed["start_byte"], removed["end_byte"], removed["receipt_id"] or ""))
            working.plan.pop(removed["receipt_id"], None)
            omitted.append({**{key: removed[key] for key in (
                "observation_id", "stream", "blob_digest", "start_byte", "end_byte",
            )}, "code": "MODEL_INPUT_CAPACITY"})
            working.annotate_window_delivery(requested, coverage, omitted)

        return selected, omitted

    selected, omitted = choose(pressure=False)
    capacity_codes = {"WORKING_SET_CAPACITY", "MODEL_INPUT_CAPACITY", "MODEL_RAW_BYTES_EXHAUSTED"}
    pressure = any(row["code"] in capacity_codes for row in omitted)
    if pressure:
        selected, omitted = choose(pressure=True)
    if supplemental:
        # Re-use the exact same selector; supplemental candidates follow all ordinary ones.
        chosen, gaps = choose(pressure=pressure, closing=True)
        ordinary = {window_key(row[2]) for row in selected}
        if ordinary <= {window_key(row[2]) for row in chosen}:
            selected, omitted = chosen, gaps
        else:
            selected, omitted = choose(pressure=pressure)
    for row in omitted:
        affected = [
            candidate for candidate in candidates + supplemental
            if window_key(row)[:3] == (
                candidate[2].observation_id, candidate[2].stream, candidate[2].blob_digest,
            )
            and candidate[2].start < row["end_byte"] and row["start_byte"] < candidate[2].end
        ]
        row["was_active"] = any(
            window_key(row)[:3] == (r.observation_id, r.stream, r.blob_digest)
            and r.start < row["end_byte"] and row["start_byte"] < r.end
            for identity in active if (r := access.receipts.get(identity)) is not None
        )
        if row["code"] in capacity_codes:
            row["reason"] = "CAPACITY_PRESSURE"
            keys = sorted({rank(candidate) for candidate in affected})
            row["priority_keys"] = [[tier, recent, size, list(stable)]
                                    for tier, recent, size, stable in keys]
            if any(key[0] == 0 for key in keys):
                row["pending"] = "PENDING_NOT_FIT"
    working.omissions = omitted
    return [entry[2] for entry in selected]
