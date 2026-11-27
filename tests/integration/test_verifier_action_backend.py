"""Capture the Verifier's outgoing JSON-mode request through CaseApplication."""

import json
from types import SimpleNamespace

import pytest
from test_p4_a_2_vertical_slices import event_rows, run

from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.resolution import HostPolicy
from anthill.contracts.enums import BudgetResource
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import READ_BGP_PEER

PEER = "192.0.2.6"
TARGET = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": PEER}
READ = {
    "device": "CE", "operation": READ_BGP_PEER, "purpose": "Read the scoped peer state",
    "scope": {"vrf": "default", "afi_safi": "ipv4"}, "args": {"peer": PEER},
}
CLAIM = {
    "role": "DECISIVE", "relevance": "Check the exact BGP session state.",
    "claim": {
        "predicate": "EQUALS",
        "subject": {"object_type": "BGP_PEER", "identity": TARGET},
        "scope": {"device": "CE"},
        "args": {"attribute": "session_state", "expected": "Established"},
    },
}
EVALUATE = {"action": {"kind": "EVALUATE", "claims": [CLAIM]}}


def assert_wire_schema(schema):
    assert schema["required"] == ["action"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"action"}
    action = schema["properties"]["action"]
    assert action["discriminator"]["propertyName"] == "kind"
    branches = action["discriminator"]["mapping"]
    assert set(branches) == {
        "READ_NETWORK", "READ_CLI", "INSPECT_EVIDENCE", "LOAD_SKILL",
        "EVALUATE", "DISCOVER_BINDING", "RETRY_OBLIGATION", "STOP",
    }
    assert {branch["$ref"] for branch in action["oneOf"]} == set(branches.values())
    for kind, ref in branches.items():
        branch = schema["$defs"][ref.rsplit("/", 1)[1]]
        assert branch["additionalProperties"] is False
        assert "kind" in branch["required"]
        assert branch["properties"]["kind"]["const"] == kind
        assert ("claims" in branch["properties"]) is (kind == "EVALUATE")

    def validate_refs(value):
        if isinstance(value, dict):
            if "$ref" in value:
                assert value["$ref"].removeprefix("#/$defs/") in schema["$defs"]
            for child in value.values():
                validate_refs(child)
        elif isinstance(value, list):
            for child in value:
                validate_refs(child)

    validate_refs(schema)


