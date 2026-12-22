"""Observation tools over authorized, immutable captures."""

from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import uuid4

from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from anthill.case.records import current_epochs
from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import capture_for, verify_slice
from anthill.evidence.coverage import range_gaps
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES, MissingLine
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.search import SEARCH_PAGE_SIZE, prepare_search
from anthill.evidence.windows import (
    cached_window,
    delivered_before,
    metered_ranges,
    new_bytes,
    public_window,
    retain_window,
)
from anthill.host.budget import BudgetResource, charge, reserve_tool, settle_tool
from anthill.host.history import delivery_receipt
from anthill.host.policy import authorized_stdout

ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]
Offset = Annotated[int, Field(strict=True, ge=0)]


class SearchObservations(StrictModel):
    """Search full stdout. Return 10 matching lines at most, with text and line numbers.
    Counts apply only to this page. Use page to jump directly. Pass matches[].read with purpose to
    read_observation for context."""

    observations: tuple[ObservationId, ...] = Field(
        min_length=1,
        max_length=4,
        description="Distinct O IDs in search order.",
    )
    query: str = Field(
        min_length=1, max_length=256, description="Literal by default, ≤256 UTF-8 bytes."
    )
    purpose: ProposalText = Field(
        max_length=1600, description="What should this search of captured output clarify and why?",
    )
    regex: bool = Field(default=False, description="Use RE2 syntax.")
    ignore_case: bool = Field(default=False, description="Ignore case.")
    page: int = Field(
        default=1, ge=1, strict=True,
        description="1-based page. Use next_page to continue with the same inputs.",
    )

    @field_validator("observations")
    @classmethod
    def distinct(cls, refs):
        if len(set(refs)) != len(refs):
            raise PydanticCustomError(
                "evidence_duplicate_observations", "Use distinct observation references."
            )
        return refs

    @field_validator("query")
    @classmethod
    def bounded_query(cls, value):
        if len(value.encode("utf-8")) > 256:
            raise PydanticCustomError(
                "evidence_query_too_long", "Keep search query within 256 UTF-8 bytes."
            )
        return value


Line = Annotated[int, Field(strict=True, ge=1)]


class ReadObservation(StrictModel):
    """Read a range of an existing Observation. Each Observation captures device output
    at a specific point in time. Rereading the same range returns the same original
    content even if the device state changes. Without a range, return the first window.
    Use lines or byte_range to read a specific range. Each window is limited to 32768 bytes.
    Follow continuation, when provided, to read additional requested content.
    Include purpose on every read, including continuation and restore requests.
    Changing purpose does not bypass repeated read limits.
    next_byte indicates a window boundary in the archive, not unread or currently invisible content.
    Cite via record_evidence using global lines."""

    model_config = {
        "json_schema_extra": {
            "not": {
                "required": ["lines", "byte_range"],
                "properties": {"lines": {"type": "array"}, "byte_range": {"type": "array"}},
            },
        }
    }

    observation: ObservationId = Field(
        description="O ID (e.g. O1) for archived stdout, not an evidence or span reference.",
    )
    purpose: ProposalText = Field(
        max_length=1600,
        description="What specifically should this read confirm, rule out, or explore further? "
                    "When reviewing an existing observation, state what to recheck.",
    )
    lines: tuple[Line, Line] | None = Field(
        default=None, description="One-based inclusive [start, end], paged by bytes. "
                                  "Omit when using byte_range."
    )
    byte_range: tuple[Offset, Offset] | None = Field(
        default=None,
        description=f"Exact UTF-8 aligned [start, end), at most {OBSERVATION_WINDOW_BYTES} bytes.",
    )

    @field_validator("lines", "byte_range", mode="wrap")
    @classmethod
    def valid_range(cls, value, handler, info):
        if value is None:
            return None
        lines = info.field_name == "lines"
        try:
            start, end = handler(value)
        except ValidationError:
            pass
        else:
            if start < end or (lines and start == end):
                return start, end
            if start == end:
                raise PydanticCustomError(
                    "evidence_invalid_byte_range",
                    "Empty byte_range. Select 0 <= start < end <= captured_bytes "
                    "or omit byte_range to read the first window.",
                )
        if lines:
            raise PydanticCustomError(
                "evidence_invalid_line_range",
                "Use an inclusive line range [start, end] with 1 <= start <= end.",
            )
        raise PydanticCustomError(
            "evidence_invalid_byte_range",
            "Provide a non-empty half-open byte_range [start, end) with 0 <= start < end.",
        )

    def line_selector(self) -> dict[str, int]:
        """Select the entire inclusive range before applying the byte limit."""
        if self.lines is None:
            raise ValueError("line selector required")
        first, last = self.lines
        return {"line": first, "before": 0, "after": last - first}

    @model_validator(mode="after")
    def one_window(self) -> Self:
        if self.lines is not None and self.byte_range is not None:
            raise PydanticCustomError(
                "evidence_read_window_conflict",
                "Provide either byte_range or lines (not both) when reading an observation.",
                {"field": "byte_range"},
            )
        return self
