"""Observation and Evidence tools over authorized, immutable captures."""

from hashlib import sha256
from typing import Annotated
from uuid import uuid4

from pydantic import Field, StrictInt, StringConstraints, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import capture_for, window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OutputStream
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import RawOutputError
from anthill.evidence.sources import (
    authorized_source,
    evidence_coordinates,
    evidence_metadata,
    evidence_source,
)
from anthill.evidence.windows import metered_ranges, new_bytes
from anthill.host.budget import BudgetResource, charge, reserve_tool, settle_tool
from anthill.host.policy import authorize_observation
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


class RecordEvidence(ToolInput):
    """Register original lines from one authorized observation as shared Evidence.
    Select the fewest lines that show the observed facts and their context, not a
    diagnosis. Use separate ranges for disjoint excerpts. Any invalid range rejects
    the whole batch. An empty selection does not establish absence.

    Each distinct range returns an Evidence ID (e.g. E1), reusing an existing ID
    for the same excerpt. You can share IDs without reading the text. Registration
    returns no text; use read_evidence if you have not read the full excerpt before citing it.

    Single excerpt: {"observation_id":"O7","line_ranges":[[10,20]]}
    Disjoint excerpts: {"observation_id":"O7","stream":"stdout","line_ranges":[[10,20],[35,40]]}
    """

    observation_id: ObservationId = Field(
        description="ID of the authorized observation containing the original lines, e.g. O7.",
    )
    stream: OutputStream = Field(
        default="stdout", description="Output stream to select lines from. Omit for stdout; use stderr for error output.",
    )
    line_ranges: list[tuple[StrictInt, StrictInt]] = Field(
        description=(
            "List of inclusive [first, last] pairs using line numbers in the full selected stream. "
            "Each pair must satisfy 1 <= first <= last <= total lines. Use [[10,10]] for line 10 "
            "or [] to record nothing."
        )
    )


class SearchEvidence(ToolInput):
    """Find shared Evidence IDs and metadata in this case, not full observation output.
    All supplied filters must match. Omit filters to browse registered excerpts.
    Use read_evidence for the original text. No matches do not prove absence.

    Each page contains up to 12 matches. If next_after is present and non-null,
    copy it into after with the same filters; otherwise stop.

    First page: {"purpose":"Check whether R1 reported a down interface.","device":"R1","query":"DOWN"}
    Next page if next_after is E18: {"purpose":"Check whether R1 reported a down interface.","device":"R1","query":"DOWN","after":"E18"}
    """

    purpose: ProposalText = Field(
        max_length=1600, description="Diagnostic question and why it matters. This is not a search filter.",
    )
    observation_id: ObservationId | None = Field(None, description="Exact source observation ID, e.g. O7.")
    query: ProposalText | None = Field(
        None, max_length=256,
        description="Case-sensitive literal substring within one registered excerpt, not a regex. Omit to skip text matching.",
    )
    device: str | None = Field(None, description="Exact device name.")
    command: str | None = Field(None, description="Exact source command.")
    after: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")] | None = Field(
        None, description="Copy next_after (e.g. E18) from the previous page. Omit on the first page or when filters change."
    )


class ReadEvidence(ToolInput):
    evidence_id: Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]*$")]


class RecordError(FeedbackError):
    line_count: int | None = None


class RecordFeedback(ToolFeedback):
    errors: list[RecordError] | None = None
    evidence_refs: list[dict] | None = None


class ReadFeedback(ToolFeedback):
    evidence_id: str
    observation_id: str
    device: str
    command: str
    stream: OutputStream
    line_range: tuple[int, int]
    text: str | None = None


class SearchFeedback(ToolFeedback):
    matches: list[dict]
    next_after: str | None = None


def _execute(model, arguments, operation):
    try:
        request = model.model_validate(arguments)
    except ValidationError as error:
        errors = []
        for issue in error.errors(include_url=False):
            path = "".join(f"[{part}]" if isinstance(part, int) else str(part)
                           for part in issue["loc"])
            errors.append(FeedbackError(path=path, message=issue["msg"]))
        return ToolFeedback(status="FAILED", errors=errors)
    try:
        return operation(request)
    except (RawOutputError, UnicodeDecodeError):
        return ToolFeedback(status="FAILED", message="归档原文不可用，请换用其他授权观测。")


class RecordEvidenceTool:
    name = "record_evidence"
    description = RecordEvidence.__doc__
    input_model = RecordEvidence
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context: ToolContext):
        return _execute(self.input_model, arguments, context.evidence.record)


class WorkspaceEvidence(RecordEvidence):
    observation_id: ObservationId | None = None
    path: str | None = None
    snapshot_id: str | None = None
    purpose: str | None = None


