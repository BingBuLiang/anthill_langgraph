"""One candidate's authorized raw slices, shared by history and evidence projection."""

from dataclasses import dataclass
from hashlib import sha256
from json import loads
from typing import TYPE_CHECKING

from pydantic_core import to_json

from anthill.context.capacity import Measurement
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.anchors import window_ref
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.evidence.sources import evidence_source
from anthill.evidence.sources import evidence_coordinates
from anthill.host.history import covered_spans, evidence_capture, projected_results, raw_spans, search_hits

if TYPE_CHECKING:
    from anthill.context.decision_projection import Coverage, Decisions
    from anthill.context.working_set import Selection
    from anthill.context.working_set_facts import Access, Facts


@dataclass(frozen=True)
class RequestSelection:
    facts: "Facts"
    access: "Access"
    choice: "Selection"
    batch: tuple[int, ...]


class RequestRevision(dict):
    """Non-serialized selection shared by the candidates of one logical input."""

    coverage: "Coverage"
    decisions: "Decisions | None" = None

    def __init__(self, revision, request, reductions):
        super().__init__(revision)
        self.request = request
        self.reductions = reductions

    def seal(self, view):
        # Bind the complete validated candidate, including locators and the manifest.
        # This digest is private to the request, never serialized or reused across turns.
        self.validated = sha256(to_json(view)).digest()

    def matches(self, view):
        return self.validated == sha256(to_json(view)).digest()


def freeze(tx, case, actor, events, roles, authorize, *, expected=None):
    from anthill.context.working_set import K, select
    from anthill.context.working_set_facts import Indeterminate, request_access, request_facts

    try:
        facts = request_facts(tx, case, actor, events, require_protection=True)
        access = request_access(tx, facts, roles, authorize)
        batch = tuple(e["sequence"] for e in events)
        if expected is not None:
            if (facts, access, batch) != (expected.facts, expected.access, expected.batch):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            return expected
        return RequestSelection(facts, access, select(facts, K, access), batch)
    except Indeterminate as error:
        raise ContractViolation("CONTEXT_CHECKPOINT_INVALID") from error


@dataclass(frozen=True)
class Reduction:
    step: int
    removed: Ranges
    before: Measurement
    provider_limit: bool = False
    # Steps 1–4 may bring the original soft pressure below 70% but not to 55%.
    trigger: Measurement | None = None
    # Measured, ineffective earlier trials explain ordering only. Their bytes stay visible.
    ineffective: tuple[tuple[Ranges, Measurement, Measurement, bool], ...] = ()


def deferrable(choice, access):
    # Critical comparisons and integrity requirements cannot be satisfied by an index.
    required = Ranges(span for span, reasons in choice.protection_reasons
                      if any(r.kind in {"X", "P"} for r in reasons))
    return (choice.pending_delivery & access.recoverable) - required


def checked_omissions(choice, access, reductions):
    """Only an ordered, measured capacity decision may explain missing bytes."""
    if access is not None and (access.scope != choice.scope
                               or not access.authorized.covers(choice.selected_ranges)):
        raise ContractViolation("WORKING_SET_UNAUTHORIZED")
    if not reductions:
        return Ranges()
    from anthill.context.working_set import capacity_ranges

    unprotected, conditional = capacity_ranges(choice, access)
    removed = Ranges()
    for cut in reductions:
        hard = cut.before.blocked or cut.provider_limit
        soft = ((cut.trigger or cut.before).reached(70)
                and cut.before.tokens * 100 > cut.before.work * 55)
        tried = removed
        for ranges, before, after, rejected in cut.ineffective:
            if not (before.blocked or rejected) or after.improves(before, rejected=rejected):
                raise ContractViolation("WORKING_SET_CAPACITY_ORDER")
            tried |= ranges
        if cut.step == 5 and (hard or soft):
            eligible = unprotected
        elif cut.step == 6 and hard and not (unprotected - tried):
            eligible = conditional
        elif cut.step == 7 and hard and not ((unprotected | conditional) - tried):
            eligible = deferrable(choice, access)
        else:
            raise ContractViolation("WORKING_SET_CAPACITY_ORDER")
        if not cut.removed or not (eligible - removed).covers(cut.removed):
            raise ContractViolation("WORKING_SET_INVALID_REDUCTION")
        removed |= cut.removed
    return removed


def evidence_locator(tx, case, pin):
    """For authorized metadata only. Actual text must independently pass archive checks."""
    try:
        _, span = evidence_source(tx, case, pin, verify_archive=False)
    except (DomainError, KeyError):
        return None
    return span.span_id


def remaining(allowed, coverage, source, start, end):
    requested = Ranges([Span(source, start, end)])
    seen = Ranges(Span(source, a, b) for a, b, _ in coverage.get(
        (source.observation_id, source.stream), ()
    ))
    return (requested & allowed) - seen


def fragments(tx, pieces):
    """Each independently confirmable window has its own exact coordinates."""
    for piece in pieces.spans:
        source = piece.source
        oid = source.observation_id
        row = tx.observation(source.case_id, oid)
        raw = next(r for r in row.outputs if r.stream == source.stream)
        if raw.digest != source.blob_digest:
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        archive = tx.raw_outputs(source.case_id)
        start = piece.start
        while start < piece.end:
            end = min(piece.end, start + OBSERVATION_WINDOW_BYTES)
            data = archive.read_range(raw.digest, raw.captured_bytes, start, end,
                                      observation_window=True).data
            try:
                text = data.decode()
            except UnicodeDecodeError as error:
                if end == piece.end or error.reason != "unexpected end of data":
                    raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from error
                end = start + error.start
                text = data[:error.start].decode()
            yield {
                "observation_id": oid, "stream": source.stream, "text": text,
                "start_byte": start, "end_byte": end, "byte_range": [start, end],
                "material_ref": window_ref(oid, start, end),
            }
            start = end


