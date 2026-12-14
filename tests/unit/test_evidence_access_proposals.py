"""Exercise public selectors against the unchanged internal request and archive contracts."""

import json

import pytest
from pydantic import ValidationError

from anthill.evidence.proposals import (
    ReadObservation,
    SearchObservations,
    compile_read_observation,
    compile_search_observations,
)
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.host.validation import validation_detail
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputError, RawOutputStore

OBS = "obs:sample"


def test_public_selectors_preserve_internal_search_and_implicit_read():
    search = SearchObservations.model_json_schema()
    read = ReadObservation.model_json_schema()
    assert set(search["properties"]) == {"observations", "query", "cursor"}
    assert search["required"] == ["observations", "query"]
    assert set(read["properties"]) == {"observation", "lines", "byte_range"}
    assert read["required"] == ["observation"]
    assert search["additionalProperties"] is read["additionalProperties"] is False

    ids = (OBS, "obs:z", "obs:b", "a" * 128)
    query = "网" * 85 + " "
    request = SearchObservations(observations=ids, query=query, cursor="c" * 80)
    assert compile_search_observations(request) == SearchEvidenceAction(
        observation_ids=ids, query=query, cursor=request.cursor
    )
    assert compile_read_observation(ReadObservation(observation=OBS)) == ReadEvidenceAction(
        observation_id=OBS
    )
    # The private range search remains available only below the public tool.
    assert SearchEvidenceAction(
        observation_ids=ids, query=query, byte_range=(0, 5)
    ).byte_range == (0, 5)


@pytest.mark.parametrize("changes", [
    {"observations": []}, {"observations": [OBS, OBS]},
    {"observations": ["a", "b", "c", "d", "e"]}, {"observations": ["x" * 129]},
    {"cursor": "x" * 81}, {"query": ""}, {"query": "网" * 86}, {"byte_range": [0, 1]},
])
def test_search_contract_rejects_unsupported_or_out_of_bound_fields(changes):
    with pytest.raises(ValidationError):
        SearchObservations.model_validate({"observations": [OBS], "query": "q", **changes})


@pytest.mark.parametrize("field,bounds", [
    ("lines", [0, 1]), ("lines", [3, 2]), ("lines", [1]), ("lines", [True, 2]),
    ("lines", ["private-input", 2]), ("lines", [1, 2, 3]),
    ("byte_range", [-1, 1]), ("byte_range", [1, 1]), ("byte_range", [0, 1.0]),
])
def test_invalid_window_gives_static_field_specific_repair(field, bounds):
    with pytest.raises(ValidationError) as error:
        ReadObservation.model_validate({"observation": OBS, field: bounds})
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
    search = compile_search_observations(SearchObservations(observations=(OBS,), query=".*"))
    page = store.search(digest, len(data), search.query.encode(), 0, len(data))
    assert page.match_lines == (2,)
    [line] = page.match_lines
    for last, expected in [
        (line, "端口 .*\r\n"), (3, "端口 .*\r\nup\n"), (4, "端口 .*\r\nup\nlast"),
    ]:
        request = compile_read_observation(ReadObservation(
            observation=search.observation_ids[0], lines=(line, last)
        ))
        assert request.line == line
        window = store.read_lines(digest, len(data), line,
                                  before=request.before, after=request.after)
        assert window.start_byte == len(b"header\r\n")
        assert window.data == data[window.start_byte:window.end_byte] == expected.encode()


def test_long_line_begins_at_requested_anchor_then_resumes_at_exact_byte(tmp_path):
    store = RawOutputStore(tmp_path / "archive", "case:long")
    long_line = "é".encode() * MAX_WINDOW_BYTES
    data = b"first\n" + long_line + b"\n" + b"next\n" * 120
    digest = store.put(data)
    proposal = ReadObservation(observation=OBS, lines=(2, 122))
    selection = compile_read_observation(proposal)
    assert proposal.lines == (2, 122)  # Host still has the original requested end.
    assert selection.line == 2 and selection.before == 0 and selection.after == 100
    first = store.read_lines(digest, len(data), selection.line,
                             before=selection.before, after=selection.after)
    assert first.start_byte == len(b"first\n") and len(first.data) == MAX_WINDOW_BYTES
    second = compile_read_observation(ReadObservation(
        observation=OBS, byte_range=(first.end_byte, first.end_byte + MAX_WINDOW_BYTES)
    ))
    assert second.byte_range and second.line is None
    tail = store.read_range(digest, len(data), *second.byte_range)
    assert first.data + tail.data == long_line
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_INVALID_RANGE"):
        store.read_range(digest, len(data), 0, MAX_WINDOW_BYTES + 1)
