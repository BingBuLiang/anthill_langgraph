"""P01 regressions through the production Case, OpenAI SDK, and SQLite."""

import json

import httpx
import openai
import pytest
from test_p4_a_1_vertical_slices import ENDPOINT, LAB, _fake_docker, inspect_stdout

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.diagnosis.general_diagnosis import supervisor
from anthill.infrastructure.agent_backends import structured_openai
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.environment import LabEnvironment
from anthill.repair.handoff import load_handoff

PREFIX = "10.10.10.0/24"
ROUTE_SCOPE = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}
READ_ROUTE = {
    "device": "CE", "operation": "READ_BGP_ROUTE", "scope": ROUTE_SCOPE,
    "args": {"prefix": PREFIX}, "purpose": "Check local routing state",
}
SCOPING = {
    "goal": {"symptoms": [{"symptom_id": "s1", "description": "Check the local route",
                           "object_hints": ["CE"]}]},
    "scope_prior": {"observation_targets": ["CE"]},
}
CONFIG = (
    "router bgp 65000\n neighbor 192.0.2.6 route-map FROM-ISP in\n"
    "ip prefix-list P permit 10.10.10.0/24\n"
    "route-map FROM-ISP deny 5\n match ip address prefix-list P\n"
    "route-map FROM-ISP permit 10\n"
)
LOCALIZATION = "CE BGP neighbor 192.0.2.6 inbound FROM-ISP, deny sequence 5 matching P"


def completion(*, content=None, calls=(), choices=None):
    message = {"role": "assistant"}
    if calls:
        message["tool_calls"] = list(calls)
    else:
        message["content"] = json.dumps(content)
    return httpx.Response(200, json={
        "id": "fixture-completion", "object": "chat.completion", "created": 1, "model": "fixture",
        "choices": choices if choices is not None else [{
            "index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message,
        }],
    })


def tools_reply(name, arguments, *extra):
    return completion(calls=[
        {"id": f"call-{index}", "type": "function",
         "function": {"name": tool, "arguments": json.dumps(args)}}
        for index, (tool, args) in enumerate(((name, arguments), *extra))
    ])


def events(result, kind):
    return [row["payload"] for row in result.diagnosis_trace if row["kind"] == kind]


async def run_case(tmp_path, monkeypatch, provider, *, quotas=None, initial_scoping=None):
    sdk = openai.AsyncOpenAI

    def client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))

    async def no_delay(_):
        pass

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    monkeypatch.setattr(structured_openai, "sleep", no_delay)
    store = SQLiteDomainStore(tmp_path / "p01.db")
    app = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name=LAB, docker_endpoint=ENDPOINT, engine_id="eng-p4a1",
            docker_cli=str(_fake_docker(tmp_path, config=CONFIG)),
        ),
        domain_store=store, discovery_reads=0, allow_model_raw_output=True,
        initial_scoping=initial_scoping,
        host_policy=HostPolicy(
            readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE", "READ_DEVICE_CONFIG",
                                                          "READ_CLI"},
        ),
        model_factory=lambda trace: OpenAIStructuredModel(
            trace, api_key="fixture", base_url="https://fixture.invalid/v1", model="fixture",
        ),
        quotas={
            BudgetResource.LLM_CALL: 16, BudgetResource.NETWORK_READ: 6,
            BudgetResource.VERIFY_STEP: 4, BudgetResource.EVIDENCE_ACCESS: 12,
            BudgetResource.ARCHIVE_SCAN_BYTES: 50_000, BudgetResource.MODEL_RAW_BYTES: 50_000,
            **(quotas or {}),
        },
    )
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p01", scenario_id="scenario:p01", question="Does CE have the route?",
        requested_read_devices=("CE",),
    ))
    return result, store


