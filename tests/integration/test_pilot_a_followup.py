"""Evidence selectors fail closed with precise detail and without leaking submitted data."""

import json

import pytest
from pydantic import ValidationError

from anthill.evidence.tools import ReadObservation, SearchObservations
from anthill.host.validation import validation_detail
from anthill.topology.pool import Query


def test_af1_registered_archive_schemas_and_precise_errors():
    schema = ReadObservation.model_json_schema()
    assert "operation" not in schema["properties"]
    request = {"observation": "O1", "purpose": "Check the header.",
               "byte_range": [0, 800]}
    with pytest.raises(ValidationError) as exc:
        ReadObservation.model_validate({**request, "lines": [1, 1]})
    [detail] = validation_detail(exc.value, schema, redact_unknown=True)
    assert detail["error_type"] == "evidence_read_window_conflict"
    assert detail["field_path"] == "byte_range"
    assert "byte_range or lines" in detail["message"]

    token = "private-fixture-value"
    with pytest.raises(ValidationError) as foreign:
        ReadObservation.model_validate({**request, "receipt_id": token})
    [detail] = validation_detail(foreign.value, schema, redact_unknown=True)
    assert detail["error_type"] == "extra_forbidden"
    assert detail["field_path"] == "<extra>"
    assert token not in json.dumps(detail)
    assert "receipt_id" not in json.dumps(detail)

    for model, payload in (
        (SearchObservations, {"observations": ["O1"], "query": "fixture"}),
        (ReadObservation, request),
    ):
        model.model_validate(payload)
        with pytest.raises(ValidationError):
            model.model_validate({**payload, "operation": "restore"})
    for payload in (
        {"node": "example"}, {"address": "192.0.2.1"},
    ):
        Query.model_validate(payload)
        for model in (ReadObservation, SearchObservations):
            with pytest.raises(ValidationError):
                model.model_validate(payload)
    for payload in (
        {"operation": "inspect", "ref": "span:1"},
        {"operation": "inspect", "ref": "E1"},
        {"operation": "list_observations"},
        {"operation": "select_structure"},
        {"operation": "get_cognition_graph"},
    ):
        for model in (ReadObservation, SearchObservations):
            with pytest.raises(ValidationError):
                model.model_validate(payload)