@pytest.mark.parametrize(
    ("raw", "expected_error"),
    [
        (json.dumps(EVALUATE), None),
        (json.dumps({"action": {"kind": "READ_NETWORK", "request": READ, "claims": [CLAIM]}}),
         "extra_forbidden"),
        (json.dumps({"action": {"kind": "STOP", "reason": "stop", "read_network": READ}}),
         "extra_forbidden"),
        (json.dumps({"action": {"kind": "UNKNOWN"}}), "union_tag_invalid"),
        (json.dumps({"action": [{"kind": "STOP", "reason": "stop"}, EVALUATE["action"]]}),
         "dict_type"),
        (json.dumps({"action": {"kind": "EVALUATE", "claims": [CLAIM, {}]}}), "missing"),
        (json.dumps({"action": {"kind": "EVALUATE", "claims": [CLAIM], "assessments": [{}]}}),
         "missing"),
        (json.dumps({**EVALUATE, "goal_id": "forged", "assignment_ref": "forged"}),
         "extra_forbidden"),
        ('{"action":{"kind":"STOP","reason":"stop"},"action":'
         + json.dumps(EVALUATE["action"]) + '}', "duplicate_json_key"),
    ],
)
async def test_actual_verifier_wire_schema_and_execution(
    tmp_path, monkeypatch, raw, expected_error
):
    openai = pytest.importorskip("openai")
    verifier_messages = []
    model_trace = DiagnosisTrace("case:p4a2", None)
    class Backend(OpenAIStructuredModel):
        question = "Is the CE BGP peer session Established?"

    backend = Backend(model_trace, api_key="test-key", base_url=None, model="fixture")

    class Client:
        def __init__(self, **_):
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, *, messages, response_format, **_):
            system, schema_json = messages[0]["content"].split("\nOutput JSON Schema:\n")
            schema = json.loads(schema_json)
            payload = json.loads(messages[1]["content"])
            assert response_format == {"type": "json_object"}
            if "action" in schema["properties"]:
                assert_wire_schema(schema)
                assert all(kind in system for kind in schema["properties"]["action"][
                    "discriminator"
                ]["mapping"])
                assert "stopping_rationale" not in system
                assert payload["goal"]["question"] == backend.question
                verifier_messages.append(messages)
                content = raw
            elif "diagnosis_revision" not in payload:
                content = json.dumps({
                    "goal": {"symptoms": [{
                        "symptom_id": "s1", "description": "CE reports a BGP session fault.",
                        "object_hints": ["CE"],
                    }]},
                    "scope_prior": {"observation_targets": ["CE"]},
                })
            elif payload["diagnosis_revision"] == 0:
                content = json.dumps({
                    "hypotheses": [{
                        "ref": "H1", "mechanism": "Check BGP session availability.",
                        "rationale": "The exact peer state is observable.",
                    }],
                    "critical_unknowns": [{
                        "ref": "U-state", "hypothesis_refs": ["H1"],
                        "question": backend.question, "observation_operation": READ_BGP_PEER,
                    }],
                    "verify_hypothesis": {
                        "requested_operation": READ_BGP_PEER,
                        "targets": [TARGET],
                        "goal": {
                            "question": backend.question, "purpose": "DISCOVER_DEPENDENCY",
                            "hypothesis_refs": ["H1"], "critical_unknown_refs": ["U-state"],
                        },
                    },
                })
            else:
                content = json.dumps({
                    "hypotheses": [], "critical_unknowns": [],
                    "abstain": "Retain the verification report.",
                })
            return SimpleNamespace(
                _request_id="fixture-request", id="fixture-completion", usage=None,
                choices=[SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content=content),
                )],
            )

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)

    def peer_response(script):
        response = json.dumps({PEER: {"bgpState": "Established"}})
        return script.replace(
            "    else:\n        sys.stdout.write('{}')",
            f"    elif {PEER!r} in cli:\n        sys.stdout.write({response!r})"
            "\n    else:\n        sys.stdout.write('{}')",
        )

    result, report, store = await run(
        tmp_path, backend, configure_docker=peer_response,
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_BGP_PEER}),
        ),
    )
    starts = [
        event["payload"] for event in model_trace.events if event["kind"] == "llm_started"
    ]
    attempts = sum(isinstance(row, dict) and row["role"] == "diagnosis.verifier" for row in starts)
    failures = [
        outcome for event in model_trace.events if event["kind"] == "llm_finished"
        if isinstance(row := event["payload"], dict)
        and isinstance(outcome := row["outcome"], str) and "INVALID_MODEL_OUTPUT" in outcome
    ]
    assert len(verifier_messages) == attempts
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == len(starts)
        findings = tx.findings(result.case_id)
        observations = tx.observations(result.case_id)
    if expected_error is None:
        assert attempts == 1 and not failures
        assert report["status"] == "ANSWERED"
        assert len(observations) == 1 and observations[0].operation == READ_BGP_PEER
        assert any(row.assertion_truth == "TRUE" for row in findings)
        [plan] = event_rows(result, "verification_plan")
        [outcome] = event_rows(result, "verification_action_result")
        for row in (plan, outcome):
            assert row["goal_id"] == report["goal_id"]
            assert row["assignment_ref"] == report["assignment_ref"]
        assert plan["action"]["kind"] == outcome["action_kind"] == "EVALUATE"
        assert outcome["finding_refs"] and outcome["obligation_refs"]
    else:
        assert attempts == len(failures) == 2
        assert all(expected_error in outcome for outcome in failures)
        assert report["stop_reason"] == "PLANNER_MODEL_FAILED"
        assert not observations and not findings and not report["accepted_assessments"]
        assert not event_rows(result, "verification_plan")
        assert not event_rows(result, "verification_action_result")