@pytest.mark.parametrize("invalid", ["arguments", "multiple", "cropped"])
async def test_gda_completion_acknowledges_exact_material_before_tool_parsing(
    tmp_path, monkeypatch, invalid,
):
    if invalid == "cropped":
        compact = supervisor._compact_diagnosis_view

        def crop(pack, decision):
            pack = compact(pack, decision)
            pack.pop("evidence_access_feedback", None)
            return pack

        monkeypatch.setattr(supervisor, "_compact_diagnosis_view", crop)

    requests = []
    material = {}

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        requests.append(payload)
        pack = payload["context_pack"]
        match len(requests):
            case 1:
                return tools_reply("read_network", {"request": READ_ROUTE})
            case 2:
                [row] = pack["evidence_summary"]
                material.update(row)
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    row["observation_id"], PREFIX,
                )["request"]})
            case 3:
                if invalid == "cropped":
                    assert "evidence_access_feedback" not in pack
                else:
                    [window] = pack["evidence_access_feedback"]["windows"]
                    assert PREFIX in window["text"]
                    material["receipt"] = window["receipt_id"]
                extra = (("abstain", {"reason": "Second call"}),) if invalid == "multiple" else ()
                return tools_reply("update_hypotheses", {"hypotheses": []}, *extra)
            case 4:
                assert payload["admission_correction"]["detail"]
                assert "evidence_access_feedback" not in pack
                return tools_reply("update_hypotheses", {"hypotheses": [{
                    "ref": "H", "mechanism": "CE has a local route", "rationale": "Local route",
                    "supports": [{"meaning": "Observed on CE", "basis_ids": [material["evidence_id"]]}],
                }]})
            case 5:
                if invalid == "cropped":
                    assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
                return tools_reply("abstain", {"reason": "Controlled stop"})
        raise AssertionError(len(requests))

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
    assert len(requests) == 5
    corrections = events(result, "diagnosis_correction")
    assert corrections[0]["detail"][0]["stage"] == "MODEL_SCHEMA_VALIDATION"
    received = events(result, "evidence_window_delivered")
    if invalid == "cropped":
        assert not received
        assert not result.context_pack.epistemic_state.hypotheses
    else:
        [receipt] = received
        assert receipt["receipt_id"] == material["receipt"]
        assert receipt["invocation"] == "diagnosis:2"
        assert result.context_pack.epistemic_state.hypotheses[0].ref == "H"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1


