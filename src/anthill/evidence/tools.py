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
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.search import prepare_search
from anthill.evidence.sources import delivered_archive_ranges
from anthill.evidence.windows import cached_window, new_bytes, public_window, retain_window
from anthill.host.budget import BudgetResource, charge, reserve_tool, settle_tool
from anthill.host.history import delivery_receipt, raw_span_visible
from anthill.host.policy import authorized_stdout

ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]
Offset = Annotated[int, Field(strict=True, ge=0)]


class SearchObservations(StrictModel):
    """Locate literal text in archived stdout. Each page covers at most one observation. Follow
    next_cursor for more. Empty matches apply only to this page. Use read_observation
    for citations."""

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
    """Read archived stdout by observation. Omit ranges for unseen text, then folded text. Follow
    continuation for truncated text. ALREADY_VISIBLE returns no new text. Reuse the delivered material_ref or specify a range to restore it."""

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


class InspectEvidenceAction(StrictModel):
    """Look up a delivered E reference. Returns its exact observation range. For a historical
    version, restores the original text for audit only. Never grants current citation rights."""

    ref: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")] = Field(
        description="An evidence ID previously delivered to you (e.g. E1). Use read_observation for O IDs.",
    )


def inspect(tx, case_id, actor, args: InspectEvidenceAction, *, material, allow_text):
    """Restore only the actor's own previously confirmed range under current read rights."""
    span = tx.span(case_id, args.ref)
    if not allow_text or not span or not delivery_receipt(tx, case_id, actor, args.ref):
        raise PermissionDenied("EVIDENCE_NOT_DELIVERED")
    source = tx.observation(case_id, span.observation_id)
    if not authorized_stdout(tx.get(case_id), source):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    raw = capture_for(source, span)
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    result = {
        "evidence_id": args.ref,
        "observation_id": span.observation_id,
        "stream": span.stream,
        "byte_range": [span.start_byte, span.end_byte],
    }
    if material(tx, case_id, args.ref):
        return {
            **result,
            "status": "CURRENT",
            "read": {
                "observation": span.observation_id,
                "byte_range": result["byte_range"],
            },
        }
    if source.matches_epochs(current_epochs(tx, case_id)) and observation_fresh(
        source, datetime.now(UTC)
    ):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    # Previously read bytes have no new model-raw charge. Archive verification is metered.
    revision, budget = tx.budget(case_id)
    key = f"historical:{uuid4().hex}"
    cost = {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
    budget.reserve(key, cost)
    data = (
        tx.raw_outputs(case_id)
        .read_range(
            raw.digest,
            raw.captured_bytes,
            span.start_byte,
            span.end_byte,
            account=lambda _: None,
        )
        .data
    )
    verify_slice(source, raw, span, data)
    budget.commit(key, cost)
    tx.replace_budget(case_id, budget, expected_revision=revision)
    return {
        **result,
        "status": "HISTORICAL_ONLY",
        "text": data.decode(),
        "collected_at": source.collected_at.isoformat(),
        "current_citation": False,
    }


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
            return {
                "status": "ARCHIVE_RANGE_INVALID",
                "max_window_bytes": MAX_WINDOW_BYTES,
                "captured_bytes": ref.captured_bytes,
                "errors": [
                    {
                        "field": "byte_range",
                        "code": "ARCHIVE_RANGE_INVALID",
                        "guidance": "Use a half-open range within the capture and window limit.",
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
        if pin and raw_span_visible(current_tx, case_id, actor, pin):
            return {
                "status": "ALREADY_VISIBLE",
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
        value = read_raw_output(case, observation_id, stream, account=account, **selectors)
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
    "EVIDENCE_NOT_DELIVERED": (
        "The evidence text has not been delivered to you. Use read_observation with the "
        "read arguments in feedback if available, or select an authorized observation."
    ),
    "EVIDENCE_UNAVAILABLE": "Use a current evidence reference available to you.",
}