class WorkspaceEvidenceTool(RecordEvidenceTool):
    input_model = WorkspaceEvidence
    description = """Register original workspace lines as shared Evidence using path and line_ranges.
    Use DEVICE/FILE.txt relative to /workspace/observations, without ./ (stdout only).
    Use original 1-based inclusive line numbers, e.g. from grep -n or cat -n.
    Do not cite transformed output or private files. No prior read_cli or observation ID
    is needed for files already available. For changing captures, also supply snapshot_id
    from the Bash result you inspected. Re-read after a snapshot conflict.

    Single excerpt: {"path":"DEVICE/display_lldp_neighbor_brief.txt","line_ranges":[[3,4]]}
    Disjoint excerpts: {"path":"DEVICE/display_current-configuration.txt","line_ranges":[[10,20],[35,40]]}

    Alternatively use observation_id instead of path, without snapshot_id, for an existing
    observation (e.g. from read_cli). Supply exactly one source. Select the fewest lines
    showing the facts and context. Any invalid range rejects the batch. An empty selection
    does not establish absence. Each distinct excerpt returns a reusable Evidence ID,
    not text. Use read_evidence before citing an excerpt you have not fully read.
    """

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, arguments, context):
        access = context.evidence

        def record(request):
            if (request.path is None) == (request.observation_id is None):
                return ToolFeedback(status="FAILED", message="Supply exactly one of path or observation_id.")
            if request.path is not None:
                if not access.enabled or request.stream != "stdout":
                    return ToolFeedback(status="FAILED", message="Workspace paths require authorized stdout.")
                try:
                    oid = self.workspace.resolve(access.tx, request.path, request.snapshot_id, request.line_ranges)
                except (OSError, UnicodeError):
                    return ToolFeedback(status="FAILED", message="Original capture unavailable.")
                except ValueError as exc:
                    return ToolFeedback(status="FAILED", message=str(exc))
                if not request.line_ranges:
                    return RecordFeedback(status="UNCHANGED", evidence_refs=[], message="No lines selected.")
                request = request.model_copy(update={"observation_id": oid})
            elif request.snapshot_id is not None:
                return ToolFeedback(status="FAILED", message="Use snapshot_id only with path.")
            return access.record(request)

        return _execute(self.input_model, arguments, record)


class ReadEvidenceTool:
    name = "read_evidence"
    description = "Read the exact original lines of an authorized Evidence ID into working context."
    input_model = ReadEvidence
    foldable = True
    resident_fields = ("text",)

    def execute(self, arguments, context: ToolContext):
        return _execute(self.input_model, arguments, context.evidence.read)


class SearchEvidenceTool:
    name = "search_evidence"
    description = SearchEvidence.__doc__
    input_model = SearchEvidence
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context: ToolContext):
        return _execute(self.input_model, arguments, context.evidence.search)


