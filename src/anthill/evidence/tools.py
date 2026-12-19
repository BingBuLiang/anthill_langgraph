"""Observation tools over authorized, immutable captures."""

from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import uuid4

from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from anthill.case.records import current_epochs
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import capture_for, verify_slice
from anthill.evidence.coverage import range_gaps
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES, MissingLine
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.search import prepare_search
from anthill.evidence.sources import delivered_archive_ranges
from anthill.evidence.windows import (
    cached_window,
    metered_ranges,
    new_bytes,
    public_window,
    retain_window,
)
from anthill.host.budget import BudgetResource, charge, reserve_tool, settle_tool
from anthill.host.history import delivery_receipt, raw_span_visible
from anthill.host.policy import authorized_stdout

ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]
Offset = Annotated[int, Field(strict=True, ge=0)]


class SearchObservations(StrictModel):
    """Locate literal text in archived stdout, one observation per page. Use matches[].read
    with read_observation for context. Empty matches apply only to this page.
    Follow next_cursor. Locations are not citations."""

    observations: tuple[ObservationId, ...] = Field(
        min_length=1,
        max_length=4,
        description="Distinct O IDs (e.g. O1) with archived stdout, in search order.",
    )
    query: str = Field(
        min_length=1, max_length=256, description="Literal text, up to 256 UTF-8 bytes."
    )
    cursor: str | None = Field(
        default=None,
        max_length=80,
        description="Use next_cursor with the same ordered observations and query.",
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
    """Read archived stdout. Pass only observation (e.g. {"observation":"O1"}) for unseen
    then folded text. Use one range for a specific excerpt. Follow continuation for
    partial windows. ALREADY_VISIBLE adds no text. Cite via record_evidence using global lines."""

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
    lines: tuple[Line, Line] | None = Field(
        default=None, description="One-based inclusive [start, end]. Omit when using byte_range."
    )
    byte_range: tuple[Offset, Offset] | None = Field(
        default=None, description=f"Exact half-open [start, end), at most {MAX_WINDOW_BYTES} bytes."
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
                    "or omit byte_range to retrieve unseen text first.",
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
        """Anchor the first requested line and leave any remaining lines for continuation."""
        if self.lines is None:
            raise ValueError("line selector required")
        first, last = self.lines
        return {"line": first, "before": 0, "after": min(last - first, 100)}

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
    the whole batch. Cite returned Evidence IDs only after delivery.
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
    Index entries alone do not grant citation. HISTORICAL_ONLY cannot be cited as current."""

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
    if bounds is None and proposal.lines is None:
        # Only confirmed intervals of this actor, stream and digest advance the read.
        gaps = range_gaps(
            (0, ref.captured_bytes),
            delivered_archive_ranges(tx, case_id, actor, observation_id, stream, ref.digest),
        )
        if not gaps:
            # Past delivery advances continuation but cannot prove current visibility.
            gaps = range_gaps(
                (0, ref.captured_bytes),
                delivered_archive_ranges(tx, case_id, actor, observation_id, stream, ref.digest,
                                         visible_only=True),
            )
        if not gaps:
            charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

            async def no_unseen_text():
                return None

            def already_delivered(fresh, value, error):
                return {
                    "status": "ALL_OBSERVATION_TEXT_DELIVERED",
                    "observation_id": observation_id,
                    "guidance": "Use existing material or specify the lines or byte_range to restore.",
                }

            return no_unseen_text, already_delivered
        start, end = gaps[0]
        bounds = start, min(end, start + MAX_WINDOW_BYTES)
    if bounds is None:  # line selector, resolved by the archive reader
        bounds = (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
    if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > MAX_WINDOW_BYTES:

        def invalid_range(fresh, value, error):
            past_end = bounds[0] >= ref.captured_bytes
            return {
                "status": "ARCHIVE_RANGE_INVALID",
                "max_window_bytes": MAX_WINDOW_BYTES,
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
                            f"at most {MAX_WINDOW_BYTES} bytes. "
                            "Omit byte_range to retrieve unseen text first."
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

    def visible_feedback(current_tx, result):
        pin = result.get("material_ref")
        if pin and (raw_span_visible(current_tx, case_id, actor, pin) or not range_gaps(
            (result["start_byte"], result["end_byte"]),
            delivered_archive_ranges(current_tx, case_id, actor, observation_id, stream,
                                     ref.digest, visible_only=True),
        )):
            return {
                "status": "ALREADY_VISIBLE",
                "message": "This range is already visible in the current context.",
                "material_ref": pin,
                "observation_id": observation_id,
                "stream": stream,
                "start_byte": result["start_byte"],
                "end_byte": result["end_byte"],
                "captured_bytes": ref.captured_bytes,
                "next_byte": result["end_byte"]
                if result["end_byte"] < ref.captured_bytes
                else None,
                **{
                    key: result[key]
                    for key in (
                        "byte_range",
                        "requested_lines",
                        "lines_read",
                        "window_truncated",
                        "continuation",
                    )
                    if key in result
                },
                "guidance": "Use the existing material. This read produced no new text.",
            }
        return None

    hit = cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp)
    if hit is not None:
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

        async def reuse(result=hit):
            return result

        def commit_reuse(fresh, value, error):
            if error:
                return {"status": error}
            if not current(fresh):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            projected = public_window(value, proposal, ref)
            return visible_feedback(fresh, projected) or {**projected, "reused": True}

        return reuse, commit_reuse
    lease = f"archive:{actor}:{uuid4().hex}"

    upper = (0, ref.captured_bytes) if proposal.lines is not None else bounds
    quotas = {
        BudgetResource.EVIDENCE_ACCESS: 1,
        BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
    }
    if required := min(MAX_WINDOW_BYTES, new_bytes(tx, case_id, actor, observation_id, ref, upper)):
        quotas[BudgetResource.MODEL_RAW_BYTES] = required
    reserve_tool(tx, case_id, quotas, lease)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    async def run():
        try:
            value = read_raw_output(case, observation_id, stream, account=account, **selectors)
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
        projected = public_window(feedback, proposal, ref)
        return visible_feedback(fresh, projected) or projected

    return run, commit


def search_feedback(page, stamp, oid, ref, start, needle, next_cursor):
    return {
        "status": "OK",
        "observation_id": oid,
        "stream": "stdout",
        "blob_digest": ref.digest,
        "archive_revision": stamp,
        "matching": "literal",
        "scanned_range": [start, page.scanned_until],
        "truncated": ref.truncated,
        "next_cursor": next_cursor,
        "match_locations": [
            {
                "match_range": [match, match + len(needle)],
                "restore": {"observation_id": oid, "line": line, "before": 1, "after": 1},
            }
            for (match, _), line in zip(page.windows, page.match_lines, strict=True)
        ],
        "meaning": (
            "Literal locations in the verified capture only, not a citation or absence."
            + (" Capture truncated." if ref.truncated else "")
            + (" Search incomplete. Pass next_cursor as cursor with the same inputs."
               if next_cursor else "")
        ),
    }


def prepare_archive_search(tx, case_id, actor, proposal: SearchObservations, *, store, allow_text, epochs):
    if store is None or not allow_text:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
    return prepare_search(tx, case_id, actor, proposal, store=store, epochs=epochs,
                          feedback=search_feedback)


PERMISSION_GUIDANCE = {
    "ARCHIVE_CURSOR_INVALID": "Restart the search or use the cursor returned for the same query.",
    "ARCHIVE_SOURCE_STALE": "Obtain current authorized evidence before restoring this text.",
    "ARCHIVE_SOURCE_UNAVAILABLE": "Use another authorized observation or obtain current evidence.",
    "ARCHIVE_TEXT_DISABLED": "Raw archive text is unavailable; use authorized structured evidence.",
    "EVIDENCE_VERSION_MISMATCH": "Use a current authorized observation.",
    "EVIDENCE_UNAVAILABLE": "Use a current evidence reference available to you.",
}
