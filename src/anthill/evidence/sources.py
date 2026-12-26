"""Check authorized observations and verify immutable source ranges."""

from functools import cache, lru_cache
from hashlib import sha256
from itertools import pairwise
from uuid import uuid4

from anthill.host.budget import BudgetResource, reserve_tool

from anthill.case.result import SourceBinding
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.anchors import (
    capture_for, span_source, window_ref,
)
from anthill.evidence.coverage import range_gaps
from anthill.host.exceptions import BudgetExceeded
from anthill.host.policy import authorize_observation, authorized_stdout


def evidence_metadata(observation, span):
    """Public locator derived from an authorized source, without archive I/O."""
    return {
        "evidence_id": span.span_id, "observation_id": span.observation_id,
        "device": observation.device, "command": observation.command,
        "stream": span.stream, "line_range": [span.start_line, span.end_line],
    }


def public_window(body, index):
    """Label shared lines without expanding overlapping excerpts more than once."""
    first, last = body["line_range"]
    matches = [item for item in index
               if item["observation_id"] == body["observation_id"]
               and item["stream"] == body["stream"]
               and item["line_range"][0] <= last and first <= item["line_range"][1]]
    if not matches:
        yield body
        return
    edges = {first, last + 1}
    for item in matches:
        a, b = item["line_range"]
        edges.update((max(a, first), min(b, last) + 1))
    lines = body["text"].split("\n")
    for left, right in pairwise(sorted(edges)):
        text = "\n".join(lines[left-first:right-first])
        if right <= last or body["text"].endswith("\n"):
            text += "\n"
        part = dict(body, line_range=[left, right - 1], text=text)
        covering = [item for item in matches
                    if item["line_range"][0] <= left <= item["line_range"][1]]
        if covering:
            covering.sort(key=lambda item: item["line_range"] != part["line_range"])
            part["evidence_id"] = covering[0]["evidence_id"]
            if covering[0]["line_range"] != part["line_range"]:
                part["partial"] = True
            if len(covering) > 1:
                part["also_in"] = [item["evidence_id"] for item in covering[1:]]
        yield part


def authorized_source(case, observation, stream):
    return (observation is not None and observation.case_id == case.case_id
            and observation.status == "SUCCEEDED"
            and any(raw.stream == stream for raw in observation.outputs)
            and authorize_observation(case.task, observation))


def verified_restore(tx, case_id, result, material):
    """Bind cached text to its exact current archive slice before any projection."""
    pin = result.get("material_ref")
    if pin and pin.startswith("window:"):
        oid = result["observation_id"]
        source = tx.observation(case_id, oid)
        if (not authorized_stdout(tx.get(case_id), source)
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
    return None


def evidence_source(tx, case_id, ref):
    """Resolve the case-local immutable locator under current task authority."""
    source, span = span_source(tx, case_id, ref)
    if not authorized_source(tx.get(case_id), source, span.stream):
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
    """Cache authorized source resolution only for the current transaction."""
    @lru_cache(maxsize=128)
    def lookup(pin):
        return evidence_source(tx, case_id, pin)

    return lookup


def outstanding_ranges(tx, case_id, actor, span, visible):
    """Unfulfilled bytes after confirmed receipts and this candidate's exact slices."""
    row, span, raw, start, end = evidence_coordinates(tx, case_id, span.span_id)
    prior = delivered_archive_ranges(tx, case_id, actor, span.observation_id,
                                     span.stream, raw.digest)
    prior.extend((a, b, "") for a, b, _ in visible.get((span.observation_id, span.stream), ()))
    return range_gaps((start, end), prior)


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest, *,
                             visible_only=False):
    """Use only complete, confirmed model attempts, including pre-registration reads."""
    from anthill.context.working_set_facts import Indeterminate, read_attempts

    try:
        attempts = read_attempts(tx, case_id, actor)
    except Indeterminate:
        return []
    return [(part.start, part.end, "")
            for attempt in (attempts[-1:] if visible_only else attempts) if attempt.completed
            for part in attempt.actual.spans
            if (part.source.observation_id, part.source.stream, part.source.blob_digest)
            == (observation_id, stream, blob_digest)]


def bounded_lookup(tx, case, allow_text, reserve=None):
    case_id = case.case_id

    @cache
    def lookup(ref, *, explicit=False):
        if not ref.startswith("E") or not allow_text:
            return None
        try:
            evidence_source(tx, case_id, ref)
            return ref
        except BudgetExceeded:
            raise
        except (DomainError, KeyError):
            return None

    return lookup


def material(tx, case_id, ref, *, allow_model_raw_output):
    if ref.startswith("E") and not allow_model_raw_output:
        return None
    try:
        _, span = evidence_source(tx, case_id, ref)
    except (DomainError, KeyError):
        return None
    return span.span_id


def bind_source(source, span) -> SourceBinding:
    """Freeze the original collection window and the exact immutable coordinates."""
    return SourceBinding(
        operation=source.command, observed_at=source.collected_at, span=span,
    )
