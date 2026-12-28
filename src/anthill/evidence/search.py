"""Bind search locator pages to authorized captures and the original actor."""

from hashlib import sha256
from json import dumps
from typing import Annotated
from uuid import uuid4

import re2
from pydantic import Field, StringConstraints, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import ProposalText
from anthill.tools import FeedbackError, ToolContext, ToolFeedback, ToolInput
from anthill.host.exceptions import BudgetExceeded

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError
from anthill.evidence.windows import metered_ranges
from anthill.host.budget import BudgetResource, reserve_tool, settle_tool
from anthill.host.policy import authorized_stdout

SEARCH_PAGE_SIZE = 10


ObservationId = Annotated[str, StringConstraints(pattern=r"^O[1-9][0-9]*$")]


class SearchObservationsInput(ToolInput):
    observation_ids: tuple[ObservationId, ...] = Field(
        min_length=1, max_length=4, description="Supply 1–4 distinct authorized observation IDs (e.g. O1), in search order.",
    )
    query: str = Field(
        min_length=1, max_length=256, description="Text to find, or an RE2 pattern if regex is true. Limit: 256 UTF-8 bytes.",
    )
    purpose: ProposalText = Field(max_length=1600, description="What diagnostic question should these matches help answer?")
    regex: bool = Field(default=False, strict=True, description="Set true for RE2 syntax. Default: literal substring search.")
    ignore_case: bool = Field(default=False, strict=True, description="Set true to ignore case. Default: case-sensitive.")
    page: int = Field(
        default=1, ge=1, strict=True,
        description=f"Start at page 1. Up to {SEARCH_PAGE_SIZE} matching lines per page across all observations. "
                    "For more, keep the search unchanged and set page to next_page. Stop when next_page is null.",
    )

    @field_validator("observation_ids")
    @classmethod
    def distinct(cls, value):
        if len(set(value)) != len(value):
            raise PydanticCustomError("duplicate_observations", "Use distinct observation IDs.")
        return value

    @field_validator("query")
    @classmethod
    def query_bytes(cls, value):
        if len(value.encode("utf-8")) > 256:
            raise PydanticCustomError("query_too_long", "Use at most 256 UTF-8 bytes.")
        return value


class SearchFeedbackError(FeedbackError):
    reference: str | None = None


class SearchObservationsFeedback(ToolFeedback):
    errors: list[SearchFeedbackError] | None = None
    matches: list[dict] | None = None
    next_page: int | None = None
    truncated: bool | None = None
    note: str | None = None

    def wire(self):
        result = super().wire()
        if self.matches is not None:
            result["next_page"] = self.next_page
        return result


def search_locator_current(tx, case_id, result):
    """Recheck the authorized captures behind the matching lines."""
    if "observation_id" not in result:
        return result.get("status") == "ARCHIVE_SOURCE_STALE" and set(result) == {"status"}
    if not all(search_locator_current(tx, case_id, item)
               for item in result.get("_other_sources", ())):
        return False
    oid = result["observation_id"]
    row = tx.observation(case_id, oid)
    if not authorized_stdout(tx.get(case_id), row):
        return False
    try:
        ref = next((item for item in row.outputs if item.stream == result["stream"]), None)
        if ref is None or ref.digest != result["blob_digest"]:
            return False
        stamp = tx.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
    except (PermissionDenied, RawOutputError):
        return False
    return sha256(dumps(stamp).encode()).hexdigest() == result["archive_revision"]


def _matching_lines(data, pattern, regex):
    """Yield the first match touching each LF-delimited line, including multiline hits."""
    start = through = 0
    while match := pattern.search(data, start):
        left, right = match.span()
        if right > left and right > through:
            begin = max(through, data.rfind(b"\n", through, left) + 1)
            while begin < right:
                through = data.find(b"\n", begin) + 1 or len(data)
                yield left, right, begin, through
                begin = through
        start = right if regex and right > left else left + 1
        if not regex and b"\n" not in pattern.pattern:
            start = max(start, through)
        if start >= len(data):
            break


