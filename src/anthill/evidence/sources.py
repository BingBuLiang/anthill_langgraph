"""Check authorized observations and verify immutable source ranges."""

from functools import cache, lru_cache
from hashlib import sha256
from uuid import uuid4

from anthill.host.budget import BudgetResource, reserve_tool

from anthill.case.result import SourceBinding
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.anchors import (
    capture_for, line_bounds, stdout_source, window_ref,
)
from anthill.evidence.coverage import range_gaps
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.exceptions import BudgetExceeded
from anthill.host.history import delivery_receipt, material_delivered, raw_span_visible
from anthill.host.policy import ReadPermissionPolicy
from anthill.network.reads import ReadRequest


def _authorized_stdout(case, source):
    """Authorize the recorded device and command against the current task."""
    if (source is None or source.case_id != case.case_id
            or source.status != "SUCCEEDED"
            or not any(raw.stream == "stdout" for raw in source.outputs)):
        return False
    try:
        request = ReadRequest(request_id=source.observation_id, case_id=source.case_id,
                              device=source.device, command=source.command)
        ReadPermissionPolicy.for_task(case.task).check(case.task, request)
    except DomainError:
        return False
    return True


def _read_capture(tx, case_id, raw):
    """Charge a full verified archive scan before reading its contents."""
    reserve_tool(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes},
                 uuid4().hex, settle=True)
    return tx.raw_outputs(case_id).read_capture(raw.digest, raw.captured_bytes, account=lambda _: None)


def verified_restore(tx, case_id, result, material):
    """Bind cached text to its exact current archive slice before any projection."""
    pin = result.get("material_ref")
    if pin and pin.startswith("window:"):
        oid = result["observation_id"]
        source = tx.observation(case_id, oid)
        if (not _authorized_stdout(tx.get(case_id), source)
                or result.get("_source_digest") != sha256(source.model_dump_json().encode()).hexdigest()):
            return None
        raw = next((r for r in source.outputs if r.stream == "stdout"), None)
        if raw is None:
            return None
        start, end = result["start_byte"], result["end_byte"]
        if (pin != window_ref(oid, start, end) or result["stream"] != "stdout"
                or result["_archive_digest"] != raw.digest):
            return None
        reserve_tool(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes},
                     uuid4().hex, settle=True)
        data = tx.raw_outputs(case_id).read_range(
            raw.digest, raw.captured_bytes, start, end,
            observation_window="raw_delivery" not in result,
        ).data
        if data != result["text"].encode():
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        return raw
    if not pin or material(tx, case_id, pin) != pin:
        return None
    span = tx.span(case_id, pin)
    if not span or not isinstance(result.get("text"), str):
        raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
    source, span = evidence_source(tx, case_id, pin)
    raw = capture_for(source, span)
    data = _read_capture(tx, case_id, raw)
    start, end = line_bounds(raw, data, span.start_line, span.end_line)
    if (span.observation_id != result.get("observation_id")
            or span.stream != result.get("stream")
            or (start, end) != (result.get("start_byte"), result.get("end_byte"))
            or raw.digest != result.get("_archive_digest")
            or data[start:end] != result["text"].encode()):
        raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
    return span


def evidence_source(tx, case_id, ref, *, verify_archive=True, read_capture=None):
    """Resolve authorized historical metadata; currentness requires an attested version."""
    source, span = stdout_source(tx, case_id, ref)
    if not _authorized_stdout(tx.get(case_id), source):
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    capture_for(source, span)
    return source, span


def evidence_coordinates(tx, case_id, ref):
    """Resolve authorized evidence coordinates without reading archive contents."""
    source, span = evidence_source(tx, case_id, ref)
    raw = capture_for(source, span)
    start, end = tx.raw_outputs(case_id).line_range(
        raw.digest, raw.captured_bytes, span.start_line, span.end_line,
        index_digest=raw.index_digest, total_lines=raw.total_lines,
    )
    return source, span, raw, start, end


def validation_sources(tx, case_id):
    """Reuse verified bytes within a Result check, never across transactions."""

    @lru_cache(maxsize=8)
    def read_capture(digest, size):
        reserve_tool(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: size},
                     uuid4().hex, settle=True)
        return tx.raw_outputs(case_id).read_capture(digest, size, account=lambda _: None)

    @lru_cache(maxsize=128)
    def lookup(pin):
        return evidence_source(tx, case_id, pin, read_capture=read_capture)

    return lookup, read_capture