@pytest.mark.parametrize("failure", ["timeout", "connection", "invalid_completion", "byte_budget", "invalidated"])
async def test_gda_unconfirmed_request_retries_under_budget_and_keeps_prior_delivery(
    tmp_path, monkeypatch, failure,
):
    turns = []
    failed = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        pack = payload["context_pack"]
        turns.append(payload)
        if len(turns) == 1:
            return tools_reply("read_network", {"request": READ_ROUTE})
        [row] = pack["evidence_summary"]

        def read(low, high):
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [row["observation_id"]],
                "stream": "stdout", "byte_range": [low, high],
            }})

        if len(turns) == 2:
            return read(0, 24)
        if len(turns) == 3:
            assert pack["evidence_access_feedback"]["windows"]
            return read(24, 48)
        feedback = pack["evidence_access_feedback"]
        if failure == "byte_budget" and len(turns) == 5:
            assert feedback["code"] == "MODEL_RAW_BYTES_EXHAUSTED"
            assert "windows" not in feedback
            return tools_reply("abstain", {"reason": "Retry raw budget exhausted"})
        [window] = feedback["windows"]
        failed.append(window["receipt_id"])
        if failure == "invalidated":
            store = SQLiteDomainStore(tmp_path / "p01.db")
            with store.transaction() as tx:
                tx.mark_evidence_invalid("case:p01", row["evidence_id"], "Controlled invalidation")
        if failure == "invalid_completion":
            return completion(choices=[])
        if failure == "connection":
            raise httpx.ConnectError("controlled loss", request=request)
        raise httpx.ReadTimeout("controlled loss", request=request)

    limit = 48 if failure == "byte_budget" else 1024
    result, store = await run_case(tmp_path, monkeypatch, provider, quotas={
        BudgetResource.LLM_CALL: 8, BudgetResource.MODEL_RAW_BYTES: limit,
    })
    expected = CaseStatus.ABSTAINED if failure == "byte_budget" else CaseStatus.FAILED
    assert result.status == expected, result.rendered_answer
    assert len(turns) == {"byte_budget": 5, "invalidated": 4}.get(failure, 7)
    assert len(set(failed)) == 1
    [receipt] = events(result, "evidence_window_delivered")
    assert receipt["receipt_id"] not in failed
    assert receipt["invocation"] == "diagnosis:2"
    retry = events(result, "evidence_feedback_redelivery")
    assert len(retry) == {"byte_budget": 1, "invalidated": 0}.get(failure, 3)
    if retry:
        assert retry[0]["raw_bytes"] == (0 if failure == "byte_budget" else 24)
    if failure == "invalidated":
        assert events(result, "diagnosis_stopped")[-1]["reason"] == "DIAGNOSIS_RETRY_CONTEXT_CHANGED"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("state,relation", [
    ("SUPPORTED", "SUPPORTS"), ("REFUTED", "REFUTES"), ("PROVISIONAL", "SUPPORTS"),
    ("UNDETERMINED", None), ("SUPPORTED", "unrelated"), ("SUPPORTED", "stale"),
    ("SUPPORTED", "report"),
])
async def test_native_open_to_rca_requires_independent_support(
    tmp_path, monkeypatch, state, relation,
):
    general = verifier = 0
    claim = None

    if relation == "report":
        compact = supervisor._compact_diagnosis_view

        def omit_graph(pack, decision):
            pack = compact(pack, decision)
            pack.pop("reasoning_graph", None)
            return pack

        monkeypatch.setattr(supervisor, "_compact_diagnosis_view", omit_graph)

    def provider(request):
        nonlocal general, verifier, claim
        wire = json.loads(request.content)
        payload = json.loads(wire["messages"][-1]["content"])
        if "tools" not in wire and not general:
            return completion(content=SCOPING)
        if "tools" not in wire:
            verifier += 1
            assert payload["investigation_mode"] == "OPEN"
            raw = next(row for row in payload["context"]["evidence_summary"]
                       if row["fact"].get("kind") == "raw_cli")
            if verifier == 1:
                return completion(content={"action": inspect_stdout(raw["observation_id"], "deny 5")})
            if verifier == 2:
                assert "deny 5" in payload["evidence_access_feedback"]["windows"][0]["text"]
                return completion(content={"action": {"kind": "INVALID"}})
            assert verifier == 3
            assert "schema_feedback" in payload and "evidence_access_feedback" not in payload
            assessment = {"assessment": state, "explanation": "Scoped CE configuration evaluation"}
            if relation:
                assessment["basis_refs"] = [raw["evidence_id"]]
                assessment["hypothesis_relations"] = [{
                    "hypothesis_ref": "other" if relation == "unrelated" else "H",
                    "relation": "SUPPORTS" if relation in {"unrelated", "stale", "report"} else relation,
                    "explanation": "Evaluate the assigned mechanism",
                }]
            return completion(content={"action": {
                "kind": "STOP", "reason": "Evaluation complete", "assessment": assessment,
            }})

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {"request": {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect BGP configuration",
            }})
        if relation == "stale" and general == 7:
            issue = payload["admission_feedback"]
            assert issue["code"] == "ASSESSMENT_STALE" and issue["invalid_refs"] == [claim]
            return tools_reply("abstain", {"reason": "Reassess with current configuration"})
        raw = next(row for row in pack["evidence_summary"] if row["fact"].get("kind") == "raw_cli")
        if general == 2:
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["observation_id"], "deny 5")["request"],
            })
        if general == 3:
            [window] = pack["evidence_access_feedback"]["windows"]
            return tools_reply("inspect_evidence", {"request": {
                "operation": "retain", "receipt_id": window["receipt_id"],
            }})
        if general == 4:
            return tools_reply("update_hypotheses", {"hypotheses": [
                {"ref": "H", "mechanism": "The import policy filters the prefix",
                 "rationale": "An inbound policy matches this prefix", "fault_targets": ["CE"]},
                {"ref": "other", "mechanism": "A different prefix is rejected",
                 "rationale": "Check another route", "fault_targets": ["CE"]},
            ]})
        if general == 5:
            return tools_reply("verify_open", {
                "hypothesis_refs": ["H", "other"], "question": "Which mechanism is supported?",
                "expected_decision_impact": "Qualify the independent conclusion.",
                "targets": [{"device": "CE"}],
            })
        if general == 6:
            report = payload["feedback"]
            assert report["agent_assessment"]["status"] == state
            assert report["status"] == "UNRESOLVED" and not report.get("findings")
            if relation:
                [claim] = report["agent_assessment"]["basis_assessment_refs"]
                if relation == "report":
                    assert "reasoning_graph" not in pack
                    assert claim in {row["assessment_id"] for row in report["accepted_assessments"]}
                else:
                    assert claim in {node["id"] for node in pack["reasoning_graph"]["nodes"]}
            if relation == "stale":
                with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", raw["evidence_id"], "Dependency superseded")
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "rationale": "Use the scoped material",
                "supports": [{"meaning": "The CE policy was observed", "basis_ids": [
                    claim if claim else raw["evidence_id"],
                ]}],
            }]})
        if general == 7:
            span = pack["retained_spans"][0]["span_id"]
            return tools_reply("conclude", {
                "selected_hypotheses": ["H"],
                "anchors": [{
                    "hypothesis_ref": "H", "kind": "CONFIGURATION", "device": "CE",
                    "localization": LOCALIZATION, "evidence_ref": raw["evidence_id"], "span_ref": span,
                    "contribution": "The incoming path is filtered before candidate selection",
                }],
                "causal_adequacy": {"rationale": "The inbound filter matches the route",
                                   "evidence_refs": [raw["evidence_id"]]},
                "explained_symptoms": ["s1"],
            })
        assert general == 8
        assert payload["admission_feedback"]["code"] == "RCA_INDEPENDENT_HVA_ASSESSMENT_REQUIRED"
        return tools_reply("abstain", {"reason": "Independent support for H is unavailable"})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert verifier == 3, result.diagnosis_trace[-10:]
    received = events(result, "evidence_window_delivered")
    assert sum(row["actor"].startswith("assignment:") for row in received) == 1
    if state != "SUPPORTED" or relation not in {"SUPPORTS", "report"}:
        assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
        assert not result.diagnosis_result
        assert events(result, "diagnosis_turn_rejected")[-1]["admission_issue"]["code"] == (
            "ASSESSMENT_STALE" if relation == "stale" else "RCA_INDEPENDENT_HVA_ASSESSMENT_REQUIRED"
        )
        return

    assert result.status == CaseStatus.COMPLETED, result.diagnosis_trace[-10:]
    diagnosis = result.diagnosis_result
    assert diagnosis.localization["H"] == LOCALIZATION
    binding = diagnosis.anchor_bindings["H"]
    assert binding.subject_key.startswith("cli:CE:")
    assert binding.operation == "READ_DEVICE_CONFIG"
    assert binding.config_path is None and binding.span is not None
    assert binding.version == diagnosis.evidence_versions[binding.evidence_id]
    handoff = load_handoff(store, result.case_id, allow_raw_output=True)
    [anchor] = handoff.context["diagnosis"]["configuration_anchors"]
    assert anchor["localization"] == LOCALIZATION
    assert anchor["source"] == binding.model_dump(mode="json")
    [item] = handoff.context["relevant_evidence"]
    assert "deny 5" in item["raw_window"]["text"]
    assert item["raw_window"]["start_byte"] == binding.span.start_byte
    assert item["observation_id"] == binding.observation_id


