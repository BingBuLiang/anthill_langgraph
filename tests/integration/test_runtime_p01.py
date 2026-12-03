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


async def run_case(
    tmp_path, monkeypatch, provider, *, quotas=None, initial_scoping=None, config=CONFIG,
    extra_operations=(), bgp_summary=None, bgp_peer=None, base_url="https://fixture.invalid/v1",
    peer_view=None, peer_stderr="", first_action_batch=False, devices=("CE",),
):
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
            docker_cli=str(_fake_docker(tmp_path, config=config, bgp_summary=bgp_summary, bgp_peer=bgp_peer,
                                       peer_view=peer_view, peer_stderr=peer_stderr)),
        ),
        domain_store=store, discovery_reads=0, allow_model_raw_output=True,
        initial_scoping=initial_scoping,
        first_action_batch=first_action_batch,
        host_policy=HostPolicy(
            readable_devices=set(devices), allowed_operations={"READ_BGP_ROUTE", "READ_DEVICE_CONFIG",
                                                          "READ_CLI", *extra_operations},
        ),
        model_factory=lambda trace: OpenAIStructuredModel(
            trace, api_key="fixture", base_url=base_url, model="fixture",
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
        requested_read_devices=devices,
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
                return tools_reply("read_network", READ_ROUTE)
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
    assert corrections[0]["detail"][0]["stage"] == (
        "TOOL_PROTOCOL" if invalid == "multiple" else "TOOL_ARGUMENT_VALIDATION"
    )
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
        [source] = tx.observations(result.case_id)
        persisted = tx.diagnosis_events(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    persisted_receipts = [row["payload"] for row in persisted
                          if row["kind"] == "evidence_window_delivered"]
    assert persisted_receipts == received
    if invalid != "cropped":
        # The correction request carries the previously confirmed exact window.
        [carried] = requests[3]["previously_delivered_windows"]
        assert carried["receipt_id"] == material["receipt"]
        assert PREFIX in carried["text"]
        assert result.context_pack.epistemic_state.hypotheses[0].ref == "H"
        from anthill.contracts.context_pack import ContextEpochs

        restarted = VerificationCaseApplication(
            environment=LabEnvironment(lab_name=LAB, docker_endpoint=ENDPOINT,
                                       docker_cli="/unavailable-device-transport"),
            domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
        )
        recovered = await restarted.recover_diagnosis(
            result.case_id, current_epochs=ContextEpochs(
                config_epoch=source.payload["config_epoch"],
                state_epoch=source.payload["state_epoch"],
            ),
        )
        assert recovered["events"] == list(persisted)
        assert recovered["current_epistemic"]["metrics"]["device_reads"] == 0
        assert recovered["current_epistemic"]["metrics"]["llm_calls"] == 0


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
            return tools_reply("read_network", READ_ROUTE)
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
        assert wire["parallel_tool_calls"] is False
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert "response_format" not in wire
            assert {"inspect_evidence", "evaluate", "report"} <= {
                tool["function"]["name"] for tool in wire["tools"]
            }
            verifier += 1
            assert payload["investigation_mode"] == "OPEN"
            raw = next(row for row in payload["context"]["evidence_summary"]
                       if row["fact"].get("kind") == "raw_cli")
            if verifier == 1:
                return tools_reply("inspect_evidence", {"request": inspect_stdout(raw["observation_id"], "deny 5")["request"]})
            if verifier == 2:
                assert "deny 5" in payload["evidence_access_feedback"]["windows"][0]["text"]
                if relation == "unrelated":
                    return tools_reply(
                        "report", {"reason": "This reply must be rejected"},
                        ("read_network", {"request": READ_ROUTE}),
                    )
                return tools_reply("invalid_tool", {})
            assert verifier == 3
            assert "evidence_access_feedback" not in payload
            feedback = [msg for msg in wire["messages"] if msg["role"] == "tool"]
            if relation == "unrelated":
                assert [row["tool_call_id"] for row in feedback] == ["call-0", "call-1"]
                assert {json.loads(row["content"])["code"] for row in feedback} == {
                    "SINGLE_ACTION_REQUIRED",
                }
            else:
                [reply] = feedback
                assert reply["tool_call_id"] == "call-0"
                assert json.loads(reply["content"])["code"] == "TOOL_NOT_EXPOSED"
            assessment = {"assessment": state, "explanation": "Scoped CE configuration evaluation"}
            if relation:
                assessment["basis_refs"] = [raw["evidence_id"]]
                assessment["hypothesis_relations"] = [{
                    "hypothesis_ref": "other" if relation == "unrelated" else "H",
                    "relation": "SUPPORTS" if relation in {"unrelated", "stale", "report"} else relation,
                    "explanation": "Evaluate the assigned mechanism",
                }]
            return tools_reply("report", {"reason": "Evaluation complete", "assessments": [assessment]})

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect BGP configuration",
            })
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
                assert "update_hypotheses" in report["citation_guidance"]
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

    result, store = await run_case(
        tmp_path, monkeypatch, provider, base_url="https://api.openai.com/v1",
    )
    assert not events(result, "verification_read")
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
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert "response_format" not in wire
            assert {"inspect_evidence", "evaluate", "report"} <= {
                tool["function"]["name"] for tool in wire["tools"]
            }
            verifier += 1
            if verifier == 1:
                return tools_reply("evaluate", {"assessments": [{
                    "statement": "CE applies the policy", "assessment": "SUPPORTED",
                    "basis_refs": [raw_ref], "explanation": "Check CE",
                }]})
            return tools_reply("report", {"reason": "No delivered raw text"})

        general += 1
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        rows = payload["context_pack"]["evidence_summary"]
        if general == 2:
            [route] = rows
            route_ref = route["evidence_id"]
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(route["observation_id"], PREFIX)["request"],
            })
        if general == 3:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                "purpose": "Find the configuration",
            })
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


