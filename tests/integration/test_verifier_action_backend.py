"""Capture the Verifier's outgoing JSON-mode request through CaseApplication."""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast

import pytest
from gda_fixtures import diagnosis_response
from test_p4_a_2_vertical_slices import event_rows, run

from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.resolution import HostPolicy
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.structured_openai import (
    OpenAIStructuredModel,
    _parse_model_json,
    _remove_json_trailing_commas,
)
from anthill.network.capabilities import READ_BGP_PEER
from anthill.verification.predicates import build_first_registry


@pytest.mark.parametrize("path", ["analysis", "admission"])
async def test_evaluate_rejection_circuit_preserves_results_and_budget(tmp_path, path):
    from test_p4_a_2_vertical_slices import CE_MTU, Investigation, event_rows, premise, run

    analysis = {
        "assessment_tier": 3, "assessment_scope": "Current CE–ISP eth0 OSPF adjacency",
        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION", "rationale": "Investigate cause.",
    }
    initial = {"goal_analysis": analysis, "action": {
        "kind": "EVALUATE", "assessments": [premise(CE_MTU)],
    }}
    rejected = {"action": {"kind": "EVALUATE", "assessments": [premise(
        "Unsupported claim", assessment="SUPPORTED", span_refs=["missing-span"],
    )]}}
    if path == "analysis":
        rejected["goal_analysis"] = {"assessment_tier": 1, "rationale": "Downclassify cause."}
    model = Investigation([initial, rejected, rejected, rejected], targets=[{"device": "CE"}])
    result, report, store = await run(tmp_path, model)
    assert report["stop_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
    assert len(model.actor_inputs) == 4
    assert report["accepted_assessments"]
    outcomes = event_rows(result, "verification_action_result")
    assert [row["outcome"] for row in outcomes[-3:]] == ["REJECTED"] * 3
    expected = "TARGET_TIER_MISMATCH" if path == "analysis" else "INVALID_SPAN_REFERENCE"
    assert expected in str(report["unresolved_conditions"])
    assert report["investigation"]["resource_usage"]["LLM_CALL"] == 4
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] >= 4