class RecordEvidence(StrictModel):
    """Record minimal sufficient excerpts from an authorized observation in the shared
    Evidence Pool. Use separate ranges for disjoint excerpts. Invalid ranges reject
    the whole batch. You can share valid Evidence IDs without reading the text.
    An empty selection records no evidence and does not establish absence.
    Recording evidence never releases observation windows. Context limits still apply."""

    observation_id: ObservationId = Field(description="Authorized observation ID, e.g. O7.")
    line_ranges: list[tuple[Line, Line]] = Field(
        description=(
            "Inclusive [first, last] pairs using global line numbers starting at 1. "
            "Include relevant facts and necessary context. Use [] to select nothing."
        )
    )


class SearchEvidence(StrictModel):
    """Find shared E IDs and metadata in this case using optional exact filters.
    Use next_after as after with identical filters. Omit after when changing filters.
    Use inspect_evidence for text. An empty page cannot prove absence."""

    purpose: ProposalText = Field(
        max_length=1600, description="What question should the saved evidence help answer and why?",
    )
    observation_id: ObservationId | None = Field(None, description="Exact source observation ID.")
    device: str | None = Field(None, description="Exact device name.")
    command: str | None = Field(None, description="Exact source command.")
    after: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")] | None = Field(
        None, description="Use next_after from the previous page with the same filters."
    )


def search_evidence(tx, case_id, actor, args: SearchEvidence, *, material):
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    rows = tx.spans(case_id, limit=-1, device=args.device, command=args.command)
    matches = []
    for span in reversed(rows):
        if args.after and int(span.span_id[1:]) <= int(args.after[1:]):
            continue
        if args.observation_id and args.observation_id != span.observation_id:
            continue
        if material(tx, case_id, span.span_id) != span.span_id:
            continue
        if len(matches) == 12:
            return {"matches": matches, "next_after": matches[-1]["ref"]}
        matches.append({
            "ref": span.span_id, "observation_id": span.observation_id,
            "device": span.device, "command": span.command,
            "byte_range": [span.start_byte, span.end_byte],
            "coverage": span.coverage.completeness.value,
        })
    return {"matches": matches, "next_after": None}


class InspectEvidenceAction(StrictModel):
    """Restore original text for an authorized Evidence ID even if already referenceable.
    If visible, the result may point to the observation instead. Check citation status.
    INDEX_ONLY IDs can be shared. Inspect them before citing them as evidence.
    HISTORICAL_ONLY cannot be cited as current."""

    ref: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")] = Field(description="Evidence ID, e.g. E7.")


class EvidenceRangeError(ContractViolation):
    def __init__(self, index, first, last, count):
        super().__init__("EVIDENCE_LINE_RANGE_INVALID")
        self.detail = {
            "field_path": f"line_ranges[{index}]", "submitted": [first, last],
            "line_count": count, "committed": False,
            "message": f"Use global inclusive lines 1 <= first <= last <= {count}. "
                       "Correct or remove this pair and resubmit all desired ranges.",
        }