@pytest.mark.parametrize(("outside", "collect"), [(False, False), (False, True), (True, False)])
async def test_native_verification_discovers_structure_and_resumes(tmp_path, monkeypatch, outside, collect):
    gda = hva = scoping = 0
    device = "OTHER" if outside else "CE"
    basis = None

    def provider(request):
        nonlocal gda, hva, scoping, basis
        wire = json.loads(request.content)
        messages = wire["messages"]
        instructions = messages[0]["content"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if instructions.startswith("# Scoping Agent"):
            scoping += 1
            assert not outside
            assert "request_discovery" not in {tool["function"]["name"] for tool in wire["tools"]}
            if scoping == 1:
                return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
            [tool] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            if scoping == 2:
                assert tool["evidence_access_feedback"]["devices"] == ["CE"]
                if collect:
                    return tools_reply("read_network", {
                        "device": "CE", "operation": "READ_BGP_PEER_STATUS",
                        "scope": {"vrf": "default", "afi_safi": "ipv4"},
                        "purpose": "Look for BGP neighbor evidence relevant to the structure gap.",
                    })
            return tools_reply("return_result", {"unresolved": ["No applicable neighborhood report."]})
        if instructions.startswith("# Hypothesis Verification Agent"):
            hva += 1
            payload = json.loads(messages[-1]["content"])
            if hva == 1:
                return tools_reply("query_topology", {"mode": "GET_NEIGHBORS", "device": "CE"})
            if hva == 2:
                feedback = payload["evidence_access_feedback"]
                assert feedback["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
                assert not feedback["relations"]
                return tools_reply("request_discovery", {
                    "objective": "Check the structural neighborhood of the target.",
                    "known_objects": [{"object_type": "DEVICE", "identity": {"device": device}}],
                    "boundary_devices": [device], "structural_unknowns": ["Known adjacencies"],
                    "expected_result": "Determine which dependency remains unverified.",
                })
            [feedback] = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
            if collect and hva == 4:
                material = payload["evidence_access_feedback"]
                assert material["normalized_evidence"]["evidence_id"] == basis
                assert material["normalized_evidence"]["fact"]["peers"][0]["peer"] == "192.0.2.6"
                return tools_reply("evaluate", {"assessments": [{
                    "assessment": "PROVISIONAL",
                    "explanation": "The child observation identifies an established neighbor.",
                    "basis_refs": [basis],
                }]})
            if collect and hva == 5:
                assert feedback["status"] == "ADMITTED"
                return tools_reply("report", {"reason": "The neighbor was verified; its route dependency remains open."})
            if outside:
                assert feedback["status"] == "REJECTED"
                assert feedback["codes"] == ["DISCOVER_OUTSIDE_PARENT_SCOPE"]
            else:
                assert feedback["discovery_report"]["primitive"] == "REPORT"
                assert feedback["discovery_report"]["unresolved"] == ["No applicable neighborhood report."]
            if collect:
                assert feedback["discovery_report"]["relation_refs"]
                [record] = [row for row in payload["context"]["evidence_summary"]
                            if row["fact"].get("peers")]
                basis = record["evidence_id"]
                return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": basis}})
            return tools_reply("report", {"reason": "The requested structure remains uncertain."})
        gda += 1
        if gda == 1:
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "mechanism": "A local dependency is unavailable.",
                "rationale": "The device has no usable route.", "fault_targets": ["CE"],
            }]})
        if gda == 2:
            return tools_reply("verify_open", {
                "question": "Does CE depend on a neighboring device for the route?",
                "hypothesis_refs": ["H"], "targets": [
                    {"device": "CE", "vrf": "default", "afi_safi": "ipv4"} if collect else {"device": "CE"},
                ],
            })
        payload = json.loads(messages[-1]["content"])
        assert payload["feedback"]["agent_assessment"]["status"] == ("PROVISIONAL" if collect else None)
        return tools_reply("abstain", {"reason": "The independent investigation is unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        extra_operations=("READ_BGP_PEER_STATUS",) if collect else (),
        bgp_summary={
            "vrfName": "default", "totalPeers": 1, "displayedPeers": 1, "as": 65000,
            "routerId": "192.0.2.5",
            "peers": {"192.0.2.6": {"remoteAs": 65001, "state": "Established"}},
        },
    )
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (gda, hva, scoping) == (3, 3 + 2 * collect, 0 if outside else 2 + collect)
    started = events(result, "verification_started")
    with store.transaction(write=False) as tx:
        reports = tx.scoping_results(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.LLM_CALL] == 7 + scoping + 2 * collect
    if outside:
        assert not reports
    else:
        [report] = reports
        assert report.parent_assignment_ref == started[0]["assignment_ref"]
        assert report.budget_used == {
            "LLM_CALL": 2 + collect, "EVIDENCE_ACCESS": 1,
            **({"NETWORK_READ": 1} if collect else {}),
        }
    assert len(events(result, "topology_delivered")) == (1 if outside else 2)
    assert len(events(result, "scoping_read")) == int(collect)
    assert budget.used.get(BudgetResource.NETWORK_READ, 0) == int(collect)


@pytest.mark.parametrize("disposition", ["deny", "permit"])
async def test_t6_native_gda_revises_from_material_counterfactual(tmp_path, monkeypatch, disposition):
    general = verifier = 0
    hypothesis = {"ref": "H", "mechanism": "CE rejects the target prefix under FROM-ISP.",
                  "rationale": "The reported symptom is consistent with import filtering."}
    needle = f"route-map FROM-ISP {disposition} 5"
    expected = "SUPPORTED" if disposition == "deny" else "REFUTED"

    def provider(request):
        nonlocal general, verifier
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if "tools" not in wire:
            return completion(content=SCOPING)
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            if verifier == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Inspect the applicable import rule.",
                })
            if verifier == 2:
                source = next(row for row in payload["context"]["evidence_summary"]
                              if row.get("fact", {}).get("kind") == "raw_cli")
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    source["observation_id"], "route-map FROM-ISP",
                )["request"]})
            if verifier == 3:
                window = next(row for row in payload["evidence_access_feedback"]["windows"]
                              if needle in row["text"])
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "retain", "receipt_id": window["receipt_id"],
                }})
            ref = payload["evidence_access_feedback"]["span"]["span_id"]
            relation = "SUPPORTS" if expected == "SUPPORTED" else "REFUTES"
            statement = f"The matched sequence is configured to {disposition} the prefix."
            return tools_reply("report", {"reason": "The matched configured action answers the request.",
                "assessments": [{"assessment": expected, "explanation": statement, "basis_refs": [ref],
                    "basis_relations": [{"source_ref": ref, "relation": relation, "explanation": statement}],
                    "hypothesis_relations": [{"hypothesis_ref": "H", "relation": relation,
                                               "explanation": statement}]}]})
        general += 1
        if general == 1:
            return tools_reply("update_hypotheses", {"hypotheses": [hypothesis]})
        if general == 2:
            return tools_reply("verify_open", {
                "question": "Does the configured FROM-ISP rule reject the target prefix?",
                "targets": [{"device": "CE"}], "hypothesis_refs": ["H"],
                "expected_decision_impact": "Choose between import filtering and an upstream cause.",
            })
        if general == 3:
            report = payload["feedback"]
            assert report["agent_assessment"]["status"] == expected
            [assessment] = report["accepted_assessments"]
            assert needle not in json.dumps(report)
            label = "supports" if expected == "SUPPORTED" else "conflicts"
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "evidence_assessment": expected,
                label: [{"meaning": "Independent configured rule assessment.",
                         "basis_ids": [assessment["assessment_id"]]}],
            }]})
        return tools_reply("abstain", {"reason": (
            "Investigate operational application of the import rule." if expected == "SUPPORTED"
            else "Investigate upstream route advertisement."
        )})

    config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
    result, _ = await run_case(tmp_path, monkeypatch, provider, config=config)
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert (general, verifier) == (4, 4), result.diagnosis_trace[-8:]
    [row] = result.context_pack.epistemic_state.hypotheses
    assert row.evidence_assessment == expected
    basis = row.supports if expected == "SUPPORTED" else row.conflicts
    [report] = events(result, "verification_report")
    assert basis[0].basis_ids[0] == report["agent_assessment"]["basis_assessment_refs"][0]
    assert len(events(result, "verification_report_delivered")) == 1
    assert ("operational application" if expected == "SUPPORTED" else "upstream route") in events(result, "diagnosis_stopped")[-1]["reason"]