async def test_evaluate_rejections_reset_after_new_evidence(tmp_path):
    from test_p4_a_2_vertical_slices import (
        CE_MTU,
        ROUTE,
        Investigation,
        event_rows,
        premise,
        ref,
        run,
    )

    analysis = {
        "assessment_tier": 3, "assessment_scope": "Current CE–ISP eth0 OSPF adjacency",
        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION", "rationale": "Investigate cause.",
    }
    initial = {"goal_analysis": analysis, "action": {
        "kind": "EVALUATE", "assessments": [premise(CE_MTU)],
    }}
    rejected = {"goal_analysis": {"rationale": "Changed analysis."},
                "action": {"kind": "EVALUATE", "assessments": [premise(
                    "Unsupported claim", assessment="SUPPORTED", span_refs=["missing-span"],
                )]}}
    def read(payload, _):
        return {"action": {"kind": "READ_NETWORK", "request": {
            "device": "CE", "operation": "READ_BGP_ROUTE",
            "scope": {key: ROUTE[key] for key in ("vrf", "afi_safi", "table")},
            "args": {"prefix": ROUTE["prefix"]}, "purpose": "Observe the exact route",
        }, "investigation_refs": [ref(payload, CE_MTU)]}}
    model = Investigation([initial, rejected, rejected, read, rejected, rejected, rejected],
                          targets=[ROUTE])
    result, report, _ = await run(tmp_path, model)
    assert len(model.actor_inputs) == 7, (report, event_rows(result, "verification_action_result"))
    assert report["stop_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
    assert len(event_rows(result, "verification_read")) == 1
    assert report["observation_refs"] and report["accepted_assessments"]


async def test_rejected_read_does_not_reset_evaluate_rejections(tmp_path):
    from test_p4_a_2_vertical_slices import CE_MTU, Investigation, cli, premise, run

    analysis = {
        "assessment_tier": 3, "assessment_scope": "Current CE–ISP eth0 OSPF adjacency",
        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION", "rationale": "Investigate cause.",
    }
    initial = {"goal_analysis": analysis, "action": {
        "kind": "EVALUATE", "assessments": [premise(CE_MTU)],
    }}
    rejected = {"goal_analysis": {"rationale": "Changed analysis."},
                "action": {"kind": "EVALUATE", "assessments": [premise(
                    "Unsupported claim", assessment="SUPPORTED", span_refs=["missing-span"],
                )]}}
    read = {"action": {"kind": "READ_CLI", "request": cli()}}
    model = Investigation([initial, rejected, rejected, read, rejected], targets=[{"device": "CE"}])
    result, report, _ = await run(tmp_path, model)
    assert len(model.actor_inputs) == 5
    assert report["stop_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
    [read_result] = [row for row in event_rows(result, "verification_action_result")
                     if row["action_kind"] == "READ_CLI"]
    assert read_result["outcome"] == "REJECTED"
    assert read_result["rejections_before"] == read_result["rejections_after"] == 2
    assert not report["observation_refs"]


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


async def test_transport_retry_is_metered_and_bounded(monkeypatch):
    import httpx
    from pydantic import BaseModel

    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.infrastructure.agent_backends import structured_openai

    openai = pytest.importorskip("openai")
    attempts = []
    delays = []
    trace = DiagnosisTrace("case:transport", None)
    backend = OpenAIStructuredModel(trace, api_key="test", base_url=None, model="fixture")

    class Proposal(BaseModel):
        value: int

    class Client:
        def __init__(self, *, timeout, max_retries, **_):
            assert timeout.connect == 20
            assert max_retries == 0
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, **_):
            attempts.append(1)
            if len(attempts) <= 2:
                raise openai.APITimeoutError(request=httpx.Request("POST", "https://test.invalid"))
            return SimpleNamespace(
                _request_id=None, id="response", usage=None,
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                    content='{"value":1}', refusal=None,
                ))],
            )

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    monkeypatch.setattr(structured_openai, "sleep", fake_sleep)
    result = await backend.propose("diagnosis.general", "", {}, Proposal)
    assert result.value == 1
    assert delays == [1, 2]
    assert backend.remaining_calls() == 25
    assert [row["outcome"] for row in model_rows(trace, "llm_finished")] == [
        "APITimeoutError", "APITimeoutError", "VALIDATED",
    ]

    attempts.clear()
    backend.budget.limits[BudgetResource.LLM_CALL] = 4
    with pytest.raises(ModelCallFailed, match="APITimeoutError"):
        await backend.propose("diagnosis.general", "", {}, Proposal)
    assert len(attempts) == 1
    assert backend.remaining_calls() == 0


async def test_verifier_wire_compacts_assessments_without_mutating_typed_progress(monkeypatch):
    from datetime import UTC, datetime

    from anthill.contracts.goals import (
        AssessmentProposal,
        AssessmentRecord,
        VerificationTurnProposal,
    )
    from anthill.diagnosis.agents.structured import VerificationModelCall, verification_model_call
    from anthill.diagnosis.hypothesis_verification.planner import VerificationProgress

    openai = pytest.importorskip("openai")
    records = tuple(AssessmentRecord(
        assessment_id=f"a{i}", case_id="case", goal_id="goal", assignment_ref="assignment",
        producer_ref="assignment", case_revision=1, scope_revision=1,
        admitted_at=datetime(2026, 11, 21, tzinfo=UTC),
        proposal=AssessmentProposal(
            statement=f"premise {i}", premise_role="FACTUAL", assessment="SUPPORTED",
            conclusion_scope="scope", explanation="Supported by evidence.",
        ),
    ) for i in range(8))
    progress = VerificationProgress(rounds=1, findings=(), gaps=(), admitted_assessments=records)
    captured = []

    class Client:
        def __init__(self, **_):
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, **kwargs):
            captured.append(json.loads(kwargs["messages"][1]["content"]))
            return SimpleNamespace(
                _request_id=None, id="response", usage=None,
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                    content='{"action":{"kind":"STOP","reason":"Finished."}}', refusal=None,
                ))],
            )

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    backend = OpenAIStructuredModel(
        DiagnosisTrace("case", None), api_key="test", base_url=None, model="fixture",
    )
    call = VerificationModelCall(
        call_id="call", case_id="case", goal_id="goal", assignment_ref="assignment",
        round=1, attempt=1, prepare=lambda: {"progress": progress}, instructions=lambda: "",
        on_dispatch=lambda: None, correction_bytes=0,
    )
    token = verification_model_call.set(call)
    try:
        await backend.propose("diagnosis.verifier", "", None, VerificationTurnProposal)
    finally:
        verification_model_call.reset(token)

    assessment_rows = captured[0]["progress"]["admitted_assessments"]
    assert [row["assessment_id"] for row in assessment_rows] == [row.assessment_id for row in records]
    assert [row["proposal"] for row in assessment_rows] == [
        row.proposal.model_dump(mode="json") for row in records
    ]
    assert all("assignment_ref" not in row for row in assessment_rows)
    assert progress.admitted_assessments == records
    assert all(isinstance(row, AssessmentRecord) for row in progress.admitted_assessments)


