"""Observation tools over authorized, immutable captures."""

from typing import Annotated
from uuid import uuid4

from pydantic import Field, StringConstraints, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import capture_for, line_bounds, window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.pool import register_span
from anthill.evidence.windows import metered_ranges, new_bytes
from anthill.host.budget import BudgetResource, charge, reserve_tool, settle_tool
from anthill.host.policy import authorize_observation, authorized_stdout
from anthill.tools import FeedbackError, ToolContext, ToolFeedback, ToolInput

ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]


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
        source = tx.observation(case_id, span.observation_id)
        if source is None or not authorized_stdout(tx.get(case_id), source):
            continue
        matches.append({
            "ref": span.span_id, "observation_id": span.observation_id,
            "device": source.device, "command": source.command,
            "stream": span.stream, "line_range": [span.start_line, span.end_line],
        })
    return {"matches": matches, "next_after": None}


class InspectEvidenceAction(StrictModel):
    """Restore original text for an authorized Evidence ID even if already referenceable.
    Evidence IDs can be shared without reading their text. Inspection delivers only
    the selected excerpt; access to the source observation does not itself establish
    delivery or citation eligibility. An observation describes its collection time
    and does not by itself establish the current state."""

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
            material, allow_text):
    """Select or restore exact bytes. Only subsequent wire confirmation grants citation."""
    creating = isinstance(args, RecordEvidence)
    span = None if creating else tx.span(case_id, args.ref)
    if not allow_text or (not creating and (not span or span.span_id != args.ref)):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    oid = args.observation_id if creating else span.observation_id
    source = tx.observation(case_id, oid)
    if not authorized_stdout(tx.get(case_id), source) or source.observation_id != oid:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")

    raw = next(r for r in source.outputs if r.stream == "stdout")
    if span and capture_for(source, span) != raw:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    if creating and not args.line_ranges:
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {"status": "UNCHANGED", "observation_id": oid, "evidence_refs": []}
    reserve_tool(tx, case_id, {
        BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes,
    }, uuid4().hex, settle=True)
    scanned = 0

    def account(count):
        nonlocal scanned
        scanned += count
        if scanned > raw.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")

    data = tx.raw_outputs(case_id).read_capture(raw.digest, raw.captured_bytes, account=account)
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
        pins = [register_span(tx, case_id, oid, raw, start, data[start:end], capture=data).span_id
                for start, end in bounds]
        receipt = {"status": "RECORDED", "observation_id": oid, "evidence_refs": pins,
                   "_recorded_ranges": [list(bounds) for bounds in bounds],
                   "_archive_digest": raw.digest}
        if tx.changes == before:
            receipt.update(status="UNCHANGED", message="These spans already exist. No new evidence was created.")
        return receipt

    start, end = line_bounds(raw, data, span.start_line, span.end_line)
    try:
        text = data[start:end].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from exc
    result = {
        "evidence_id": span.span_id, "observation_id": oid, "device": source.device,
        "command": source.command, "stream": span.stream, "byte_range": [start, end],
        "lines_read": [span.start_line, span.end_line],
        "truncated": raw.truncated, "capture_complete": raw.capture_complete,
        "collected_at": source.collected_at.isoformat(),
        "origin": source.origin.value,
        "text": text,
        "material_ref": span.span_id,
        "start_byte": start, "end_byte": end,
        "_archive_digest": raw.digest,
    }
    if material(tx, case_id, span.span_id) != span.span_id:
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    cost = new_bytes(tx, case_id, actor, oid, raw, (start, end))
    if cost:
        reserve_tool(tx, case_id, {BudgetResource.MODEL_RAW_BYTES: cost}, uuid4().hex, settle=True)
    return {**result, "status": "OBSERVED", "current_citation": False,
            "message": "Historical observation at collected_at; its current configuration or state is not established."}


class ReadObservationInput(ToolInput):
    """Read one or more inclusive line ranges from an archived observation."""

    observation_id: ObservationId
    line_range: tuple[Line, Line] | list[tuple[Line, Line]] = Field(min_length=1)

    @field_validator("line_range")
    @classmethod
    def ordered_ranges(cls, value):
        ranges = [value] if isinstance(value, tuple) else value
        if any(first > last for first, last in ranges):
            raise ValueError("Each inclusive line range must have start <= end.")
        return value


class ObservationSegment(StrictModel):
    line_range: tuple[int, int]
    text: str


class ReadObservationFeedback(ToolFeedback):
    observation_id: str | None = None
    command_status: str | None = None
    collected_at: str | None = None
    total_lines: int | None = None
    segments: list[ObservationSegment] | None = None
    line_ranges: list[tuple[int, int]] | None = None
    truncated: bool | None = None
    note: str | None = None


class ReadObservationTool:
    """Agent-facing tool; the Host supplies its authorized observation capability."""

    name = "read_observation"
    description = "Read one or more 1-based inclusive line ranges of an authorized observation."
    input_model = ReadObservationInput
    resident_fields = ("segments",)
    foldable = True

    def execute(self, arguments: dict, context: ToolContext):
        try:
            request = self.input_model.model_validate(arguments)
        except ValidationError as exc:
            return ReadObservationFeedback(status="FAILED", errors=[
                FeedbackError(path=".".join(str(part) for part in issue["loc"]) or "line_range",
                              message=issue["msg"])
                for issue in exc.errors(include_url=False)
            ])
        capability = getattr(context, "observation", None)
        if capability is None:
            return ReadObservationFeedback(status="FAILED", errors=[FeedbackError(
                path="observation_id", message="Observation access is unavailable.",
            )])
        return capability.read(request)