def validate_candidate(tx, choice, view, searches, *, access=None, reductions=(), budget_gaps=None):
    """Recompute actual bytes independently from the structured candidate and the archive."""
    from anthill.context.checkpoint import _historical_rows, _units

    case, actor = choice.scope
    for turn, _, unit in _units(view):
        owner, reply, finished = tx.turn(case, turn)
        if owner != actor or not finished or reply is None:
            raise ContractViolation("WORKING_SET_HISTORY_MISMATCH")
        calls = reply.get("tool_calls", ())
        if isinstance(unit, dict):
            actions = unit["actions"]
        else:
            if unit[0] != reply or [m.get("tool_call_id") for m in unit[1:]] != [
                call["id"] for call in calls
            ]:
                raise ContractViolation("WORKING_SET_HISTORY_MISMATCH")
            actions = [loads(m["content"]) for m in unit[1:]]
        if len(actions) != len(calls):
            raise ContractViolation("WORKING_SET_HISTORY_MISMATCH")
        for action, call in zip(actions, calls, strict=True):
            if (action.get("name", call["function"]["name"]) != call["function"]["name"]
                    or any(hit not in searches() for hit in search_hits(action))):
                raise ContractViolation("WORKING_SET_HISTORY_MISMATCH")
    pins = {p for p in view["material_refs"] if p.startswith(("window:", "E"))}
    rows = projected_results(view, searches)
    for item in rows:
        if (isinstance(item, dict) and ("text" in item or "text_segments" in item)
                and "observation_id" in item and item.get("status") != "HISTORICAL_ONLY"
                and item.get("material_ref") not in pins):
            raise ContractViolation("WORKING_SET_UNBOUND_BODY")
    slices = raw_spans(tx, case, rows, pins)
    observed = []
    for (oid, stream), parts in slices[0].items():
        row = tx.observation(case, oid)
        raw = next(r for r in row.outputs if r.stream == stream)
        source = Source(case, oid, raw.digest, stream)
        for a, b, data in parts:
            span = Span(source, a, b)
            if not choice.selected_ranges.covers(Ranges([span])):
                raise ContractViolation("WORKING_SET_OUT_OF_BOUNDS")
            expected = fragments(tx, Ranges([span]))
            if data != b"".join(item["text"].encode() for item in expected):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            observed.append(span)
    if set(covered_spans(tx, case, slices, pins)) != pins:
        raise ContractViolation("WORKING_SET_RECEIPT_MISMATCH")
    manifest = view["source_revision"]["presentation"]
    coords = sorted((s.source.observation_id, s.source.stream, s.start, s.end) for s in observed)
    if coords != sorted(tuple(r[:4]) for r in manifest["resident"]):
        raise ContractViolation("WORKING_SET_PRESENTATION_MISMATCH")
    if manifest.get("historical") or any(_historical_rows(view)):
        pages = []
        for (turn, ordinal), row in _historical_rows(view):
            pin = row["evidence_id"]
            if pin in pins or row["current_citation"] is not False or tx.span(case, pin) is None:
                raise ContractViolation("WORKING_SET_HISTORICAL_RECEIPT")
            _, bound, raw, left, right, _ = evidence_capture(tx, case, pin)
            source = Source(case, bound.observation_id, raw.digest, bound.stream)
            for piece in (row,) if "text" in row else row.get("text_segments", ()):
                a, b = piece["byte_range"]
                span = Span(source, a, b)
                if not left <= a < b <= right:
                    raise ContractViolation("WORKING_SET_OUT_OF_BOUNDS")
                expected = "".join(item["text"] for item in fragments(tx, Ranges([span])))
                if piece["text"] != expected:
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                observed.append(span)
                pages.append([turn, ordinal, pin, a, b])
        if pages != manifest.get("historical", []):
            raise ContractViolation("WORKING_SET_PRESENTATION_MISMATCH")
    actual = Ranges(observed)
    if sum(s.end - s.start for s in observed) != sum(s.end - s.start for s in actual.spans):
        raise ContractViolation("WORKING_SET_DUPLICATE")
    omitted = checked_omissions(choice, access, reductions)
    for gap in manifest.get("outstanding", ()):
        if gap.get("reason") != "BUDGET_BLOCKED":
            continue
        if not tx.span(case, gap["ref"]):
            raise ContractViolation("WORKING_SET_INVALID_BUDGET_GAP")
        _, bound, raw, left, right = evidence_coordinates(tx, case, gap["ref"])
        a, b = gap["byte_range"]
        if not left <= a < b <= right:
            raise ContractViolation("WORKING_SET_INVALID_BUDGET_GAP")
        origin = Source(case, bound.observation_id, raw.digest, bound.stream)
        missing = Ranges([Span(origin, a, b)]) & choice.pending_delivery
        verified = (budget_gaps or {}).get(gap["ref"], Ranges())
        if not verified.covers(missing - omitted - actual):
            raise ContractViolation("WORKING_SET_INVALID_BUDGET_GAP")
        omitted |= missing - actual
    if choice.selected_ranges - actual != omitted or actual - choice.selected_ranges:
        raise ContractViolation("WORKING_SET_UNEXPLAINED_GAP")
    return actual