def test_trailing_comma_repair_preserves_strings():
    raw = '{"text":"literal ,} and \\\" quote", "values":[1,],}'
    assert json.loads(_remove_json_trailing_commas(raw)) == {
        "text": 'literal ,} and " quote', "values": [1],
    }
    for invalid in ('{"values":[,]}', '{"values":[1,,]}'):
        with pytest.raises(json.JSONDecodeError):
            json.loads(_remove_json_trailing_commas(invalid))



def test_missing_object_comma_repair_preserves_values_and_validates_schema():
    from anthill.contracts.goals import VerificationTurnProposal

    repaired, kind = _parse_model_json(
        '{"action":{"kind":"STOP" "reason":"Retain the literal ,} and the exact value."}}'
    )
    assert kind == "MISSING_MEMBER_COMMA"
    parsed = VerificationTurnProposal.model_validate_json(repaired)
    assert parsed.action.reason == "Retain the literal ,} and the exact value."


def test_json_repair_escapes_literal_control_characters_inside_values():
    raw = '{"action":{"kind":"STOP","reason":"first\nsecond\tthird"}}'
    repaired, kind = _parse_model_json(raw)
    assert kind == "UNESCAPED_STRING_CONTROL"
    assert json.loads(repaired)["action"]["reason"] == "first\nsecond\tthird"


@pytest.mark.parametrize("raw,code", [
    ('{"action":{"kind":"STOP"', "json_invalid"),
    ('{"action":{"kind":"STOP" "kind":"EVALUATE"}}', "duplicate_json_key"),
    ('{"action":{"kind":"STOP","reason":"an unescaped "quote" here"}}', "json_invalid"),
])
def test_json_repair_rejects_incomplete_or_ambiguous_values(raw, code):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    with pytest.raises(ModelCallFailed, match=code):
        _parse_model_json(raw)


def model_rows(trace: DiagnosisTrace, kind: str) -> list[dict[str, Any]]:
    return [
        cast("dict[str, Any]", event["payload"])
        for event in trace.events if event["kind"] == kind
    ]