class ObservationReadCapability:
    """Case-bound reader. visible must confirm all ranges in the next model input."""

    def __init__(self, tx, case_id, actor, *, store, allow_text, visible=None):
        self.tx, self.case_id, self.actor = tx, case_id, actor
        self.store, self.allow_text, self.visible = store, allow_text, visible

    def read(self, request: ReadObservationInput):
        tx, case_id, actor = self.tx, self.case_id, self.actor
        oid = request.observation_id
        case = tx.get(case_id)
        row = tx.observation(case_id, oid)
        if (not self.allow_text or self.store is None or row is None
                or row.case_id != case_id or row.observation_id != oid
                or not authorize_observation(case.task, row)):
            return ReadObservationFeedback(status="FAILED", errors=[FeedbackError(
                path="observation_id", message="Use a currently authorized available observation.",
            )])
        raw = next((item for item in row.outputs if item.stream == "stdout"), None)
        if raw is None:
            return ReadObservationFeedback(status="FAILED", errors=[FeedbackError(
                path="observation_id", message="This observation has no available stdout capture.",
            )])
        requested = ([request.line_range] if isinstance(request.line_range, tuple)
                     else request.line_range)
        clipped = [(first, min(last, raw.total_lines)) for first, last in requested
                   if first <= raw.total_lines]
        merged = []
        for first, last in sorted(clipped):
            if merged and first <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
            else:
                merged.append((first, last))
        notes = []
        if any(last > raw.total_lines for _, last in requested):
            notes.append(f"Capture has {raw.total_lines} lines; out-of-range lines were omitted.")
        if len(merged) < len(clipped):
            notes.append("Overlapping or duplicate ranges were merged.")
        truncated = raw.truncated or raw.capture_complete is False
        if truncated:
            notes.append("Capture was truncated; uncaptured content cannot establish absence.")
        if not row.status == "SUCCEEDED":
            notes.append("The source command did not succeed; do not infer absence from its output.")
        archive = self.store.raw_outputs(case_id)
        stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
        bounds = [archive.line_range(raw.digest, raw.captured_bytes, first, last,
                                    index_digest=raw.index_digest, total_lines=raw.total_lines)
                  for first, last in merged]
        if (merged and self.visible and self.visible.covers(oid, raw, bounds, stamp)
                and archive.archive_stamp(raw.digest, raw.captured_bytes) == stamp):
            return (ReadObservationFeedback(status="UNCHANGED", observation_id=oid,
                line_ranges=merged, message="These lines remain fully visible; no new content was read."),
                {"reuse_ranges": [{"observation_id": oid, "_archive_digest": raw.digest,
                                   "stream": "stdout", "start_byte": start, "end_byte": end}
                                  for start, end in bounds]})
        base = dict(observation_id=oid, command_status=row.status.value,
                    collected_at=row.collected_at.isoformat(), total_lines=raw.total_lines,
                    truncated=truncated, note=" ".join(notes) or None)
        if not merged:
            return ReadObservationFeedback(status="SUCCEEDED", segments=[], **base)
        prior = metered_ranges(tx, case_id, actor, oid, raw)
        for _, event in tx.actor_events(case_id, actor, kinds=("action",)):
            facts = event.get("runtime_facts") or {}
            if (event.get("outcome") == "EXECUTED" and event.get("name") == "read_observation"
                    and facts.get("observation_id") == oid
                    and facts.get("stream") == "stdout"
                    and facts.get("_archive_digest") == raw.digest):
                prior.extend((segment["start_byte"], segment["end_byte"], "")
                             for segment in facts.get("segments", ()))
        cost = sum(b - a for start, end in bounds for a, b in range_gaps((start, end), prior))
        lease = f"observation:{actor}:{uuid4().hex}"
        quotas = {BudgetResource.EVIDENCE_ACCESS: 1,
                  BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
        if cost:
            quotas[BudgetResource.MODEL_RAW_BYTES] = cost
        reserve_tool(tx, case_id, quotas, lease)
        scanned = 0
        def account(count):
            nonlocal scanned
            scanned += count
        delivered = 0
        try:
            data = archive.read_capture(raw.digest, raw.captured_bytes, account=account)
            if (archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp
                    or tx.observation(case_id, oid) != row or tx.get(case_id).task != case.task):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            segments = [ObservationSegment(line_range=lines, text=data[start:end].decode("utf-8"))
                        for lines, (start, end) in zip(merged, bounds)]
            delivered = cost
            facts = {"observation_id": oid, "stream": "stdout", "_archive_digest": raw.digest,
                     "_archive_stamp": list(stamp), "segments": [
                         {"line_range": list(lines), "start_byte": start, "end_byte": end,
                          "material_ref": window_ref(oid, start, end)}
                         for lines, (start, end) in zip(merged, bounds)]}
            return ReadObservationFeedback(status="SUCCEEDED", segments=segments, **base), facts
        finally:
            settle_tool(tx, case_id, lease, {
                BudgetResource.EVIDENCE_ACCESS: int(scanned > 0),
                BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                **({BudgetResource.MODEL_RAW_BYTES: delivered} if delivered else {}),
            })


PERMISSION_GUIDANCE = {
    "ARCHIVE_SOURCE_STALE": "The archived source changed or is unavailable; retry the read.",
    "ARCHIVE_SOURCE_UNAVAILABLE": "Use another authorized observation or obtain current evidence.",
    "ARCHIVE_TEXT_DISABLED": "Raw archive text is unavailable; use authorized structured evidence.",
    "EVIDENCE_UNAVAILABLE": "Use a current evidence reference available to you.",
}