def _line_bounds(data, selections):
    """Resolve all inclusive LF line pairs before any write. Preserve CRLF and final bytes."""
    if not selections:
        return []
    starts = [0]
    while (pos := data.find(b"\n", starts[-1])) >= 0:
        starts.append(pos + 1)
    if starts[-1] != len(data):
        starts.append(len(data))
    ranges = []
    for index, (first, last) in enumerate(selections):
        if not first <= last < len(starts):
            raise EvidenceRangeError(index, first, last, len(starts) - 1)
    for first, last in dict.fromkeys(selections):
        start, end = starts[first - 1], starts[last]
        try:
            data[start:end].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from exc
        ranges.append((start, end))
    return ranges


def inspect(tx, case_id, actor, args: InspectEvidenceAction | RecordEvidence, *,
            material, allow_text, epochs=None):
    """Select or restore exact bytes. Only subsequent wire confirmation grants citation."""
    creating = isinstance(args, RecordEvidence)
    span = None if creating else tx.span(case_id, args.ref)
    if not allow_text or (not creating and (not span or span.span_id != args.ref)):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    oid = args.observation_id if creating else span.observation_id
    source = tx.observation(case_id, oid)
    if not authorized_stdout(tx.get(case_id), source) or source.observation_id != oid:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    current = (source.matches_epochs(current_epochs(tx, case_id))
               and (not epochs or source.matches_epochs(epochs))
               and observation_fresh(source, datetime.now(UTC)))
    if not current and (creating or not delivery_receipt(tx, case_id, actor, args.ref)):
        raise PermissionDenied("EVIDENCE_VERSION_MISMATCH")
    raw = next(r for r in source.raw_output_refs if r.stream == "stdout")
    if span and capture_for(source, span) != raw:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    if creating and not args.line_ranges:
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {"status": "UNCHANGED", "observation_id": oid, "evidence_refs": []}
    reserve_tool(tx, case_id, {
        BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes,
    }, uuid4().hex, settle=True)
    data = tx.raw_outputs(case_id).read_capture(raw.digest, raw.captured_bytes, account=lambda _: None)
    if creating:
        bounds = _line_bounds(data, args.line_ranges)
        prior = metered_ranges(tx, case_id, actor, oid, raw)
        cost = 0
        for start, end in bounds:
            cost += sum(b - a for a, b in range_gaps((start, end), prior))
            prior.append((start, end, ""))
        if cost:
            reserve_tool(tx, case_id, {BudgetResource.MODEL_RAW_BYTES: cost}, uuid4().hex, settle=True)
        # Host dispatch wraps the entire action and its resource changes in one savepoint.
        before = tx.changes
        pins = [register_span(tx, case_id, oid, raw, start, data[start:end]).span_id
                for start, end in bounds]
        receipt = {"status": "RECORDED", "observation_id": oid, "evidence_refs": pins}
        if tx.changes == before:
            receipt.update(status="UNCHANGED", message="These spans already exist. No new evidence was created.")
        return receipt

    start, end = span.start_byte, span.end_byte
    verify_slice(source, raw, span, data[start:end])
    try:
        text = data[start:end].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from exc
    result = {
        "evidence_id": span.span_id, "observation_id": oid, "device": span.device,
        "command": span.command, "stream": span.stream, "byte_range": [start, end],
        "lines_read": [data.count(b"\n", 0, start) + 1, data.count(b"\n", 0, end - 1) + 1],
        "coverage": span.coverage.completeness.value, "truncated": source.truncated or span.truncated,
        "coverage_domain": span.coverage.domain, "negative_proof": span.coverage.negative_proof.value,
        "version": span.version.model_dump(mode="json", exclude_none=True),
        "capture_complete": span.capture_complete, "collected_at": source.collected_at.isoformat(),
        "text": text,
    }
    if not current:
        return {**result, "status": "HISTORICAL_ONLY", "current_citation": False}
    if material(tx, case_id, span.span_id) != span.span_id:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    cost = new_bytes(tx, case_id, actor, oid, raw, (start, end))
    if cost:
        reserve_tool(tx, case_id, {BudgetResource.MODEL_RAW_BYTES: cost}, uuid4().hex, settle=True)
    return {**result, "status": "CURRENT",
            "material_ref": span.span_id, "start_byte": start, "end_byte": end,
            "_archive_digest": raw.digest}