def outstanding_ranges(tx, case_id, actor, span, visible):
    """Unfulfilled bytes after confirmed receipts and this candidate's exact slices."""
    row, span, raw, start, end = evidence_coordinates(tx, case_id, span.span_id)
    prior = delivered_archive_ranges(tx, case_id, actor, span.observation_id,
                                     span.stream, raw.digest)
    prior.extend((a, b, "") for a, b, _ in visible.get((span.observation_id, span.stream), ()))
    return range_gaps((start, end), prior)


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest, *,
                             visible_only=False):
    shown = material_delivered(tx, case_id, actor)
    # A bounded wire may have delivered just a prefix of a larger tool result.
    # Bind the receipt to the original stream and digest, never the unsent tail.
    captures = {}
    source = tx.observation(case_id, observation_id)
    raw = next((r for r in source.outputs if r.stream == stream and r.digest == blob_digest), None) if source else None
    def bounds(span):
        if not raw or not _authorized_stdout(tx.get(case_id), source):
            return None
        if span.observation_id != observation_id or span.stream != stream:
            return None
        _, bound, selected, start, end = evidence_coordinates(tx, case_id, span.span_id)
        if bound != span or selected.digest != blob_digest:
            return None
        return start, end

    for _, event in tx.actor_events(case_id, actor, kinds=("action", "material_delivered")):
        for pin, ref in event.get("evidence_prefixes", {}).items():
            span = tx.span(case_id, ref)
            if pin in shown and span and (interval := bounds(span)):
                start, end = interval
                captures[start] = max(captures.get(start, 0), end)
        result = event.get("result")
        if not isinstance(result, dict):
            continue
        for window in result.get("_search_windows", (result,)):
            if (window.get("observation_id") == observation_id and window.get("stream") == stream
                    and window.get("_archive_digest") == blob_digest
                    and window.get("material_ref") and "text" in window):
                start = window["start_byte"]
                captures[start] = max(captures.get(start, 0), window["end_byte"])
    windows = []
    for pin in shown:
        if not pin.startswith(f"window:{observation_id}:"):
            continue
        if visible_only and not raw_span_visible(tx, case_id, actor, pin):
            continue
        start, end = map(int, pin.split(":")[2:])
        if 0 <= start < end <= captures.get(start, 0):
            windows.append((start, end, ""))
    return windows + [
        (interval[0], interval[1], "")
        for pin in shown
        if pin.startswith("E")
        for span in (tx.span(case_id, pin),)
        if span and (interval := bounds(span))
        and (not visible_only or raw_span_visible(tx, case_id, actor, pin))
    ]


def inspection_visible(tx, case_id, actor, result, allow_text):
    """Verify the exact historical range again before wire dispatch, without a new grant."""
    if not allow_text:
        return False
    pin = result.get("evidence_id")
    span = tx.span(case_id, pin)
    if not span or not delivery_receipt(tx, case_id, actor, pin):
        return False
    row = tx.observation(case_id, span.observation_id)
    if not _authorized_stdout(tx.get(case_id), row) or result.get("observation_id") != span.observation_id:
        return False
    try:
        raw = capture_for(row, span)
        capture = _read_capture(tx, case_id, raw)
        start, end = line_bounds(raw, capture, span.start_line, span.end_line)
        return result.get("byte_range") == [start, end] and capture[start:end] == result["text"].encode()
    except (DomainError, RawOutputError):
        return False


def bounded_lookup(tx, case, allow_text, reserve=None):
    case_id = case.case_id

    @cache
    def lookup(ref, *, explicit=False):
        if not ref.startswith("E") or not allow_text:
            return None
        try:
            evidence_source(tx, case_id, ref, verify_archive=False)
            return ref
        except BudgetExceeded:
            raise
        except (DomainError, KeyError):
            return None
        return None

    return lookup


def material(tx, case_id, ref, *, allow_model_raw_output, read_capture=None):
    if ref.startswith("E") and not allow_model_raw_output:
        return None
    try:
        _, span = evidence_source(tx, case_id, ref, read_capture=read_capture)
    except (DomainError, KeyError):
        return None
    return span.span_id


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        operation=source.command, observed_at=source.collected_at, span=span,
    )
