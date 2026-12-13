"""Evidence selectors fail closed with precise detail and without leaking submitted data."""

import json

import pytest
from pydantic import ValidationError

from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.host.validation import validation_detail
from anthill.topology.requests import QueryTopologyAction


def test_af1_registered_archive_schemas_and_precise_errors():
    schema = ReadEvidenceAction.model_json_schema()
    assert schema["properties"]["operation"]["const"] == "restore"
    request = {"operation": "restore", "observation_ids": ["obs:1"],
               "stream": "stdout", "byte_range": [0, 800]}
    with pytest.raises(ValidationError) as exc:
        ReadEvidenceAction.model_validate({**request, "line": 1})
    [detail] = validation_detail(exc.value, schema, redact_unknown=True)
    assert detail["error_type"] == "evidence_read_window_conflict"
    assert detail["field_path"] == "byte_range"
    assert "byte_range or line" in detail["message"]

    token = "private-fixture-value"
    with pytest.raises(ValidationError) as foreign:
        ReadEvidenceAction.model_validate({**request, "receipt_id": token})
    [detail] = validation_detail(foreign.value, schema, redact_unknown=True)
    assert detail["error_type"] == "extra_forbidden"
    assert detail["field_path"] == "<extra>"
    assert token not in json.dumps(detail)
    assert "receipt_id" not in json.dumps(detail)

    for payload in (
        {"operation": "search", "observation_ids": ["obs:1"], "stream": "stdout", "query": "fixture"},
        request,
    ):
        model = ReadEvidenceAction if payload["operation"] == "restore" else SearchEvidenceAction
        assert model.model_validate(payload).operation == payload["operation"]
    for payload in (
        {"operation": "query_topology", "mode": "GET_RELATION_DETAIL", "relation_ref": "rel:1"},
        {"operation": "query_topology", "mode": "GET_RELATIONS", "device": "EXAMPLE"},
        {"operation": "query_topology", "mode": "FIND_PATH", "path_query": {
            "kind": "STRUCTURAL", "start": {"object_type": "DEVICE", "identity": {"device": "LEFT"}},
            "target": {"object_type": "DEVICE", "identity": {"device": "RIGHT"}},
        }},
    ):
        assert QueryTopologyAction.model_validate(payload).operation == payload["operation"]
        for model in (ReadEvidenceAction, SearchEvidenceAction):
            with pytest.raises(ValidationError):
                model.model_validate(payload)
    for payload in (
        {"operation": "inspect", "ref": "span:1"},
        {"operation": "inspect", "ref": "ev:1"},
        {"operation": "list_observations"},
        {"operation": "select_structure"},
        {"operation": "get_cognition_graph"},
    ):
        for model in (ReadEvidenceAction, SearchEvidenceAction):
            with pytest.raises(ValidationError):
                model.model_validate(payload)
