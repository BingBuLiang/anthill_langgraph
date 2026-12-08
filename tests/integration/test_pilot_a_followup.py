"""Pilot-A Follow-up regression and vertical integration tests (AF1-AF5)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError


from anthill.contracts.evidence_access import EvidenceAction
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
from anthill.infrastructure.agent_backends.structured_openai import _validation_detail

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

_LAB = "ebgp-evidence-p0"
_ENDPOINT = "unix:///tmp/anthill-docker.sock"
_ENGINE_ID = "engine:pilot-a-followup"
_CID = "c" * 64
_TIME = datetime(2026, 11, 27, tzinfo=UTC)


def _local_scenario() -> dict[str, object]:
    return {
        "endpoint": _ENDPOINT,
        "info": {"stdout": json.dumps(_ENGINE_ID)},
        "ps": {
            "stdout": "\n".join([
                json.dumps([f"clab-{_LAB}-ce", _LAB, "ce"]),
                json.dumps([f"clab-{_LAB}-client", _LAB, "client"]),
            ]) + "\n"
        },
        "inspect": {
            "stdout": json.dumps([
                _CID,
                f"/clab-{_LAB}-ce",
                "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
                "running",
                _LAB,
                "ce",
            ])
        },
        "exec": {
            "stdout": json.dumps({
                "vrfId": 0, "vrfName": "default", "tableVersion": 1,
                "routerId": "10.0.0.1", "defaultLocPrf": 100, "localAS": 65010,
                "totalPrefixCounter": 0, "routes": {},
            })
        },
    }


def _write_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path) -> Path:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={_LAB}\n"
        f"ANTHILL_DOCKER_ENDPOINT={_ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={_ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n",
        encoding="utf-8",
    )
    return path


def test_af1_evidence_action_discriminated_union_and_precise_errors() -> None:
    """AF1 & AF5: EvidenceAction uses discriminated union and yields precise field errors."""
    schema = DiagnosisTurn.model_json_schema()
    ea_def = schema["$defs"]["EvidenceAction"]
    assert "oneOf" in ea_def
    assert ea_def["discriminator"]["propertyName"] == "operation"

    # Mutually exclusive byte_range + line in restore
    with pytest.raises(ValidationError) as exc_info:
        DiagnosisTurn.model_validate({
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {
                    "operation": "restore",
                    "observation_ids": ["obs:1"],
                    "stream": "stdout",
                    "byte_range": [0, 800],
                    "line": 1,
                },
            },
        })
    details = _validation_detail(exc_info.value)
    assert details[0]["error_type"] == "evidence_read_window_conflict"
    assert details[0]["field_path"] == "action.INSPECT_EVIDENCE.request.restore.byte_range"
    assert "byte_range or line" in str(details[0]["message"])

    # Foreign field (receipt_id) on restore
    with pytest.raises(ValidationError) as exc_foreign:
        DiagnosisTurn.model_validate({
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {
                    "operation": "restore",
                    "observation_ids": ["obs:1"],
                    "stream": "stdout",
                    "byte_range": [0, 800],
                    "receipt_id": "rcpt:1",
                },
            },
        })
    foreign_details = _validation_detail(exc_foreign.value, schema)
    assert foreign_details[0]["error_type"] == "extra_forbidden"
    assert "receipt_id" in str(foreign_details[0]["field_path"])
    assert "Allowed fields" in str(foreign_details[0]["message"])

    for payload in (
        {"operation": "search", "observation_ids": ["obs:1"], "stream": "stdout", "query": "FROM-ISP"},
        {"operation": "restore", "observation_ids": ["obs:1"], "stream": "stdout", "byte_range": [0, 800]},
        {"operation": "query_topology", "mode": "GET_RELATION_DETAIL", "relation_ref": "rel:1"},
        {"operation": "query_topology", "mode": "GET_RELATIONS", "device": "CE"},
        {"operation": "query_topology", "mode": "FIND_PATH", "path_query": {"kind": "TOPOLOGICAL", "start": {"object_type": "DEVICE", "identity": {"device": "CE"}}, "target": {"object_type": "DEVICE", "identity": {"device": "ORIGIN"}}}},
    ):
        action = EvidenceAction.model_validate(payload)
        assert action.operation == payload["operation"]
    for payload in (
        {"operation": "inspect", "ref": "span:1"},
        {"operation": "inspect", "ref": "ev:1"},
        {"operation": "list_observations"},
        {"operation": "select_structure"},
        {"operation": "get_cognition_graph"},
    ):
        with pytest.raises(ValidationError):
            EvidenceAction.model_validate(payload)