class SearchAccess:
    """Invocation-scoped access to the existing policy, archive and budget facilities."""

    def __init__(self, tx, case_id, actor, *, store, allow_text, visible=None):
        self.tx, self.case_id, self.actor = tx, case_id, actor
        self.store, self.allow_text, self.visible = store, allow_text, visible

    def run(self, request):
        tx, case_id, actor = self.tx, self.case_id, self.actor
        if not self.allow_text or self.store is None:
            return _failure(None, "Raw archive text is unavailable; use authorized structured evidence.")
        case = tx.get(case_id)
        captures, issues = [], []
        for index, oid in enumerate(request.observation_ids):
            row = tx.observation(case_id, oid)
            ref = next((r for r in row.outputs if r.stream == "stdout"), None) if row else None
            if (not authorized_stdout(case, row) or ref is None
                    or not 0 < ref.captured_bytes <= MAX_CAPTURE_BYTES):
                issues.append((index, oid))
            else:
                try:
                    self.store.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
                except RawOutputError:
                    issues.append((index, oid))
                else:
                    captures.append((oid, row, ref))
        if issues:
            usable = ", ".join(oid for oid, _, _ in captures)
            guidance = (f"Retry the same query with observations {usable}." if usable else
                        "Select a current authorized observation with usable stdout.")
            return SearchObservationsFeedback(status="FAILED", errors=[
                SearchFeedbackError(path=f"observation_ids[{index}]", reference=oid,
                                    message=f"Source unavailable or outside the current read scope. {guidance}")
                for index, oid in issues
            ])
        options = re2.Options()
        options.literal = not request.regex
        options.case_sensitive = not request.ignore_case
        options.log_errors = False
        try:
            pattern = re2.compile(request.query.encode(), options=options)
        except re2.error:
            return _failure("query", "Use a valid RE2 pattern or set regex=false.")
        sources = [
            {"observation_id": oid, "stream": "stdout", "blob_digest": ref.digest,
             "archive_revision": sha256(dumps(self.store.raw_outputs(case_id).archive_stamp(
                 ref.digest, ref.captured_bytes)).encode()).hexdigest()}
            for oid, _, ref in captures
        ]
        previous = self.visible.search(request, sources) if self.visible else None
        if previous is not None and all(
            sha256(dumps(self.store.raw_outputs(case_id).archive_stamp(
                ref.digest, ref.captured_bytes)).encode()).hexdigest() == source["archive_revision"]
            for (_, _, ref), source in zip(captures, sources, strict=True)
        ):
            feedback, ranges = previous
            return (SearchObservationsFeedback(status="UNCHANGED",
                matches=[{k: v for k, v in hit.items() if k != "text"}
                         for hit in feedback["matches"]],
                next_page=feedback.get("next_page"), truncated=feedback.get("truncated"),
                note=feedback.get("note"), message="This search page remains visible; no new content was read."),
                {"reuse_ranges": ranges, "search_sources": sources})
        lease = f"archive:{actor}:{uuid4().hex}"
        total = sum(ref.captured_bytes for _, _, ref in captures)
        try:
            reserve_tool(tx, case_id, {BudgetResource.EVIDENCE_ACCESS: 1,
                                      BudgetResource.ARCHIVE_SCAN_BYTES: total}, lease)
        except BudgetExceeded:
            return _failure(None, "Search budget is insufficient; reuse existing results instead of repeating the operation.")
        scanned = 0
        def account(count):
            nonlocal scanned
            scanned += count
        archive = self.store.raw_outputs(case_id)
        page_hits, match_count, stamps = [], 0, []
        start = (request.page - 1) * SEARCH_PAGE_SIZE
        try:
            for oid, row, ref in captures:
                _, current = self.store.authorized_raw_ref(case, oid, "stdout")
                if current != ref:
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                stamp = archive.archive_stamp(ref.digest, ref.captured_bytes)
                data = archive.read_capture(ref.digest, ref.captured_bytes, account=account)
                if archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp:
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                stamps.append(stamp)
                cursor, line = 0, 1
                for _, _, begin, end in _matching_lines(data, pattern, request.regex):
                    line += data.count(b"\n", cursor, begin)
                    cursor = begin
                    if start <= match_count < start + SEARCH_PAGE_SIZE:
                        page_hits.append((oid, ref, line, begin, data[begin:end]))
                    match_count += 1
            if tx.get(case_id).task != case.task or any(
                tx.observation(case_id, oid) != row
                or not authorized_stdout(tx.get(case_id), row)
                or archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp
                for (oid, row, ref), stamp in zip(captures, stamps, strict=True)
            ):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        except (ContractViolation, PermissionDenied):
            settle_tool(tx, case_id, lease, {BudgetResource.EVIDENCE_ACCESS: 1,
                                            BudgetResource.ARCHIVE_SCAN_BYTES: scanned})
            return _failure(None, "A source changed or is unavailable; obtain current observations and retry.")
        settle_tool(tx, case_id, lease, {BudgetResource.EVIDENCE_ACCESS: 1,
                                        BudgetResource.ARCHIVE_SCAN_BYTES: scanned})
        page = page_hits
        available = tx.budget(case_id)[1].available(BudgetResource.MODEL_RAW_BYTES)
        prior, windows, matches, cost = {}, [], [], 0
        omitted = False
        for oid, ref, line, begin, data in page:
            match = {"line": line, "read": {"observation_id": oid,
                     "line_range": [[max(1, line - 1), min(ref.total_lines, line + 1)]]}}
            prior.setdefault(oid, metered_ranges(tx, case_id, actor, oid, ref))
            end = begin + len(data)
            required = sum(b - a for a, b in range_gaps((begin, end), prior[oid]))
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                omitted = True
            else:
                if cost + required > available:
                    omitted = True
                else:
                    cost += required
                    prior[oid].append((begin, end, ""))
                    match["text"] = text
                    windows.append({"index": len(matches), "observation_id": oid, "stream": "stdout",
                                    "start_byte": begin, "end_byte": end,
                                    "material_ref": window_ref(oid, begin, end),
                                    "_archive_digest": ref.digest})
            matches.append(match)
        if cost:
            try:
                reserve_tool(tx, case_id, {BudgetResource.MODEL_RAW_BYTES: cost}, uuid4().hex, settle=True)
            except BudgetExceeded:
                return _failure(None, "Raw text budget is insufficient; reuse existing material.")
        truncated = any(ref.truncated or ref.capture_complete is False for _, _, ref in captures)
        notes = []
        if not match_count:
            notes.append("No matching captured text; this does not establish absence of a network event.")
        elif not page:
            notes.append("Page out of range; try page 1.")
        if truncated:
            notes.append("Only captured portions were searched; a source was truncated.")
        if omitted:
            notes.append("Some text was not displayed; use the read parameters to request context.")
        feedback = SearchObservationsFeedback(status="SUCCEEDED", matches=matches,
            next_page=request.page + 1 if start + SEARCH_PAGE_SIZE < match_count else None,
            truncated=truncated, note=" ".join(notes) or None)
        return feedback, {"search_windows": windows, "search_sources": [
            {"observation_id": oid, "stream": "stdout", "blob_digest": ref.digest,
             "archive_revision": sha256(dumps(stamp).encode()).hexdigest()}
            for (oid, _, ref), stamp in zip(captures, stamps, strict=True)]}