def assert_wire_schema(schema):
    assert schema["required"] == ["action"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"action", "goal_analysis"}
    assert schema["$defs"]["GoalAnalysis"]["required"] == ["rationale"]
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
        (json.dumps(EVALUATE)[:-1] + ",}", None),
        (json.dumps(EVALUATE).replace('"EVALUATE", "claims"', '"EVALUATE" "claims"'), None),
        ('{"action":{"kind":"STOP","reason":"truncated"', "json_invalid"),
        ('{"action":{"kind":"STOP","reason":"a",},"action":'
         + json.dumps(EVALUATE["action"]) + ',}', "duplicate_json_key"),
        ("LOCAL_INPUT_LIMIT", "LLM_INPUT_LIMIT"),
        ("AUTHENTICATION_FAILED", "MODEL_AUTHENTICATION_FAILED"),
        ("CONNECTION_THEN_SUCCESS", None),
        ("DEBUG_REVIEW", "missing"),
        ("DEBUG_REDACT", "extra_forbidden"),
        ("DEBUG_WRITE_FAIL", "json_invalid"),
        ((
            '{"action":{"kind":"private-invalid-tag"}}',
            '{"action":{"kind":"READ_NETWORK","request":{"purpose":"Read","operation":"READ_BGP_PEER"}}}',
            json.dumps(EVALUATE),
        ), None),
        ((
            '{"action":{"kind":"READ_NETWORK","request":{"purpose":"Read","operation":"READ_BGP_PEER"}}}',
            '{"action":{"kind":"READ_NETWORK","request":{"purpose":"Read","operation":"READ_BGP_PEER"}}}',
        ), "missing"),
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

    debug_dir = tmp_path / "case.db.model_debug"
    debug_enabled = isinstance(raw, str) and raw.startswith("DEBUG_")
    if raw == "DEBUG_WRITE_FAIL":
        debug_dir.write_text("unwritable archive target")
    backend = Backend(
        model_trace, api_key="test-key", base_url=None, model="fixture",
        local_debug_dir=debug_dir if debug_enabled else None,
    )

    class Client:
        def __init__(self, *, max_retries, **_):
            assert max_retries == 0
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            from anthill.diagnosis.agents.structured import verification_model_call
            from anthill.infrastructure.agent_backends import structured_openai

            if raw == "LOCAL_INPUT_LIMIT" and verification_model_call.get() is not None:
                monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 1)
            return self

        async def __aexit__(self, *_):
            if raw == "LOCAL_INPUT_LIMIT":
                from anthill.infrastructure.agent_backends import structured_openai

                monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 200_000)

        async def create(self, *, messages, response_format, **_):
            system, schema_json = messages[0]["content"].split("\nOutput JSON Schema:\n")
            schema = json.loads(schema_json)
            payload = json.loads(messages[1]["content"])
            assert response_format == {"type": "json_object"}
            if "claims" in str(schema) and "action" in schema["properties"]:
                assert_wire_schema(schema)
                assert all(kind in system for kind in schema["properties"]["action"][
                    "discriminator"
                ]["mapping"])
                assert "stopping_rationale" not in system
                assert payload["goal"]["question"] == backend.question
                verifier_messages.append(messages)
                content = raw[len(verifier_messages) - 1] if isinstance(raw, tuple) else raw
                if raw in ("AUTHENTICATION_FAILED", "CONNECTION_THEN_SUCCESS"):
                    import httpx

                    request = httpx.Request("POST", "https://localhost.invalid")
                    if raw == "AUTHENTICATION_FAILED":
                        raise openai.AuthenticationError(
                            "test-key private auth body",
                            response=httpx.Response(401, request=request),
                            body={"secret": "private auth body"},
                        )
                    if len(verifier_messages) == 1:
                        raise openai.APIConnectionError(
                            message="private auth body", request=request,
                        )
                    content = json.dumps(EVALUATE)
                elif isinstance(raw, str) and debug_enabled:
                    content = {
                        "DEBUG_REVIEW": '{"action":{"kind":"STOP"}}',
                        "DEBUG_REDACT": (
                            '{"action":{"kind":"STOP","reason":"raw-mtusecret",'
                            '"test-key":"raw-mtusecret"}}'
                        ),
                        "DEBUG_WRITE_FAIL": "test-key malformed json raw-mtusecret",
                    }[raw]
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
                        "question": backend.question,
                    }],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": READ_BGP_PEER,
                        "targets": [TARGET],
                        "question": backend.question, "purpose": "DISCOVER_DEPENDENCY",
                        "hypothesis_ref": "H1", "investigate_question": "U-state",
                    },
                })
            else:
                content = json.dumps(diagnosis_response(payload, {
                    "hypotheses": [], "critical_unknowns": [],
                    "action": {"kind": "ABSTAIN", "reason": "Retain the verification report."},
                }))
            return SimpleNamespace(
                _request_id="fixture-request", id="fixture-completion",
                usage=SimpleNamespace(
                    prompt_tokens=19, completion_tokens=7, total_tokens=26,
                    prompt_tokens_details=SimpleNamespace(
                        cached_tokens=5, extra="private auth body",
                    ),
                ),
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
    role = AgentRoleRegistry.from_package().get("diagnosis.verifier")
    predicates = build_first_registry()
    starts = model_rows(model_trace, "llm_started")
    verifier_starts = [row for row in starts if row["role"] == "diagnosis.verifier"]
    attempts = len(verifier_starts)
    assert len(verifier_messages) == attempts
    finished = model_rows(model_trace, "llm_finished")
    failures = [row["outcome"] for row in finished if "INVALID_MODEL_OUTPUT" in row["outcome"]]
    for row in finished:
        if row["usage"] is not None:
            assert row["usage"] == {
                "prompt_tokens": 19, "completion_tokens": 7, "total_tokens": 26,
                "prompt_tokens_details": {"cached_tokens": 5},
            }
    failures_by_attempt = event_rows(result, "verification_model_failure")
    requests = zip(verifier_starts, verifier_messages, strict=True)
    for attempt, (start, messages) in enumerate(requests, 1):
        system, user = (message["content"] for message in messages)
        instructions, wire_schema = system.split("\nOutput JSON Schema:\n")
        stable, _, _ = instructions.partition("\nCORRECTIONS REQUIRED FROM A PRIOR PROPOSAL:")
        assert stable == role.instructions.rstrip()
        assert start["role_version"] == role.definition_version
        for obsolete in ("stopping_rationale", "discovery_intent", "retry_obligation_refs"):
            assert obsolete not in system

        payload = json.loads(user)
        assert TARGET in payload["exact_targets"]
        assert payload["allowed_operations"] == [READ_BGP_PEER]
        assert payload["allow_decisive_claims"] is True
        assert "context" in payload and "progress" in payload
        capabilities = payload["verification_capabilities"]
        assert [(cap["predicate"], cap["object_type"]) for cap in capabilities] == [
            (spec.name.value, spec.subject_type.value) for spec in predicates.specifications
        ]
        for cap, spec in zip(capabilities, predicates.specifications, strict=True):
            assert cap["args"] == spec.args_model.model_json_schema()
            assert cap["identity"] == predicates.identity_schema(spec.subject_type)
            assert cap["proof_scope"] == spec.proof_scope
            assert set(cap["authorized_operations"]) == (
                set(cap["platform_read_operations"]) & set(payload["allowed_operations"])
            )
        [peer] = [
            cap for cap in capabilities
            if (cap["predicate"], cap["object_type"]) == ("EQUALS", "BGP_PEER")
        ]
        assert peer["checker_installed"]
        assert peer["authorized_operations"] == [READ_BGP_PEER]
        assert start["attempt"] == attempt
        assert start["assignment_ref"] == report["assignment_ref"]
        assert start["goal_id"] == report["goal_id"]
        assert start["precharged"]
        for key, blob in (("prompt", system), ("schema", wire_schema), ("payload", user)):
            assert start[f"{key}_sha256"] == sha256(blob.encode()).hexdigest()
        assert start["input_component_bytes"] == {
            "system": len(system.encode()),
            "instructions": len(instructions.encode()),
            "schema": len(wire_schema.encode()),
            "payload": len(user.encode()),
            "correction": (
                len(("\nCORRECTIONS REQUIRED" + instructions.split(
                    "\nCORRECTIONS REQUIRED", 1,
                )[1]).encode()) if "\nCORRECTIONS REQUIRED" in instructions else 0
            ),
            "evidence_feedback": 0,
        }
    assert all(
        row["call_id"] == verifier_starts[row["attempt"] - 1]["call_id"]
        for row in failures_by_attempt if row["dispatched"]
    )
    assert "private-invalid-tag" not in str(model_trace.events) + str(result.diagnosis_trace)
    assert "test-key" not in str(model_trace.events) + str(result.diagnosis_trace)
    assert "raw-mtusecret" not in str(model_trace.events) + str(result.diagnosis_trace)
    assert "private auth body" not in str(model_trace.events) + str(result.diagnosis_trace)
    if not debug_enabled:
        assert not debug_dir.exists()
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == len(starts) + (raw == "LOCAL_INPUT_LIMIT")
        findings = tx.findings(result.case_id)
        observations = tx.observations(result.case_id)
    if raw in ("LOCAL_INPUT_LIMIT", "AUTHENTICATION_FAILED"):
        [failure] = failures_by_attempt
        assert attempts == (raw == "AUTHENTICATION_FAILED")
        assert failure["code"] == expected_error and failure["decision"] == "TERMINAL_FAILURE"
        assert failure["precharged"] and failure["dispatched"] == (attempts == 1)
        assert report["stop_reason"] == "PLANNER_MODEL_FAILED"
        assert not findings and not observations
        return
    if debug_enabled:
        verifier_finishes = [row for row in finished if row.get("attempt")]
        assert len(verifier_finishes) == attempts == 2
        assert not findings and not observations and not report["accepted_assessments"]
        for index, response in enumerate(verifier_finishes):
            info = response["local_debug"]
            if raw == "DEBUG_WRITE_FAIL":
                assert info == {"status": "UNAVAILABLE"}
                continue
            captured = debug_dir / info["ref"]
            data = captured.read_bytes()
            assert captured.stat().st_mode & 0o777 == 0o600
            assert captured.parent.stat().st_mode & 0o777 == 0o700
            assert sha256(data).hexdigest() == info["record_sha256"]
            record = json.loads(data)
            start = verifier_starts[index]
            assert record["binding"]["call_id"] == start["call_id"]
            assert record["system_sha256"] == start["prompt_sha256"]
            assert record["system_status"] == "OMITTED" and record["replayable"] is False
            assert record["schema_sha256"] == start["schema_sha256"]
            assert record["payload"]["sha256"] == start["payload_sha256"]
            assert record["payload"]["status"] == "REDACTED"
            if raw == "DEBUG_REVIEW":
                assert record["output"]["status"] == "COMPLETE"
                assert record["output"]["content"] == '{"action":{"kind":"STOP"}}'
            else:
                assert record["output"]["status"] == "REDACTED"
                assert b"raw-mtusecret" not in data and b"test-key" not in data
    if expected_error is None:
        if raw == "CONNECTION_THEN_SUCCESS":
            assert attempts == 2 and not failures
            assert [row["decision"] for row in failures_by_attempt] == ["RETRY_TRANSPORT"]
            assert not verifier_starts[1]["input_component_bytes"]["correction"]
        elif isinstance(raw, tuple):
            assert attempts == 3 and len(failures_by_attempt) == 2
            assert [row["detail"][0]["field_path"] for row in failures_by_attempt] == [
                "action.kind", "action.READ_NETWORK.request.device",
            ]
            assert len({row["signature"] for row in failures_by_attempt}) == 2
            assert [row["decision"] for row in failures_by_attempt] == ["CORRECT_SCHEMA"] * 2
        else:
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
        assert plan["call_id"] == outcome["call_id"] == verifier_starts[-1]["call_id"]
        assert outcome["finding_refs"] and outcome["obligation_refs"]
    else:
        assert attempts == len(failures) == 2
        assert all(expected_error in outcome for outcome in failures)
        assert report["stop_reason"] == "PLANNER_MODEL_FAILED"
        assert failures_by_attempt[-1]["decision"] == "REPEATED_SCHEMA_ERROR"
        assert failures_by_attempt[-1]["actual_calls"] == 2
        assert failures_by_attempt[-1]["signature"] == failures_by_attempt[0]["signature"]
        assert failures_by_attempt[-1]["detail"][0]["error_type"] == expected_error
        assert not observations and not findings and not report["accepted_assessments"]
        assert not event_rows(result, "verification_plan")
        assert not event_rows(result, "verification_action_result")


@pytest.mark.parametrize(("change", "error"), [
    ("none", None),
    ("raw_revocation", "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"),
    ("archive", "RAW_OUTPUT_DIGEST_MISMATCH"),
    ("slice", "EVIDENCE_FEEDBACK_SLICE_CHANGED"),
    ("raw_budget", "MODEL_RAW_BYTES_EXHAUSTED"),
    ("scan_budget", "ARCHIVE_SCAN_BYTES_EXHAUSTED"),
    ("scope", "OBSERVATION_OUTSIDE_ASSIGNMENT"),
    ("assignment", "ASSIGNMENT_REVOKED"),
    ("deadline", "ASSIGNMENT_INACTIVE"),
    ("llm_budget", "LLM_CALL"),
    ("abandon", None),
    ("exception", None),
    ("cancel", None),
    ("structured", None),
])
async def test_ospf_feedback_revalidation_and_real_receipt(tmp_path, monkeypatch, change, error):
    from collections import Counter
    from datetime import timedelta

    from test_p4_a_2_vertical_slices import CE_MTU, Investigation, cli, inspect, premise

    from anthill.case.evidence_access import EvidenceAccess
    from anthill.case.orchestration.verification_host import VerificationHost

    openai = pytest.importorskip("openai")
    trace = DiagnosisTrace("case:p4a2", None)
    gda = Investigation([], targets=[{"device": "CE"}])
    class OspfBackend(OpenAIStructuredModel):
        question = gda.question

    backend = OspfBackend(trace, api_key="test-key", base_url=None, model="fixture")
    verifier_requests = []
    observed = {}
    old_begin = VerificationHost.begin
    old_take = EvidenceAccess.take_feedback

    def begin(host, assignment):
        observed.update(host=host, assignment=assignment)
        return old_begin(host, assignment)

    def take(access):
        feedback = old_take(access)
        if feedback is not None:
            observed.update(access=access, feedback=feedback)
        return feedback

    monkeypatch.setattr(VerificationHost, "begin", begin)
    monkeypatch.setattr(EvidenceAccess, "take_feedback", take)

    def respond(messages):
        system = messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        if '"propertyName":"kind"' not in system or "READ_CLI" not in system or "CONCLUDE" in system:
            if "diagnosis_revision" in payload:
                return gda.general(payload)
            return {"goal": {"symptoms": [{
                "symptom_id": "sym-1", "description": gda.question, "object_hints": ["CE"],
            }]}}
        verifier_requests.append((system, payload))
        index = len(verifier_requests)
        if index == 1:
            return {"action": {"kind": "EVALUATE", "assessments": [premise(CE_MTU)]}}
        if index == 2:
            [record] = payload["progress"]["admitted_assessments"]
            return {"action": {
                "kind": "READ_CLI", "request": cli(),
                "investigation_refs": [record["premise_id"]],
            }}
        if index == 3:
            [observation] = payload["context"]["observation_summary"]
            return {"action": {"kind": "INSPECT_EVIDENCE", "request": (
                {"operation": "list_observations"} if change == "structured"
                else inspect(observation["observation_id"])
            )}}
        feedback = payload.get("evidence_access_feedback")
        if index == 4:
            access = observed["access"]
            if change != "structured":
                [window] = feedback["windows"]
                assert '"mtu": 1500' in window["text"]
                receipt = window["receipt_id"]
                assert receipt in access._pending and receipt not in access.receipts
                observed["receipt"] = receipt
            host, assignment = observed["host"], observed["assignment"]
            if change == "raw_revocation":
                access.allow_text = False
            elif change == "archive":
                digest = access._pending[observed["receipt"]].blob_digest
                [blob] = list(tmp_path.rglob(digest))
                blob.write_bytes(b"X" * blob.stat().st_size)
            elif change == "slice":
                observed["feedback"]["windows"][0]["text"] += " altered"
            elif change in {"raw_budget", "scan_budget"}:
                resource = (
                    BudgetResource.MODEL_RAW_BYTES if change == "raw_budget"
                    else BudgetResource.ARCHIVE_SCAN_BYTES
                )
                access.budget.limits[resource] = access.budget.used[resource]
            elif change == "scope":
                access.permits_observation = lambda _: False
            elif change == "assignment":
                host.revoked.add(assignment.assignment_ref)
            elif change == "deadline":
                host.now = lambda: assignment.expires_at + timedelta(seconds=1)
            return {"action": {"kind": "EVALUATE"}}
        if index == 5:
            assert "verification_evaluate_requires_work" in system
            if change == "abandon":
                return {"action": {"kind": "EVALUATE"}}
            if change == "exception":
                raise RuntimeError("fixture private error body")
            if change == "cancel":
                raise asyncio.CancelledError
            if error:
                assert feedback["status"] == "REJECTED" and feedback["code"] == error
                assert "windows" not in feedback and "retained_text" not in feedback
                return {"action": {"kind": "STOP", "reason": "Window unavailable."}}
            if change == "structured":
                assert feedback["observations"] == verifier_requests[3][1][
                    "evidence_access_feedback"
                ]["observations"]
                return {"action": {"kind": "STOP", "reason": "Inventory reviewed."}}
            assert feedback["windows"] == verifier_requests[3][1][
                "evidence_access_feedback"
            ]["windows"]
            assert observed["receipt"] not in observed["access"].receipts
            return {"action": {"kind": "INSPECT_EVIDENCE", "request": {
                "operation": "retain", "receipt_id": observed["receipt"],
            }}}
        if index == 6:
            span = feedback["span"]
            assert span["receipt_id"] == observed["receipt"]
            assert '"mtu": 1500' in feedback["retained_text"]
            return {"action": {"kind": "EVALUATE", "assessments": [premise(
                CE_MTU, assessment="SUPPORTED", explanation="Archived eth0 reports MTU 1500.",
                span_refs=[span["span_id"]],
            )]}}
        assert index == 7
        return {"action": {"kind": "STOP", "reason": "The mechanism needs further evidence."}}

    class Client:
        def __init__(self, *, max_retries, **_):
            assert max_retries == 0
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, *, messages, **_):
            return SimpleNamespace(
                _request_id="fixture", id="fixture", usage=None,
                choices=[SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=json.dumps(respond(messages))),
                )],
            )

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    app_options = (
        {"quota_overrides": {BudgetResource.LLM_CALL: 7}} if change == "llm_budget" else {}
    )
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run(tmp_path, backend, **app_options)
        assert not observed["access"]._pending and not observed["access"].receipts
        assert len(verifier_requests) == 5
        return
    result, report, store = await run(tmp_path, backend, **app_options)
    [read_event] = event_rows(result, "verification_read")
    assert read_event["physical_reads"] == 1
    failures = event_rows(result, "verification_model_failure")
    assert failures[0]["decision"] == "CORRECT_SCHEMA"
    assert not observed["access"]._pending
    deliveries = event_rows(result, "evidence_window_delivered")
    redeliveries = event_rows(result, "evidence_feedback_redelivery")
    starts = model_rows(trace, "llm_started")
    assert '"mtu": 1500' not in str(trace.events) + str(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        observations = tx.observations(result.case_id)
        spans = tx.spans(result.case_id)
        assert not tx.findings(result.case_id)
    assert len(observations) == 1
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.used[BudgetResource.LLM_CALL] == len(starts)
    if change in {"assignment", "deadline", "llm_budget"}:
        assert len(verifier_requests) == 4 and not deliveries and not redeliveries
        assert failures[-1]["code"] == error and not failures[-1]["dispatched"]
        assert not spans
    else:
        [redelivery] = redeliveries
        assert redelivery["invocation"] != failures[0]["call_id"]
        wire_start = next(row for row in starts if row["call_id"] == redelivery["invocation"])
        wire_feedback = verifier_requests[4][1]["evidence_access_feedback"]
        assert wire_start["input_component_bytes"]["evidence_feedback"] == len(
            json.dumps(wire_feedback, ensure_ascii=False, separators=(",", ":")).encode()
        )
        assert redelivery["status"] == ("REJECTED" if error else "OK")
        assert redelivery["code"] == error
        if change != "none":
            assert not deliveries and not spans
            assert len(verifier_requests) == 5
            if change == "abandon":
                assert failures[-1]["decision"] == "REPEATED_SCHEMA_ERROR"
            if change == "exception":
                assert failures[-1]["code"] == "MODEL_CLIENT_ERROR"
                assert report["stop_reason"] == "PLANNER_MODEL_FAILED"
                assert "fixture private error body" not in str(trace.events) + str(
                    result.diagnosis_trace
                )
            return
        [delivered] = deliveries
        [span] = spans
        assert delivered["receipt_id"] == span.receipt_id == observed["receipt"]
        assert delivered["invocation"] == redelivery["invocation"]
        assert delivered["slice_digest"] == span.slice_digest
        observation = observations[0]
        raw = store.raw_outputs(result.case_id).read_range(
            span.blob_digest, observation.raw_output_refs[0].captured_bytes,
            span.start_byte, span.end_byte,
        )
        assert sha256(raw.data).hexdigest() == span.slice_digest
        assessment_counts = Counter(
            row["proposal"]["assessment"] for row in report["accepted_assessments"]
        )
        assert assessment_counts["SUPPORTED"] == 1 and span.span_id in report["span_refs"]
        size = len(raw.data)
        assert redelivery["raw_bytes"] == size
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 3 * size
        assert budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == 3 * size
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 2