def explain_empty_range(tx, case_id, args, details):
    """Enrich a schema rejection only for a current, authorized observation."""
    bounds = args.get("byte_range")
    if (len(details) != 1 or details[0]["error_type"] != "evidence_invalid_byte_range"
            or not isinstance(bounds, list) or len(bounds) != 2
            or not all(type(v) is int for v in bounds) or bounds[0] != bounds[1]):
        return
    row = tx.observation(case_id, args["observation"])
    if (not authorized_stdout(tx.get(case_id), row)
            or not row.matches_epochs(current_epochs(tx, case_id))
            or not observation_fresh(row, datetime.now(UTC))):
        return
    size = next(r.captured_bytes for r in row.raw_output_refs if r.stream == "stdout")
    if bounds[0] >= size:
        details[0].update(
            code="END_OF_OBSERVATION", captured_bytes=size,
            message=f"The end of this capture is byte offset {size}. No more bytes follow. "
                    "Use existing material or select an earlier non-empty range.",
        )


def read_observation(
    tx,
    case_id,
    actor,
    proposal: ReadObservation,
    *,
    allow_model_raw_output,
    store,
    epochs,
):
    """Prepare a verified window or reuse an exact, still-authorized prior read."""
    if not allow_model_raw_output or store is None:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
    case = tx.get(case_id)
    observation_id = proposal.observation
    stream = "stdout"
    row = tx.observation(case_id, observation_id)
    if not authorized_stdout(case, row):
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    ref = next(item for item in row.raw_output_refs if item.stream == stream)
    if (
        not row.matches_epochs(epochs)
        or not row.matches_epochs(current_epochs(tx, case_id))
        or not observation_fresh(row, datetime.now(UTC))
    ):
        raise PermissionDenied("ARCHIVE_SOURCE_STALE")
    bounds = proposal.byte_range
    if bounds is None:
        bounds = (0, min(ref.captured_bytes, OBSERVATION_WINDOW_BYTES))
    if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > OBSERVATION_WINDOW_BYTES:

        def invalid_range(fresh, value, error):
            past_end = bounds[0] >= ref.captured_bytes
            return {
                "status": "ARCHIVE_RANGE_INVALID",
                "max_window_bytes": OBSERVATION_WINDOW_BYTES,
                "captured_bytes": ref.captured_bytes,
                "errors": [
                    {
                        "field": "byte_range",
                        "code": "END_OF_OBSERVATION" if past_end else "ARCHIVE_RANGE_INVALID",
                        "submitted": list(bounds),
                        "guidance": (
                            f"The capture ends at byte offset {ref.captured_bytes}. "
                            "Use existing material or select an earlier range." if past_end else
                            f"Use 0 <= start < end <= {ref.captured_bytes}, "
                            f"at most {OBSERVATION_WINDOW_BYTES} bytes. "
                            "Omit byte_range to read the first window."
                        ),
                    }
                ],
            }

        async def no_read():
            return None

        return no_read, invalid_range
    if proposal.lines is not None:
        selectors = proposal.line_selector()
    else:
        selectors = dict(byte_range=bounds)
    read_raw_output = store.read_raw_output
    archive = store.raw_outputs(case_id)
    stamp = tuple(archive.archive_stamp(ref.digest, ref.captured_bytes))

    def current(fresh):
        source = fresh.observation(case_id, observation_id)
        try:
            unchanged = archive.archive_stamp(ref.digest, ref.captured_bytes) == stamp
        except ContractViolation:
            return False
        return (
            source == row
            and fresh.get(case_id).task == case.task
            and authorized_stdout(fresh.get(case_id), row)
            and row.matches_epochs(current_epochs(fresh, case_id))
            and observation_fresh(row, datetime.now(UTC))
            and unchanged
        )

    def present(current_tx, result):
        window = public_window(result, proposal, ref)
        window["_redelivered"] = delivered_before(current_tx, case_id, actor, window)
        return window

    hit = cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp,
                        first=proposal.byte_range is None and proposal.lines is None)
    if hit is not None:
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

        async def reuse(result=hit):
            return result

        def commit_reuse(fresh, value, error):
            if error:
                return {"status": error}
            if not current(fresh):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            return {**present(fresh, value), "reused": True}

        return reuse, commit_reuse
    lease = f"archive:{actor}:{uuid4().hex}"

    upper = (0, ref.captured_bytes) if proposal.lines is not None else bounds
    quotas = {
        BudgetResource.EVIDENCE_ACCESS: 1,
        BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
    }
    required = new_bytes(tx, case_id, actor, observation_id, ref, upper)
    if required:
        quotas[BudgetResource.MODEL_RAW_BYTES] = min(OBSERVATION_WINDOW_BYTES, required)
    reserve_tool(tx, case_id, quotas, lease)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    async def run():
        try:
            value = read_raw_output(
                case, observation_id, stream, observation_window=True, account=account, **selectors,
            )
        except MissingLine as exc:
            value = exc
        if archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp:
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        return value

    def commit(fresh, value, error):
        def settle(raw_bytes):
            settle_tool(
                fresh, case_id, lease,
                {
                    BudgetResource.EVIDENCE_ACCESS: 1,
                    BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                    **({BudgetResource.MODEL_RAW_BYTES: raw_bytes} if raw_bytes else {}),
                },
            )

        if value is None or error or not current(fresh):
            settle(0)
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        if isinstance(value, MissingLine):
            settle(0)
            count = value.line_count
            return {
                "status": "ARCHIVE_RANGE_INVALID", "observation_id": observation_id,
                "errors": [{
                    "field": "lines", "code": "END_OF_OBSERVATION",
                    "submitted": list(proposal.lines), "line_count": count,
                    "guidance": (f"Use existing material or select a line in 1..{count}."
                                 if count else "The capture has no lines."),
                }],
            }
        feedback = retain_window(fresh, case, proposal, value, ref, selectors, stamp)
        if "material_ref" not in feedback:
            settle(0)
            return feedback
        settle(new_bytes(fresh, case_id, actor, observation_id, ref, (feedback["start_byte"], feedback["end_byte"])))
        return present(fresh, feedback)

    return run, commit


