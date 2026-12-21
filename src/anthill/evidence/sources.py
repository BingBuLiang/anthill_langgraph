"""Check authorized observations and verify immutable source ranges."""

from datetime import UTC, datetime
from functools import cache, lru_cache
from hashlib import sha256

from anthill.case.records import current_epochs
from anthill.case.result import SourceBinding
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.anchors import (
    capture_for, span_bytes, stdout_source, verify_slice, verify_source, window_ref,
)
from anthill.evidence.coverage import range_gaps
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError
from anthill.evidence.read_reuse import observation_fresh
from anthill.host.budget import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.host.history import delivery_receipt, material_delivered, raw_span_visible
from anthill.host.policy import authorized_stdout


def verified_restore(tx, case_id, result, material):
    """Bind cached text to its exact current archive slice before any projection."""
    pin = result.get("material_ref")
    if pin and pin.startswith("window:"):
        oid = result["observation_id"]
        source = tx.observation(case_id, oid)
        if (not authorized_stdout(tx.get(case_id), source)
                or not source.matches_epochs(current_epochs(tx, case_id))
                or not observation_fresh(source, datetime.now(UTC))
                or result.get("_source_digest") != sha256(source.model_dump_json().encode()).hexdigest()):
            return None
        raw = next(r for r in source.raw_output_refs if r.stream == "stdout")
        start, end = result["start_byte"], result["end_byte"]
        if (pin != window_ref(oid, start, end) or result["stream"] != "stdout"
                or result["_archive_digest"] != raw.digest):
            return None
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
    if not span or (
        span.observation_id != result.get("observation_id")
        or span.stream != result.get("stream")
        or span.start_byte != result.get("start_byte")
        or span.end_byte != result.get("end_byte")
        or span.blob_digest != result.get("_archive_digest")
        or not isinstance(result.get("text"), str)
        or sha256(result["text"].encode()).hexdigest() != span.slice_digest
    ):
        raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
    return span


def evidence_source(tx, case_id, ref, *, epochs=None, verify_archive=True, read_capture=None):
    """Resolve a current immutable stdout range. A source ID alone confers no delivery."""
    source, span = stdout_source(tx, case_id, ref)
    if not authorized_stdout(tx.get(case_id), source):
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    if not source.matches_epochs(current_epochs(tx, case_id)) or (
        epochs and not source.matches_epochs(epochs)
    ):
        raise ContractViolation("EVIDENCE_VERSION_MISMATCH")
    verify_source(tx, case_id, source, span, verify_archive=verify_archive, read_capture=read_capture)
    return source, span


def source_is_current(tx, case_id, pin, *, lookup=None):
    try:
        lookup(pin) if lookup is not None else evidence_source(tx, case_id, pin)
    except DomainError:
        return False
    return True


def validation_sources(tx, case_id, epochs):
    """Reuse verified bytes within a Result check, never across transactions."""

    @lru_cache(maxsize=8)
    def read_capture(digest, size):
        return tx.raw_outputs(case_id).read_capture(digest, size, account=lambda _: None)

    @lru_cache(maxsize=128)
    def lookup(pin):
        return evidence_source(tx, case_id, pin, epochs=epochs, read_capture=read_capture)

    return lookup, read_capture


def outstanding_ranges(tx, case_id, actor, span, visible):
    """Unfulfilled bytes after confirmed receipts and this candidate's exact slices."""
    prior = delivered_archive_ranges(tx, case_id, actor, span.observation_id,
                                     span.stream, span.blob_digest)
    prior.extend((a, b, "") for a, b, _ in visible.get((span.observation_id, span.stream), ()))
    return range_gaps((span.start_byte, span.end_byte), prior)


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest, *,
                             visible_only=False):
    shown = material_delivered(tx, case_id, actor)
    # A bounded wire may have delivered just a prefix of a larger tool result.
    # Bind the receipt to the original stream and digest, never the unsent tail.
    captures = {}
    for _, event in tx.actor_events(case_id, actor, kinds=("action", "material_delivered")):
        for pin, ref in event.get("evidence_prefixes", {}).items():
            span = tx.span(case_id, ref)
            if (pin in shown and span and span.observation_id == observation_id
                    and span.stream == stream and span.blob_digest == blob_digest):
                captures[span.start_byte] = max(captures.get(span.start_byte, 0), span.end_byte)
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
        (span.start_byte, span.end_byte, span.slice_digest)
        for pin in shown
        if pin.startswith("E")
        for span in (tx.span(case_id, pin),)
        if (
            span
            and span.observation_id == observation_id
            and span.stream == stream
            and span.blob_digest == blob_digest
            and (not visible_only or raw_span_visible(tx, case_id, actor, pin))
        )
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
    if (
        not authorized_stdout(tx.get(case_id), row)
        or result.get("observation_id") != span.observation_id
        or result.get("byte_range") != [span.start_byte, span.end_byte]
    ):
        return False
    try:
        raw = capture_for(row, span)
        archive = tx.raw_outputs(case_id)
        data = span_bytes(archive, raw, span)
        verify_slice(row, raw, span, data)
        return data == result["text"].encode()
    except (DomainError, RawOutputError):
        return False


def bounded_lookup(tx, case, epochs, allow_text, reserve=None):
    case_id = case.case_id
    remaining = None
    captures = {}

    @cache
    def lookup(ref, *, explicit=False):
        nonlocal remaining
        if not ref.startswith("E") or not allow_text:
            return None
        try:
            row, span = evidence_source(tx, case_id, ref, epochs=epochs, verify_archive=False)
            raw = capture_for(row, span)
            key = raw.digest, raw.captured_bytes
            if remaining is None:
                remaining = min(MAX_CAPTURE_BYTES, tx.budget(case_id)[1].available(BudgetResource.ARCHIVE_SCAN_BYTES))
            if key not in captures:
                if raw.captured_bytes > remaining:
                    if explicit:
                        raise BudgetExceeded("ARCHIVE_SCAN_BUDGET")
                    return None
                remaining -= raw.captured_bytes
                if reserve:
                    reserve(raw.captured_bytes)
                captures[key] = tx.raw_outputs(case_id).read_capture(*key, account=lambda _: None)
            data = captures[key][span.start_byte:span.end_byte]
            verify_slice(row, raw, span, data)
            return span.span_id
        except BudgetExceeded:
            raise
        except (DomainError, KeyError) as error:
            if explicit and str(error) in {"EVIDENCE_VERSION_MISMATCH", "EVIDENCE_OBSERVATION_EXPIRED"}:
                raise PermissionDenied("EVIDENCE_VERSION_MISMATCH") from None
            return None
        return None

    return lookup


def material(tx, case_id, ref, *, epochs, allow_model_raw_output, read_capture=None):
    if ref.startswith("E") and not allow_model_raw_output:
        return None
    try:
        _, span = evidence_source(tx, case_id, ref, epochs=epochs, read_capture=read_capture)
    except (DomainError, KeyError):
        return None
    return span.span_id


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        operation=source.operation, version=source.version, span=span,
    )