class EvidenceAccess:
    """Case-bound operations. Only a confirmed model input establishes delivery."""

    def __init__(self, tx, case_id, actor, *, visible, enabled):
        self.tx, self.case_id, self.actor = tx, case_id, actor
        self.visible, self.enabled = visible, enabled

    def record(self, request):
        tx, case_id = self.tx, self.case_id
        oid, stream = request.observation_id, request.stream
        row = tx.observation(case_id, oid)
        if (not self.enabled or not authorized_source(tx.get(case_id), row, stream)
                or row.observation_id != oid):
            return ToolFeedback(status="FAILED", message="请使用当前有权读取的观测和输出流。")
        raw = next(r for r in row.outputs if r.stream == stream)
        errors = []
        for i, (first, last) in enumerate(request.line_ranges):
            if not 1 <= first <= last <= raw.total_lines:
                message = ("起始行不能大于结束行。" if first > last else
                           f"{oid} 共 {raw.total_lines} 行，请在范围内选择从 1 开始的行号。")
                errors.append(RecordError(path=f"line_ranges[{i}]", line_count=raw.total_lines,
                                          message=f"[{first}, {last}] {message}"))
        if errors:
            return RecordFeedback(status="FAILED", errors=errors)
        if not request.line_ranges:
            return RecordFeedback(status="UNCHANGED", evidence_refs=[], message="未选择任何行。")
        archive = tx.raw_outputs(case_id)
        bounds = {
            lines: archive.line_range(raw.digest, raw.captured_bytes, *lines,
                                      index_digest=raw.index_digest, total_lines=raw.total_lines)
            for lines in dict.fromkeys(request.line_ranges)
        }
        prior = metered_ranges(tx, case_id, self.actor, oid, raw)
        cost, created, refs = 0, [], []
        for (first, last), (start, end) in bounds.items():
            span, new = register_span(tx, case_id, oid, stream, first, last)
            locator = evidence_metadata(row, span)
            refs.append({"line_range": locator["line_range"], "ref": span.span_id})
            if new:
                created.append(span.span_id)
                cost += sum(b - a for a, b in range_gaps((start, end), prior))
                prior.append((start, end, ""))
        # Dispatch rolls back the complete writer savepoint on a failed reservation.
        quotas = {BudgetResource.EVIDENCE_ACCESS: 1}
        if cost:
            quotas[BudgetResource.MODEL_RAW_BYTES] = cost
        reserve_tool(tx, case_id, quotas, uuid4().hex, settle=True)
        reused = [item["ref"] for item in refs if item["ref"] not in created]
        note = f"已登记 {', '.join(reused)}，可复用 ID。引用前须完整阅读相应原文。" if reused else None
        return RecordFeedback(status="RECORDED" if created else "UNCHANGED",
                              evidence_refs=refs, message=note), {
            "created_refs": created,
        }

    def read(self, request):
        tx, case_id, actor = self.tx, self.case_id, self.actor
        pin = request.evidence_id
        try:
            if not self.enabled:
                raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
            row, span, raw, start, end = evidence_coordinates(tx, case_id, pin)
        except ContractViolation:
            return ToolFeedback(status="FAILED", message="请用 search_evidence 选择可用的证据 ID。")
        locator = evidence_metadata(row, span)
        oid = span.observation_id
        archive = tx.raw_outputs(case_id)
        stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
        facts = {"observation_id": oid, "stream": span.stream, "_archive_digest": raw.digest,
                 "start_byte": start, "end_byte": end}
        cost = new_bytes(tx, case_id, actor, oid, raw, (start, end))
        quotas = {BudgetResource.EVIDENCE_ACCESS: 1,
                  BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
        if cost:
            quotas[BudgetResource.MODEL_RAW_BYTES] = cost
        lease = uuid4().hex
        reserve_tool(tx, case_id, quotas, lease)
        actual = {BudgetResource.EVIDENCE_ACCESS: 1}

        def account(count):
            actual[BudgetResource.ARCHIVE_SCAN_BYTES] = count

        try:
            data = archive.read_capture(raw.digest, raw.captured_bytes, account=account)
            if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
                raise RawOutputError("ARCHIVE_SOURCE_CHANGED")
            text = data[start:end].decode()
            if cost:
                actual[BudgetResource.MODEL_RAW_BYTES] = cost
        finally:
            settle_tool(tx, case_id, lease, actual)
        return ReadFeedback(status="SUCCEEDED", **locator, text=text), {
            **facts, "_archive_stamp": list(stamp),
            "material_ref": window_ref(oid, start, end, span.stream),
        }

    def search(self, request):
        tx, case_id = self.tx, self.case_id
        if not self.enabled:
            return ToolFeedback(status="FAILED", message="当前无法访问原文。")
        case = tx.get(case_id)
        archive = tx.raw_outputs(case_id)
        candidates = []
        identity = sha256(case.task.model_dump_json().encode())
        identity.update(request.model_dump_json(exclude={"purpose"}).encode())
        spans = tx.spans(case_id, limit=-1, device=request.device, command=request.command)
        for span in reversed(spans):
            if request.after and int(span.span_id[1:]) <= int(request.after[1:]):
                continue
            if request.observation_id and request.observation_id != span.observation_id:
                continue
            try:
                row, span = evidence_source(tx, case_id, span.span_id)
            except ContractViolation:
                continue
            raw = capture_for(row, span)
            stamp = bounds = None
            if request.query:
                bounds = archive.line_range(
                    raw.digest, raw.captured_bytes, span.start_line, span.end_line,
                    index_digest=raw.index_digest, total_lines=raw.total_lines,
                )
                stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
            locator = evidence_metadata(row, span)
            identity.update(repr((locator, raw.digest, stamp)).encode())
            candidates.append((locator, raw, stamp, bounds))
        key = identity.hexdigest()
        if previous := self.visible.evidence_search(key):
            return SearchFeedback(**{**previous, "status": "UNCHANGED"}), {"search_key": key}
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        matches, captures = [], {}
        for locator, raw, stamp, bounds in candidates:
            if request.query:
                start, end = bounds
                if raw.digest not in captures:
                    cost = {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
                    reserve_tool(tx, case_id, cost, uuid4().hex, settle=True)
                    captures[raw.digest] = archive.read_capture(
                        raw.digest, raw.captured_bytes, account=lambda _: None)
                if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                if request.query.encode() not in captures[raw.digest][start:end]:
                    continue
            matches.append(locator)
            if len(matches) > 12:
                break
        after = matches[11]["evidence_id"] if len(matches) > 12 else None
        return SearchFeedback(status="SUCCEEDED", matches=matches[:12], next_after=after), {
            "search_key": key,
        }


class ReadObservationInput(ToolInput):
    """Read one or more inclusive line ranges from an archived observation."""

    observation_id: ObservationId = Field(description="ID of the authorized observation to read (e.g. O1).")
    line_range: tuple[Line, Line] | list[tuple[Line, Line]] = Field(
        min_length=1,
        description="One [start, end] pair or a non-empty list of pairs. Lines start at 1; both endpoints are included and start must not exceed end.",
        json_schema_extra=lambda schema: schema.update(
            type="array", oneOf=schema.pop("anyOf"), minItems=schema.pop("minLength"),
        ),
    )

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
    device: str | None = None
    command: str | None = None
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
    description = (
        "Return captured text in segments, including on rereads. Line numbers start at 1 and include both endpoints. "
        "Use the read parameters from search_observations or specify ranges directly.\n"
        'Single range:\n{"observation_id":"O1","line_range":[10,20]}\n'
        'Multiple ranges:\n{"observation_id":"O1","line_range":[[10,20],[35,40]]}'
    )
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
    """Read the requested lines even when they were delivered on a previous turn."""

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
        base = dict(observation_id=oid, device=row.device, command=row.command,
                    command_status=row.status.value,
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