async def test_gda_discovers_and_queries_sourced_structural_candidate(tmp_path, monkeypatch):
    general = scoping = 0
    candidate_type = "IMPORT_POLICY_NEIGHBOR_LEAD"
    received = []

    def provider(request):
        nonlocal general, scoping
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if "tools" not in wire:
            return completion(content=SCOPING)
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping += 1
            if scoping == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Identify configured neighbor bindings.",
                })
            [tool] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            feedback = tool["evidence_access_feedback"]
            if scoping == 2:
                window = next(row for row in feedback["windows"] if "neighbor" in row["text"])
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "retain", "receipt_id": window["receipt_id"],
                }})
            span = feedback["span"]["span_id"]
            return tools_reply("return_result", {
                "unresolved": ["Operational binding verification remains open."],
                "candidates": [{
                    "source_object": {"object_type": "DEVICE", "identity": {"device": "CE"}},
                    "target_object": {"object_type": "BGP_PEER", "identity": {
                        "device": "CE", "peer": "192.0.2.6",
                    }},
                    "relation_type": candidate_type,
                    "interpretation": "A neighbor declaration is present in the BGP configuration.",
                    "conditions": ["Check the operational binding separately."],
                    "span_refs": [span],
                }],
            })
        general += 1
        if general in {1, 3}:
            return tools_reply("query_topology", {"mode": "GET_RELATIONS", "relation_type": candidate_type})
        feedback = payload["context_pack"]["evidence_access_feedback"]
        if general == 2:
            assert feedback["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
            return tools_reply("delegate_scoping", {"goal": {
                "objective": "Find the configured BGP neighbor on CE.",
                "known_objects": [{"object_type": "DEVICE", "identity": {"device": "CE"}}],
                "structural_unknowns": ["The configured BGP neighbor is unknown."],
                "boundary_devices": ["CE"], "expected_result": "Report the configured neighbor and source.",
            }})
        received.append(feedback)
        [relation] = feedback["relations"]
        [source] = relation["sources"]
        assert source["origin"] == "AGENT_PROPOSED"
        assert source["applicability"] == "CURRENT"
        assert source["disposition"] == "UNVERIFIED"
        assert source["record_ref"].startswith("candidate:")
        assert source["span_refs"]
        return tools_reply("abstain", {"reason": "The recorded candidate is a structural lead."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status == CaseStatus.ABSTAINED, json.dumps(received) if received else result.diagnosis_trace[-11:]
    assert (general, scoping) == (4, 3), result.diagnosis_trace[-11:]
    assert len(events(result, "topology_delivered")) == 2
    [report] = events(result, "scoping_result")
    assert report["primitive"] == "REPORT" and report["task_type"] == "DISCOVER"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("already_collected, operation", [
    (False, "config"), (True, "config"), (False, "peer"), (False, "route"),
])
async def test_narrow_assignment_reads_committed_bgp_material_before_report(
    tmp_path, monkeypatch, already_collected, operation,
):
    """Exercise the archive admission used by a targeted HVA after a real tool read."""
    gda = hva = 0
    read = {"device": "CE", "operation": "READ_DEVICE_CONFIG",
            "args": {"section": "bgp"}, "purpose": "Inspect attached routing policy"}
    target = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "prefix": PREFIX}
    expect = "deny 5"
    if operation == "peer":
        read = {"device": "CE", "operation": "READ_BGP_PEER", "args": {"peer": "192.0.2.6"},
                "scope": {"vrf": "default", "afi_safi": "ipv4"}, "purpose": "Check the live neighbor"}
        target["peer"] = "192.0.2.6"
        expect = "Established"
    elif operation == "route":
        read = READ_ROUTE
        target["table"] = "loc_rib"
        expect = PREFIX
    else:
        target["policy_name"] = "FROM-ISP"
    observed = {}

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1 and not already_collected:
                return tools_reply("read_network", read)
            phase = hva if not already_collected else hva + 1
            if phase == 2:
                [row] = [row for row in payload["context"]["evidence_summary"]
                         if row["fact"].get("kind") == "raw_cli"]
                observed.update(row)
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "inspect", "ref": row["evidence_id"],
                }})
            if phase == 3:
                feedback = payload["evidence_access_feedback"]
                observed["access_status"] = feedback["status"]
                observed["access_code"] = feedback.get("code")
                if feedback["status"] != "OK":
                    return tools_reply("report", {"reason": "The archive is unavailable."})
                assert expect in feedback["windows"][0]["text"]
                return tools_reply("evaluate", {"assessments": [{
                    "assessment": "PROVISIONAL", "explanation": "The material establishes one necessary condition.",
                    "basis_refs": [observed["evidence_id"]],
                }]})
            return tools_reply("report", {"reason": "The relevant configuration was evaluated."})
        gda += 1
        if gda == 1 and already_collected:
            return tools_reply("read_network", read)
        phase = gda - int(already_collected)
        if phase == 1:
            return tools_reply("update_hypotheses", {"hypotheses": [{
                "ref": "H", "mechanism": "An attached filter affects the local route",
                "rationale": "Check the policy attached to the session", "fault_targets": ["CE"],
            }]})
        if phase == 2:
            return tools_reply("verify_open", {
                "hypothesis_refs": ["H"], "question": "Does the import filter deny the route?",
                "targets": [target],
            })
        observed["report"] = payload["feedback"]
        return tools_reply("abstain", {"reason": "Controlled stop after verification."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, extra_operations=("READ_BGP_PEER",) if operation == "peer" else (),
        bgp_peer={"192.0.2.6": {
            "bgpState": "Established", "addressFamilyInfo": {"ipv4Unicast": {}},
        }},
    )
    committed = events(result, "verification_read_admitted")
    assert len(committed) == int(not already_collected), result.diagnosis_trace[-15:]
    assert observed["access_status"] == "OK", observed.get("access_code")
    with store.transaction(write=False) as tx:
        [row] = tx.observations(result.case_id)
    assert row.observation_id == observed["observation_id"]
    [assignment] = events(result, "verification_started")
    assert (row.task_ref == assignment["assignment_ref"]) is not already_collected
    assert any(event["actor"] == assignment["assignment_ref"] and event["observation_id"] == row.observation_id
               for event in events(result, "evidence_window_delivered"))
    [assessment] = observed["report"]["accepted_assessments"]
    assert assessment["proposal"]["assessment"] == "PROVISIONAL"


@pytest.mark.parametrize("evict", [False, True])
async def test_gda_sdk_working_set_keeps_same_device_windows_and_cites_them(
    tmp_path, monkeypatch, evict,
):
    from hashlib import sha256

    wires = []
    sources = {}
    config = CONFIG + ("! sample configuration line\n" * 132)

    def inspect(observation, end):
        return tools_reply("inspect_evidence", {"request": {
            "operation": "read", "observation_ids": [observation], "stream": "stdout",
            "byte_range": [0, end],
        }})

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        wires.append(wire)
        payload = json.loads(wire["messages"][-1]["content"])
        rows = payload["context_pack"]["evidence_summary"]
        match len(wires):
            case 1:
                return tools_reply("read_network", READ_ROUTE)
            case 2:
                [sources["route"]] = rows
                return inspect(sources["route"]["observation_id"], 24)
            case 3:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Compare current configuration with local route evidence",
                })
            case 4:
                sources["configuration"] = next(
                    row for row in rows if row["observation_id"] != sources["route"]["observation_id"]
                )
                return inspect(sources["configuration"]["observation_id"], 2832)
            case 5:
                if evict:
                    from anthill.case import evidence_access
                    monkeypatch.setattr(evidence_access, "MODEL_RAW_TURN_BYTES", 24)
                return tools_reply("update_hypotheses", {"hypotheses": [{
                    "ref": "H", "mechanism": "Local routing and configuration may be related",
                    "rationale": "Compare the current routing and configuration observations",
                    "supports": [{"meaning": "Local configuration is available",
                                  "basis_ids": [sources["configuration"]["evidence_id"]]}],
                }]})
            case 6:
                return tools_reply("abstain", {"reason": "The alternative has not been verified."})
        raise AssertionError(f"unexpected request {len(wires)}")

    result, store = await run_case(tmp_path, monkeypatch, provider, config=config)
    with store.transaction(write=False) as tx:
        current = tx.get(result.case_id)
        observations = {row.observation_id: row for row in tx.observations(result.case_id)}
        _, budget = tx.budget(result.case_id, "VERIFICATION")

    projected = []
    sent_ranges = []
    for wire in wires:
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        feedback = payload["context_pack"].get("evidence_access_feedback", {})
        windows = [*feedback.get("windows", []), *payload.get("previously_delivered_windows", [])]
        projected.append([])
        sent_ranges.append([])
        for window in windows:
            coordinates = (window["observation_id"], window["start_byte"], window["end_byte"])
            assert coordinates not in sent_ranges[-1]
            sent_ranges[-1].append(coordinates)
            row = observations[window["observation_id"]]
            archived = store.read_raw_output(current, row.observation_id, window["stream"],
                                             byte_range=coordinates[1:]).data
            digest = sha256(archived).hexdigest()
            assert archived == window["text"].encode()
            assert window.get("slice_digest", digest) == digest
            assert sum(message["content"].count(window["text"]) for message in messages[:-1]
                       if isinstance(message.get("content"), str)) == 0
            projected[-1].append({
                "source": "E1" if row.observation_id == sources["route"]["observation_id"] else "E2",
                "range": list(coordinates[1:]), "digest": digest,
            })
        assert [msg["tool_call_id"] for msg in messages if msg["role"] == "tool"] == [
            call["id"] for msg in messages if msg["role"] == "assistant" for call in msg["tool_calls"]
        ]
    (tmp_path / "projection.json").write_text(json.dumps(projected))

    assert [[row["source"] for row in turn] for turn in projected] == [
        [], [], ["E1"], ["E1"], ["E2", "E1"], ["E1"] if evict else ["E2", "E1"],
    ]
    expected_bytes = [0, 0, 24, 24, 2856, 24 if evict else 2856]
    assert [event["input_component_bytes"]["model_raw_bytes"]
            for event in events(result, "llm_started")
            if event["role"] == "diagnosis.general"] == expected_bytes
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == sum(expected_bytes)
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 2
    assert budget.used[BudgetResource.NETWORK_READ] == 2
    delivered = events(result, "evidence_window_delivered")
    assert [row["new_coverage_bytes"] for row in delivered] == [24, 2832]
    assert [row["slice_digest"] for row in delivered] == [projected[2][0]["digest"],
                                                         projected[4][0]["digest"]]
    assert all(not row["new_coverage"] for row in events(result, "evidence_windows_carried"))
    assert result.status is CaseStatus.ABSTAINED
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.ref == "H"
    assert hypothesis.supports[0].basis_ids == (sources["configuration"]["evidence_id"],)
    assert not hypothesis.unavailable_assessment_basis