def _failure(path, message):
    return SearchObservationsFeedback(status="FAILED", errors=[SearchFeedbackError(path=path, message=message)])


class SearchObservationsTool:
    name = "search_observations"
    description = (
        "Search captured command output (stdout) without rerunning commands. Use actual observation IDs.\n"
        'Literal example:\n{"observation_ids":["O1"],"query":"192.0.2.0/24","purpose":"Find the client route."}\n'
        'Regex example:\n{"observation_ids":["O1","O2"],"query":"down|inactive","regex":true,'
        '"ignore_case":true,"purpose":"Identify inactive interfaces."}\n'
        "Each match gives a line number and may include text. Use its read parameters with read_observation "
        "for context. If truncated is true, at least one capture is incomplete. No match does not prove absence."
    )
    input_model = SearchObservationsInput
    resident_fields = ()
    foldable = False

    def execute(self, arguments: dict, context: ToolContext):
        try:
            request = self.input_model.model_validate(arguments)
        except ValidationError as exc:
            errors = []
            for issue in exc.errors(include_url=False):
                path = ""
                for part in issue["loc"]:
                    path += f"[{part}]" if isinstance(part, int) else ("." if path else "") + str(part)
                errors.append(SearchFeedbackError(path=path or None, message=issue["msg"]))
            return SearchObservationsFeedback(status="FAILED", errors=errors)
        access = getattr(context, "search", None)
        if access is None:
            return _failure(None, "Search access is unavailable for this instance.")
        return access.run(request)