async def test_scoping_confirms_tool_echo_before_duplicate_tool_id_rejection(tmp_path, monkeypatch):
    scoping = 0
    receipt = None

    def provider(request):
        nonlocal scoping, receipt
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "Controlled end of GDA"})
        scoping += 1
        if scoping == 1:
            return tools_reply("read_network", READ_ROUTE)
        if scoping == 2:
            [feedback] = [json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"]
            [window] = feedback["evidence_access_feedback"]["windows"]
            assert PREFIX in window["text"]
            receipt = window["receipt_id"]
            calls = [
                {"id": "duplicate", "type": "function",
                 "function": {"name": "return_result", "arguments": "{}"}}
                for _ in range(2)
            ]
            return completion(calls=calls)
        assert scoping == 3
        assert all(msg.get("role") != "tool" or PREFIX not in msg["content"] for msg in messages)
        return tools_reply("return_result", {"unresolved": ["No further structural evidence"]})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider,
        initial_scoping=InitialScopingLimits(max_turns=4, max_no_progress=3),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert scoping == 3, result.rendered_answer
    [delivered] = [row for row in events(result, "evidence_window_delivered")
                   if row["actor"].startswith("diagnosis.scoping:")]
    assert delivered["receipt_id"] == receipt
    assert any(row["reason"]["code"] == "SCOPING_INVALID_MODEL_OUTPUT"
               for row in events(result, "scoping_turn")
               if row.get("status") == "REJECTED")
    assert any(row.get("invocation") == delivered["invocation"]
               for row in events(result, "llm_finished"))


@pytest.mark.parametrize("problem", ["NOT_DELIVERED", "NOT_FOUND", "STALE"])
async def test_gda_hva_and_rca_report_the_same_reference_problem(tmp_path, monkeypatch, problem):
    code = f"EVIDENCE_{problem}"
    general = verifier = 0
    raw_ref = route_ref = None

    def provider(request):
        nonlocal general, verifier, raw_ref, route_ref
        wire = json.loads(request.content)
        payload = json.loads(wire["messages"][-1]["content"])
        if "tools" not in wire and not general:
            return completion(content=SCOPING)
        if "tools" not in wire:
            verifier += 1
            if verifier == 1:
                return completion(content={"action": {"kind": "EVALUATE", "assessments": [{
                    "statement": "CE applies the policy", "assessment": "SUPPORTED",
                    "evidence_refs": [raw_ref], "explanation": "Check CE",
                }]}})
            return completion(content={"action": {"kind": "STOP", "reason": "No delivered raw text"}})

        general += 1
        if general == 1:
            return tools_reply("read_network", {"request": READ_ROUTE})
        rows = payload["context_pack"]["evidence_summary"]
        if general == 2:
            [route] = rows
            route_ref = route["evidence_id"]
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(route["observation_id"], PREFIX)["request"],
            })
        if general == 3:
            return tools_reply("read_network", {"request": {
                "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                "purpose": "Find the configuration",
            }})
        if general == 4:
            raw_ref = next(row["evidence_id"] for row in rows
                           if row.get("fact", {}).get("kind") == "raw_cli"
                           and row["evidence_id"] != route_ref)
            if problem == "NOT_FOUND":
                raw_ref = "ev:missing"
            elif problem == "STALE":
                with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", raw_ref, "Controlled invalidation")
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "mechanism": "Inbound route-map filters the route",
                "rationale": "Look at the applied policy", "fault_targets": ["CE"],
                "supports": [{"meaning": "Current route observation", "basis_ids": [route_ref]}],
            }]})
        if general == 5:
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "supports": [{"meaning": "Raw configuration", "basis_ids": [raw_ref]}],
            }]})
        if general == 6:
            issue = payload["admission_feedback"]
            assert issue["code"] == code
            assert issue["field_path"] == "hypotheses[0].supports[0].basis_ids"
            return tools_reply("verify_open", {
                "hypothesis_refs": ["H"], "question": "Is the policy applied?",
                "targets": [{"device": "CE"}],
            })
        if general == 7:
            return tools_reply("conclude", {
                "selected_hypotheses": ["H"],
                "anchors": [{"hypothesis_ref": "H", "kind": "CONFIGURATION", "device": "CE",
                             "localization": LOCALIZATION, "evidence_ref": raw_ref,
                             "contribution": "Filters the route"}],
                "causal_adequacy": {"rationale": "Current route observation", "evidence_refs": [route_ref]},
                "explained_symptoms": ["s1"],
            })
        assert general == 8
        issue = payload["admission_feedback"]
        assert issue["code"] == code
        assert issue["field_path"] == "action.anchors[0].evidence_ref"
        assert issue["invalid_refs"] == [raw_ref] and issue["next_step"]
        return tools_reply("abstain", {"reason": "Inspect raw configuration later"})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    [report] = events(result, "verification_report")
    [issue] = report["reference_issues"]
    assert issue["code"] == code
    assert issue["field"] == "action.assessments[0].evidence_refs"
    assert issue["invalid_refs"] == [raw_ref] and issue["reference_source"]
    assert len(events(result, "evidence_window_delivered")) == 1