async def test_gda_sdk_handoff_earns_its_own_receipt(tmp_path, monkeypatch):
    scoping = 0
    sent = []

    def provider(request):
        nonlocal scoping
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping += 1
            if scoping == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Collect the current local configuration",
                })
            tool = next(row for row in messages if row["role"] == "tool")
            feedback = json.loads(tool["content"])["evidence_access_feedback"]
            [window] = feedback["windows"]
            sent.append(window)
            return tools_reply("return_result", {"observation_refs": [window["observation_id"]]})
        [window] = payload["previously_delivered_windows"]
        sent.append(window)
        return tools_reply("abstain", {"reason": "Configuration alone leaves the fault unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, initial_scoping=InitialScopingLimits(),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    scoping_window, handoff_window = sent
    assert handoff_window["projection_source"] == "HANDOFF"
    assert handoff_window["text"] == scoping_window["text"]
    assert handoff_window["receipt_id"] != scoping_window["receipt_id"]
    deliveries = events(result, "evidence_window_delivered")
    assert {row["receipt_id"] for row in deliveries} == {
        scoping_window["receipt_id"], handoff_window["receipt_id"],
    }
    assert {row["actor"].split(":")[0] for row in deliveries} == {"diagnosis.scoping", "diagnosis.general"}
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 1
    assert budget.used[BudgetResource.NETWORK_READ] == 1


@pytest.mark.parametrize("interrupt", ["retry", "cancel", "input_limit"])
async def test_gda_sdk_working_set_charges_each_dispatch_and_only_confirms_envelope(
    tmp_path, monkeypatch, interrupt,
):
    from asyncio import CancelledError

    gda_requests = []
    retries = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        gda_requests.append(payload)
        if len(gda_requests) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda_requests) == 2:
            [row] = payload["context_pack"]["evidence_summary"]
            if interrupt == "input_limit":
                monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 1)
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [row["observation_id"]],
                "stream": "stdout", "byte_range": [0, 24],
            }})
        if len(gda_requests) in {3, 4}:
            [window] = payload["context_pack"]["evidence_access_feedback"]["windows"]
            retries.append(window["receipt_id"])
            if interrupt == "cancel":
                raise CancelledError
            if len(gda_requests) == 3:
                return httpx.Response(503, json={"error": "controlled provider failure"})
            return tools_reply("update_hypotheses", {"hypotheses": []})
        [window] = payload["previously_delivered_windows"]
        assert window["receipt_id"] == retries[0]
        return tools_reply("abstain", {"reason": "Controlled termination."})

    if interrupt == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider)
    else:
        result, _ = await run_case(tmp_path, monkeypatch, provider)
        assert result.status is (CaseStatus.ABSTAINED if interrupt == "retry" else CaseStatus.FAILED)

    with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events("case:p01")
        _, budget = tx.budget("case:p01", "VERIFICATION")
    dispatched = [row["payload"] for row in events if row["kind"] == "evidence_working_set_dispatched"]
    delivered = [row["payload"] for row in events if row["kind"] == "evidence_window_delivered"]
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == sum(row["raw_bytes"] for row in dispatched)
    if interrupt == "retry":
        assert len(set(retries)) == 1
        assert [row["invocation"] for row in dispatched] == ["diagnosis:2", "diagnosis:2:retry:1", "diagnosis:3"]
        assert [row["invocation"] for row in delivered] == ["diagnosis:2:retry:1"]
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 72
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 1
    elif interrupt == "cancel":
        assert [row["invocation"] for row in dispatched] == ["diagnosis:2"]
        assert not delivered
    else:
        assert len(gda_requests) == 2
        assert not dispatched and not delivered


async def test_gda_sdk_reprojection_and_repeat_do_not_reset_no_progress(tmp_path, monkeypatch):
    calls = 0
    route = None

    def provider(request):
        nonlocal calls, route
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        calls += 1
        if calls == 1:
            return tools_reply("read_network", READ_ROUTE)
        if calls == 2:
            [route] = payload["context_pack"]["evidence_summary"]
        if payload["required_stop"] == "NO_PROGRESS":
            return tools_reply("abstain", {"reason": "The same bytes were already confirmed."})
        return tools_reply("inspect_evidence", {"request": {
            "operation": "read", "observation_ids": [route["observation_id"]],
            "stream": "stdout", "byte_range": [0, 24],
        }})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert calls == 6
    assert events(result, "diagnosis_stopped")[-1]["stop_code"] == "NO_PROGRESS"
    assert [row["new_coverage_bytes"] for row in events(result, "evidence_window_delivered")] == [24, 0, 0, 0]
    assert len(events(result, "evidence_access")) == 4
    assert len(events(result, "evidence_windows_carried")) == 0  # active exact windows won deduplication
    raw_sends = events(result, "evidence_working_set_dispatched")
    assert [row["raw_bytes"] for row in raw_sends] == [24, 24, 24, 24]
