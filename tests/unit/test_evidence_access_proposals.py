"""Exercise public selectors against the unchanged internal request and archive contracts."""

import json

import pytest
from pydantic import ValidationError

from anthill.context.tools import RecallContext
from anthill.topology.pool import Query
from anthill.evidence.tools import (
    SearchEvidence,
    ReadObservation,
    SearchObservations,
)
from anthill.host.validation import validation_detail
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES, RawOutputError, RawOutputStore

OBS = "O1"


@pytest.mark.parametrize("args", [
    {}, {"purpose": ""}, {"purpose": " \t\n"}, {"purpose": None}, {"purpose": 1},
    {"purpose": "x" * 1601},
])
@pytest.mark.parametrize("model, selectors", [
    (ReadObservation, {"observation": OBS}),
    (SearchObservations, {"observations": [OBS], "query": "route"}),
    (SearchEvidence, {}),
    (Query, {}),
    (RecallContext, {"ref": "history"}),
])
def test_read_requires_nonblank_purpose(model, selectors, args):
    with pytest.raises(ValidationError) as error:
        model(**selectors, **args)
    assert error.value.errors()[0]["loc"] == ("purpose",)


def test_public_selectors_preserve_internal_search_and_implicit_read():
    search = SearchObservations.model_json_schema()
    read = ReadObservation.model_json_schema()
    assert set(search["properties"]) == {"observations", "query", "regex", "ignore_case", "page", "purpose"}
    assert search["required"] == ["observations", "query", "purpose"]
    assert set(read["properties"]) == {"observation", "purpose", "lines", "byte_range"}
    assert read["required"] == ["observation", "purpose"]
    assert search["additionalProperties"] is read["additionalProperties"] is False

    ids = (OBS, "O2", "O3", "O4")
    query = "网" * 85 + " "
    request = SearchObservations(purpose="Find matches.", observations=ids, query=query)
    assert request.page == 1
    assert request.observations == ids and request.query == query
    assert request.regex is False and request.ignore_case is False
    assert ReadObservation(purpose="Check output.", observation=OBS).byte_range is None


@pytest.mark.parametrize("changes", [
    {"observations": []}, {"observations": [OBS, OBS]},
    {"observations": ["a", "b", "c", "d", "e"]}, {"observations": ["x" * 129]},
    {"page": 0}, {"page": -1}, {"page": True}, {"page": 1.5}, {"page": "2"}, {"page": None},
    {"cursor": "x"}, {"query": ""}, {"query": "网" * 86}, {"byte_range": [0, 1]},
])
def test_search_contract_rejects_unsupported_or_out_of_bound_fields(changes):
    with pytest.raises(ValidationError):
        SearchObservations.model_validate({"observations": [OBS], "query": "q", "purpose": "Find matches.", **changes})


@pytest.mark.parametrize("field,bounds", [
    ("lines", [0, 1]), ("lines", [3, 2]), ("lines", [1]), ("lines", [True, 2]),
    ("lines", ["private-input", 2]), ("lines", [1, 2, 3]),
    ("byte_range", [-1, 1]), ("byte_range", [1, 1]), ("byte_range", [0, 1.0]),
])
def test_invalid_window_gives_static_field_specific_repair(field, bounds):
    with pytest.raises(ValidationError) as error:
        ReadObservation.model_validate({"observation": OBS, "purpose": "Check output.", field: bounds})
    [issue] = validation_detail(
        error.value, ReadObservation.model_json_schema(), redact_unknown=True
    )
    assert issue["field_path"] == field
    assert issue["error_type"] == (
        "evidence_invalid_line_range" if field == "lines" else "evidence_invalid_byte_range"
    )
    assert "private-input" not in json.dumps(issue)
    hint = "1 <= start <= end" if field == "lines" else "0 <= start < end"
    assert hint in str(issue["message"])


def test_literal_location_and_inclusive_line_windows_use_original_bytes(tmp_path):
    store = RawOutputStore(tmp_path / "archive", "case:observations")
    data = "header\r\n端口 .*\r\nup\nlast".encode()
    digest = store.put(data)
    search = SearchObservations(purpose="Find matches.", observations=(OBS,), query=".*")
    page = store.search(digest, len(data), search.query.encode(), 0, len(data))
    assert page.match_lines == (2,)
    [line] = page.match_lines
    for last, expected in [
        (line, "端口 .*\r\n"), (3, "端口 .*\r\nup\n"), (4, "端口 .*\r\nup\nlast"),
    ]:
        request = ReadObservation(purpose="Verify match.", observation=search.observations[0], lines=(line, last))
        window = store.read_lines(digest, len(data), **request.line_selector())
        assert window.start_byte == len(b"header\r\n")
        assert window.data == data[window.start_byte:window.end_byte] == expected.encode()


def test_long_line_begins_at_requested_anchor_then_resumes_at_exact_byte(tmp_path):
    store = RawOutputStore(tmp_path / "archive", "case:long")
    long_line = "é".encode() * 32768
    data = b"first\n" + long_line + b"\n" + b"next\n" * 120
    digest = store.put(data)
    proposal = ReadObservation(purpose="Check output.", observation=OBS, lines=(2, 122))
    assert proposal.lines == (2, 122)
    assert proposal.line_selector() == {"line": 2, "before": 0, "after": 120}
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_INVALID_LINE"):
        store.read_lines(digest, len(data), **proposal.line_selector())
    first = store.read_lines(digest, len(data), observation_window=True, **proposal.line_selector())
    assert first.start_byte == len(b"first\n") and len(first.data) == 32768
    second = ReadObservation(
        purpose="Check output.", observation=OBS, byte_range=(first.end_byte, first.end_byte + 32768)
    )
    assert second.byte_range and second.lines is None
    tail = store.read_range(digest, len(data), *second.byte_range, observation_window=True)
    assert first.data + tail.data == long_line
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_INVALID_RANGE"):
        store.read_range(digest, len(data), 0, MAX_WINDOW_BYTES + 1)