def search_feedback(sources, locations, proposal, *, has_more):
    truncated = any(item["truncated"] for item in sources)
    return {
        "status": "OK",
        **sources[0],
        "_other_sources": sources[1:],
        "matching": "regex" if proposal.regex else "literal",
        "ignore_case": proposal.ignore_case,
        "truncated": truncated,
        "page": proposal.page,
        "page_size": SEARCH_PAGE_SIZE,
        "has_more": has_more,
        "next_page": proposal.page + 1 if has_more else None,
        "search_complete": not has_more,
        "match_locations": locations,
        "meaning": (
            "Search complete. No matching text was found in the entire archived output. "
            "This does not establish the absence of the underlying network event."
            if not locations and not truncated and proposal.page == 1
            else "Locations in verified captures only, not a citation or absence."
            + (" Capture truncated." if truncated else "")
            + (" More matches. Use next_page as page with the same inputs." if has_more else "")
            + (" Page out of range. Try page 1." if not locations and proposal.page > 1 else "")
        ),
    }


def prepare_archive_search(tx, case_id, actor, proposal: SearchObservations, *, store, allow_text, epochs):
    if store is None or not allow_text:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
    return prepare_search(tx, case_id, actor, proposal, store=store, epochs=epochs,
                          feedback=search_feedback)


PERMISSION_GUIDANCE = {
    "ARCHIVE_SOURCE_STALE": "Obtain current authorized evidence before restoring this text.",
    "ARCHIVE_SOURCE_UNAVAILABLE": "Use another authorized observation or obtain current evidence.",
    "ARCHIVE_TEXT_DISABLED": "Raw archive text is unavailable; use authorized structured evidence.",
    "EVIDENCE_VERSION_MISMATCH": "Use a current authorized observation.",
    "EVIDENCE_UNAVAILABLE": "Use a current evidence reference available to you.",
}
