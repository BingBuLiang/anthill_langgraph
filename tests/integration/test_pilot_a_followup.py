"""Evidence selectors fail closed with precise detail and without leaking submitted data."""

import json

import pytest
from pydantic import ValidationError

from anthill.agents.inspection import EvidenceAction
from anthill.host.validation import validation_detail
from anthill.topology.requests import QueryTopologyAction


def test_af1_evidence_action_discriminated_union_and_precise_errors():
    schema = EvidenceAction.model_json_schema()
    assert schema["oneOf"] and schema["discriminator"]["propertyName"] == "operation"
    request = {"operation": "restore", "observation_ids": ["obs:1"],
               "stream": "stdout", "byte_range": [0, 800]}
    with pytest.raises(ValidationError) as exc:
        EvidenceAction.model_validate({**request, "line": 1})
    [detail] = validation_detail(exc.value, schema, redact_unknown=True)
    assert detail["error_type"] == "evidence_read_window_conflict"
    assert detail["field_path"] == "restore.byte_range"
    assert "byte_range or line" in detail["message"]

    token = "private-fixture-value"
    with pytest.raises(ValidationError) as foreign:
        EvidenceAction.model_validate({**request, "receipt_id": token})
    [detail] = validation_detail(foreign.value, schema, redact_unknown=True)
    assert detail["error_type"] == "extra_forbidden"
    assert detail["field_path"].endswith(".<extra>")
    assert token not in json.dumps(detail)
    assert "receipt_id" not in json.dumps(detail)

    for payload in (
        {"operation": "search", "observation_ids": ["obs:1"], "stream": "stdout", "query": "fixture"},
        request,
    ):
        assert EvidenceAction.model_validate(payload).operation == payload["operation"]
    for payload in (
        {"operation": "query_topology", "mode": "GET_RELATION_DETAIL", "relation_ref": "rel:1"},
        {"operation": "query_topology", "mode": "GET_RELATIONS", "device": "EXAMPLE"},
        {"operation": "query_topology", "mode": "FIND_PATH", "path_query": {
            "kind": "STRUCTURAL", "start": {"object_type": "DEVICE", "identity": {"device": "LEFT"}},
            "target": {"object_type": "DEVICE", "identity": {"device": "RIGHT"}},
        }},
    ):
        assert QueryTopologyAction.model_validate(payload).operation == payload["operation"]
        with pytest.raises(ValidationError):
            EvidenceAction.model_validate(payload)
    for payload in (
        {"operation": "inspect", "ref": "span:1"},
        {"operation": "inspect", "ref": "ev:1"},
        {"operation": "list_observations"},
        {"operation": "select_structure"},
        {"operation": "get_cognition_graph"},
    ):
        with pytest.raises(ValidationError):
            EvidenceAction.model_validate(payload)
