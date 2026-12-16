"""Check authorized observations and verify immutable source ranges."""

from functools import cache, lru_cache

from anthill.case.records import current_epochs
from anthill.case.result import SourceBinding
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.anchors import capture_for, stdout_source, verify_slice, verify_source
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES, RawOutputError
from anthill.host.budget import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.host.history import delivery_receipt, material_delivered, raw_span_visible
from anthill.host.policy import authorized_stdout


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


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest, *,
                             visible_only=False):
    return [
        (span.start_byte, span.end_byte, span.slice_digest)
        for pin in material_delivered(tx, case_id, actor)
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
        data = archive.read_range(raw.digest, raw.captured_bytes, span.start_byte, span.end_byte).data
        verify_slice(row, raw, span, data)
        return data == result["text"].encode()
    except (DomainError, RawOutputError):
        return False


def bounded_lookup(tx, case, epochs, allow_text, reserve=None):
    case_id = case.case_id
    remaining = None
    captures = {}

    @cache
    def lookup(ref):
        nonlocal remaining
        if not ref.startswith("E") or not allow_text:
            return None
        try:
            row, span = evidence_source(tx, case_id, ref, epochs=epochs, verify_archive=False)
            if span.end_byte - span.start_byte > MAX_WINDOW_BYTES:
                return None
            raw = capture_for(row, span)
            key = raw.digest, raw.captured_bytes
            if remaining is None:
                remaining = min(MAX_CAPTURE_BYTES, tx.budget(case_id)[1].available(BudgetResource.ARCHIVE_SCAN_BYTES))
            if key not in captures:
                if raw.captured_bytes > remaining:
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
        except (DomainError, RawOutputError, KeyError):
            return None
        return None

    return lookup


def material(tx, case_id, ref, *, epochs, allow_model_raw_output):
    if ref.startswith("E") and not allow_model_raw_output:
        return None
    try:
        _, span = evidence_source(tx, case_id, ref, epochs=epochs)
    except (DomainError, KeyError):
        return None
    return span.span_id


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        operation=source.operation, version=source.version, span=span,
    )
