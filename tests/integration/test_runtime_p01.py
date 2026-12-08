"""P01 regressions through the production Case, OpenAI SDK, and SQLite."""

import json
from dataclasses import replace
from hashlib import sha256
from sqlite3 import OperationalError

import httpx
import openai
from native_tool_fixture import primitive_call
import pytest
from test_p4_a_1_vertical_slices import BGP_ROUTE_OUT, ENDPOINT, LAB, _fake_docker, inspect_stdout

from gda_fixtures import material_index, verifier_evidence_feedback, sdk_feedback

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.dynamic_scoping import DELEGATED_SCOPING_LIMITS, ScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.infrastructure.agent_backends import structured_openai
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.environment import LabEnvironment

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

PREFIX = "10.10.10.0/24"
ROUTE_SCOPE = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}
READ_ROUTE = {
    "device": "CE", "operation": "READ_BGP_ROUTE", "scope": ROUTE_SCOPE,
    "args": {"prefix": PREFIX}, "purpose": "Check local routing state",
}
SCOPING = {
    "goal": {"symptoms": [{"symptom_id": "s1", "description": "Check the local route",
                           "object_hints": ["CE"]}]},
    "seed_hints": ["CE"],
}
CONFIG = (
    "router bgp 65000\n neighbor 192.0.2.6 route-map FROM-ISP in\n"
    "ip prefix-list P permit 10.10.10.0/24\n"
    "route-map FROM-ISP deny 5\n match ip address prefix-list P\n"
    "route-map FROM-ISP permit 10\n"
)
LOCALIZATION = "CE BGP neighbor 192.0.2.6 inbound FROM-ISP, deny sequence 5 matching P"
FIXTURE_QUOTAS = {
    BudgetResource.LLM_CALL: 16, BudgetResource.NETWORK_READ: 6,
    BudgetResource.EVIDENCE_ACCESS: 12,
    BudgetResource.ARCHIVE_SCAN_BYTES: 50_000, BudgetResource.MODEL_RAW_BYTES: 50_000,
}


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
        for index, (tool, args) in enumerate(primitive_call(tool, args) for tool, args in ((name, arguments), *extra))
    ])


def events(result, kind):
    return [row["payload"] for row in result.diagnosis_trace if row["kind"] == kind]


async def run_case(
    tmp_path, monkeypatch, provider=None, *, model_factory=None, quotas=None,
    scoping_limits=None, config=CONFIG,
    extra_operations=(), bgp_summary=None, bgp_peer=None, base_url="https://fixture.invalid/v1",
    peer_view=None, peer_stderr="", first_action_batch=False, devices=("CE",), operations=None,
    bgp_route=BGP_ROUTE_OUT, excluded_fault_targets=(), question="Does CE have the route?",
    scoping_only=False, delegated_scoping_limits=DELEGATED_SCOPING_LIMITS, case_id="case:p01",
    sdk_request_hooks=(), verification_protection=None,
):
    if (provider is None) == (model_factory is None):
        raise ValueError("Provide either a mock provider or a model factory")
    if provider is not None:
        sdk = openai.AsyncOpenAI

        def client(**kwargs):
            return sdk(
                **kwargs, http_client=httpx.AsyncClient(
                    transport=httpx.MockTransport(provider),
                    event_hooks={"request": list(sdk_request_hooks)},
                ),
            )

        async def no_delay(_):
            pass

        monkeypatch.setattr(openai, "AsyncOpenAI", client)
        monkeypatch.setattr(structured_openai, "sleep", no_delay)

        def model_factory(trace):
            return OpenAIStructuredModel(
                trace, api_key="fixture", base_url=base_url, model="fixture",
            )
    store = SQLiteDomainStore(tmp_path / "p01.db")
    app = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name=LAB, docker_endpoint=ENDPOINT, engine_id="eng-p4a1",
            docker_cli=str(_fake_docker(tmp_path, config=config, bgp_summary=bgp_summary, bgp_peer=bgp_peer,
                                       peer_view=peer_view, peer_stderr=peer_stderr,
                                       bgp_route=bgp_route)),
        ),
        domain_store=store, allow_model_raw_output=True,
        scoping_limits=scoping_limits or ScopingLimits(max_calls=0, case_reserve=()),
        delegated_scoping_limits=delegated_scoping_limits,
        first_action_batch=first_action_batch, scoping_only=scoping_only,
        host_policy=HostPolicy(
            readable_devices=set(devices), allowed_operations=(
                {"READ_BGP_ROUTE", "READ_DEVICE_CONFIG", "READ_CLI", *extra_operations}
                if operations is None else operations
            ),
            allowed_config_sections=frozenset({"bgp"}),
        ),
        model_factory=model_factory, quotas={**FIXTURE_QUOTAS, **(quotas or {})},
        verification_protection=verification_protection,
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:p01", question=question,
        requested_read_devices=devices, excluded_fault_targets=excluded_fault_targets,
    ))
    return result, store


@pytest.mark.parametrize("invalid", ["arguments", "multiple", "cropped"])
async def test_gda_completion_acknowledges_exact_material_before_tool_parsing(
    tmp_path, monkeypatch, invalid,
):
    if invalid == "cropped":
        project = DiagnosisContextProjector.model_input

        def crop(self, context):
            pack = project(self, context)
            pack.pop("evidence_access_feedback", None)
            return pack

        monkeypatch.setattr(DiagnosisContextProjector, "model_input", crop)

    requests = []
    bodies = []
    material = {}

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        requests.append(payload)
        bodies.append(sha256(request.content).hexdigest())
        pack = payload["context_pack"]
        match len(requests):
            case 1:
                return tools_reply("read_network", READ_ROUTE)
            case 2:
                [row] = material_index(pack)
                material.update(row)
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    row["observation_id"], PREFIX,
                )["request"]})
            case 3:
                if invalid == "cropped":
                    assert "evidence_access_feedback" not in pack
                else:
                    [window] = payload["evidence_working_set"]
                    assert PREFIX in window["text"]
                    material["receipt"] = window["receipt_id"]
                extra = (("abstain", {"reason": "Second call"}),) if invalid == "multiple" else ()
                return tools_reply("propose_hypotheses", {"hypotheses": []}, *extra)
            case 4:
                assert payload["admission_correction"]["detail"]
                assert "evidence_access_feedback" not in pack
                return tools_reply("propose_hypotheses", {"hypotheses": [{
                    "ref": "local:H", "mechanism": "CE has a local route", "rationale": "Local route",
                    "basis_refs": [
                        material["evidence_id"] if invalid == "cropped" else "receipt:" + material["receipt"],
                    ],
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
        [attempt] = [row for row in events(result, "model_response_acknowledged")
                     if row["invocation"] == receipt["invocation"]]
        assert attempt["actor"] == receipt["actor"]
        assert attempt["sdk_body_sha256"] == bodies[2]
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
        [carried] = requests[3]["evidence_working_set"]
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


@pytest.mark.parametrize("failure", [
    "timeout", "connection", "invalid_completion", "byte_budget", "invalidated", "shrunk",
])
async def test_gda_unconfirmed_request_retries_under_budget_and_keeps_prior_delivery(
    tmp_path, monkeypatch, failure,
):
    turns = []
    failed = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        pack = payload["context_pack"]
        turns.append(payload)
        if len(turns) == 1:
            return tools_reply("read_network", READ_ROUTE)
        [row] = material_index(pack)

        def read(low, high):
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [row["observation_id"]],
                "stream": "stdout", "byte_range": [low, high],
            }})

        if len(turns) == 2:
            return read(0, 24)
        if len(turns) == 3:
            assert payload["evidence_working_set"]
            return read(24, 48)
        feedback = pack["evidence_access_feedback"]
        if failure == "byte_budget" and len(turns) == 5:
            assert feedback["code"] == "MODEL_RAW_BYTES_EXHAUSTED"
            assert "windows" not in feedback
            return tools_reply("abstain", {"reason": "Retry raw budget exhausted"})
        if failure == "shrunk" and len(turns) == 5:
            assert [(row["start_byte"], row["end_byte"])
                    for row in payload["evidence_working_set"]] == [(24, 48)]
            return tools_reply("abstain", {"reason": "Received the remaining requested range."})
        window = next(row for row in payload["evidence_working_set"] if row["start_byte"] == 24)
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

    limit = {"byte_budget": 48, "shrunk": 96}.get(failure, 1024)
    result, store = await run_case(tmp_path, monkeypatch, provider, quotas={
        BudgetResource.LLM_CALL: 10, BudgetResource.MODEL_RAW_BYTES: limit,
    })
    expected = CaseStatus.ABSTAINED if failure in {"byte_budget", "shrunk"} else CaseStatus.FAILED
    assert result.status == expected, result.rendered_answer
    assert len(turns) == {"byte_budget": 5, "invalidated": 4, "shrunk": 5}.get(failure, 7)
    assert len(set(failed)) == 1
    receipt, *later = events(result, "evidence_window_delivered")
    assert receipt["receipt_id"] not in failed
    assert receipt["invocation"] == "diagnosis:2"
    retry = [row for row in events(result, "evidence_working_set_dispatched") if ":retry:" in row["invocation"]]
    assert len(retry) == {"byte_budget": 0, "invalidated": 0, "shrunk": 1}.get(failure, 3)
    if failure == "shrunk":
        [confirmed] = later
        assert confirmed["invocation"] == retry[0]["invocation"]
        assert confirmed["new_coverage_bytes"] == retry[0]["raw_bytes"] == 24
        assert (confirmed["start_byte"], confirmed["end_byte"]) == (24, 48)
    else:
        assert not later
    if retry and failure != "shrunk":
        assert retry[0]["raw_bytes"] == 48
    if failure == "invalidated":
        assert events(result, "diagnosis_stopped")[-1]["reason"] == "DIAGNOSIS_RETRY_CONTEXT_CHANGED"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("state,relation", [
    ("SUPPORTED", "SUPPORTS"), ("REFUTED", "REFUTES"), ("PROVISIONAL", "SUPPORTS"),
    ("UNDETERMINED", None), ("SUPPORTED", "unrelated"), ("SUPPORTED", "stale"),
    ("SUPPORTED", "report"), ("SUPPORTED", "mixed"), ("SUPPORTED", "mixed_raw_zero"),
])
async def test_native_open_to_rca_requires_independent_support(
    tmp_path, monkeypatch, state, relation,
):
    general = verifier = 0
    gda_anchor = gda_receipt = None
    report_ref = None
    basis = None
    wire_requests = []
    mixed = relation in {"mixed", "mixed_raw_zero"}
    if relation == "mixed_raw_zero":
        from anthill.case.orchestration.turn_admission import TurnAdmissionService

        prepare = TurnAdmissionService.prepare_general_evidence

        def exhaust_raw(service, payload, invocation, fits, tool_results=None):
            if invocation == "diagnosis:5":
                budget = service.session.budget
                resource = BudgetResource.MODEL_RAW_BYTES
                amount = budget.available(resource)
                if amount:
                    quota = {resource: amount}
                    budget.reserve("fixture:raw-exhaustion", quota)
                    budget.commit("fixture:raw-exhaustion", quota)
            return prepare(service, payload, invocation, fits, tool_results)

        monkeypatch.setattr(TurnAdmissionService, "prepare_general_evidence", exhaust_raw)


    if relation == "report":
        project = DiagnosisContextProjector.model_input

        def omit_graph(self, context):
            pack = project(self, context)
            pack.pop("cognition_graph", None)
            return pack

        monkeypatch.setattr(DiagnosisContextProjector, "model_input", omit_graph)

    def provider(request):
        nonlocal general, verifier, gda_anchor, gda_receipt, report_ref, basis
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if "tools" not in wire and not general:
            return completion(content=SCOPING)
        wire_requests.append({"request": wire, "request_bytes": len(request.content)})
        if not mixed and not wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert wire["parallel_tool_calls"] is False
        else:
            assert "parallel_tool_calls" not in wire
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert "response_format" not in wire
            assert {"claim", "relate", "report"} <= {
                tool["function"]["name"] for tool in wire["tools"]
            }
            verifier += 1
            assert payload["goal"]["verification_scope"] in {"FULL_MECHANISM", "PREMISE_ONLY"}
            raw = next(row for row in payload["context"]["evidence_catalog"]
                       if row["content_kind"] == "RAW_CAPTURE")
            if verifier == 1:
                return tools_reply("inspect_evidence", {"request": inspect_stdout(raw["observation_id"], "deny 5")["request"]})
            if verifier == 2:
                window = next(item for item in payload["evidence_working_set"] if "deny 5" in item["text"])
                basis = "receipt:" + window["receipt_id"]
                if relation == "unrelated":
                    return tools_reply(
                        "report", {"status": None, "rationale": "This reply must be rejected"},
                        ("read_network", READ_ROUTE),
                    )
                return tools_reply("invalid_tool", {})
            assert verifier == 3
            assert "evidence_access_feedback" not in payload
            feedback = sdk_feedback(wire["messages"])
            if relation == "unrelated":
                assert list(feedback) == ["call-0", "call-1"]
                assert {row["code"] for row in feedback.values()} == {
                    "INVALID_VERIFICATION_BATCH",
                }
            else:
                [(call_id, reply)] = feedback.items()
                assert call_id == "call-0"
                assert reply["code"] == "TOOL_NOT_EXPOSED"
            return tools_reply("report", {
                "status": state, "rationale": "Scoped CE configuration evaluation",
                "basis_refs": [basis] if relation else [],
            })

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect BGP configuration",
            })
        if relation == "stale" and general == 8:
            assert payload["admission_feedback"]["code"] == "REASONING_CONTEXT_CHANGED"
            return tools_reply("abstain", {"reason": "Reassess the invalidated configuration."})
        raw = next(row for row in pack["evidence_catalog"] if row["content_kind"] == "RAW_CAPTURE")
        if general == 2:
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["observation_id"], "deny 5")["request"],
            })
        if general == 3:
            [window] = payload["evidence_working_set"]
            gda_anchor = {"source": window["observation_id"], "quote": window["text"]}
            gda_receipt = "receipt:" + window["receipt_id"]
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [window["observation_id"]],
                "stream": "stdout", "byte_range": [window["start_byte"], window["end_byte"]],
            }})
        if general == 4:
            return tools_reply("propose_hypotheses", {"hypotheses": [
                {"ref": "local:H", "mechanism": "The import policy filters the prefix",
                 "rationale": "An inbound policy matches this prefix", "fault_targets": ["CE"]},
                {"ref": "local:other", "mechanism": "A different prefix is rejected",
                 "rationale": "Check another route", "fault_targets": ["CE"]},
            ]})
        if general == 5:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Which mechanism is supported?",
                        "related_hypotheses": ["H", "other"],
                    }
                    if relation == "unrelated"
                    else {
                        "mode": "full_mechanism",
                        "hypothesis": "H",
                        "investigation_focus": "Which mechanism is supported?",
                    },
                    "expected_decision_impact": "Qualify the independent conclusion.",
                    "targets": [{"device": "CE"}],
                },
            )
        if general == 6:
            report = payload["feedback"]
            assert report["status"] == state and report["execution_outcome"] == "COMPLETED"
            assert not any(row["report_ref"] == report["report_ref"]
                           for row in pack.get("verification_reports", ()))
            assert report["coverage"] == ("PREMISE_ONLY" if relation == "unrelated" else "FULL_MECHANISM")
            assert report["basis_refs"] == ([basis] if relation else [])
            if relation == "report":
                assert "cognition_graph" not in pack
            report_ref = report["report_ref"]
            if mixed:
                span = gda_anchor
                return tools_reply("conclude", {
                    "selected_hypotheses": ["H"], "report_refs": [report_ref],
                    "anchors": [{
                        "hypothesis_ref": "H", "kind": "CONFIGURATION", "device": "CE",
                        "localization": LOCALIZATION, "evidence_ref": raw["evidence_id"], "span_ref": span,
                        "contribution": "The incoming path is filtered before candidate selection",
                    }],
                    "causal_adequacy": {"rationale": "The inbound filter matches the route",
                                       "evidence_refs": [raw["evidence_id"]]},
                    "explained_symptoms": ["symptom-1"],
                }, ("revise_hypothesis", {
                    "ref": "H", "basis_refs": [gda_receipt],
                }), ("look", {"request": {"operation": "list_observations"}}))
            return tools_reply("revise_hypothesis", {
                "ref": "H", "rationale": "Use the scoped material",
                "basis_refs": [gda_receipt],
            })
        if general == 7:
            if mixed:
                feedback = sdk_feedback(messages)
                assert feedback["call-0"]["code"] == feedback["call-1"]["code"] == "TERMINAL_CALL_MUST_BE_ALONE"
                assert feedback["call-2"]["status"] == "OK"
            if relation == "stale":
                with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", raw["evidence_id"], "Dependency superseded")
            span = gda_anchor
            return tools_reply("conclude", {
                "selected_hypotheses": ["H"], "report_refs": [report_ref],
                "anchors": [{
                    "hypothesis_ref": "H", "kind": "CONFIGURATION", "device": "CE",
                    "localization": LOCALIZATION, "evidence_ref": raw["evidence_id"], "span_ref": span,
                    "contribution": "The incoming path is filtered before candidate selection",
                }],
                "causal_adequacy": {"rationale": "The inbound filter matches the route",
                                   "evidence_refs": [raw["evidence_id"]]},
                "explained_symptoms": ["symptom-1"],
            })
        assert general == 8
        assert payload["admission_feedback"]["code"] == (
            "REASONING_CONTEXT_CHANGED" if relation == "stale" else
            "RCA_CONTESTED_MECHANISM" if state == "REFUTED" else "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
        )
        return tools_reply("abstain", {"reason": "Independent support for H is unavailable"})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, base_url="https://api.openai.com/v1",
        first_action_batch=mixed,
    )
    (tmp_path / "rca-wire.json").write_text(json.dumps(wire_requests, indent=2))
    assert not events(result, "verification_read")
    assert verifier == 3, result.diagnosis_trace[-10:]
    received = events(result, "evidence_window_delivered")
    assert sum(row["actor"].startswith("assignment:") for row in received) == 1
    if state != "SUPPORTED" or relation not in {"SUPPORTS", "report", "mixed", "mixed_raw_zero"}:
        assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
        assert not result.diagnosis_result
        assert events(result, "diagnosis_turn_rejected")[-1]["admission_issue"]["code"] == (
            "REASONING_CONTEXT_CHANGED" if relation == "stale" else
            "RCA_CONTESTED_MECHANISM" if state == "REFUTED" else "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
        )
        return

    assert result.status == CaseStatus.COMPLETED, result.diagnosis_trace[-10:]
    if mixed:
        [batch] = [row for row in events(result, "native_tool_batch")
                   if row["role"] == "diagnosis.general"]
        assert [row["status"] for row in batch["results"]] == ["REJECTED", "REJECTED", "OK"]
        commits = [row for row in events(result, "cognition_committed") if row["invocation"] == "diagnosis:5"]
        turns = [row for row in events(result, "diagnosis_turn") if row.get("invocation") == "diagnosis:5"]
        assert not commits
        assert [row["tool_call_id"] for row in turns] == ["call-2"]
    if relation == "mixed_raw_zero":
        with store.transaction(write=False) as tx:
            _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.available(BudgetResource.MODEL_RAW_BYTES) == 0
    diagnosis = result.diagnosis_result
    assert diagnosis.localization["H"] == LOCALIZATION
    binding = diagnosis.anchor_bindings["H"]
    assert binding.subject_key.startswith("cli:CE:")
    assert binding.operation == "READ_DEVICE_CONFIG"
    assert binding.config_path is None and binding.span is not None
    assert binding.version == diagnosis.evidence_versions[binding.evidence_id]
    with store.transaction(write=False) as tx:
        record = tx.get(result.case_id)
        assert record.diagnosis_result.anchor_bindings["H"] == binding
    raw = store.read_raw_output(record, binding.observation_id, binding.span.stream,
                                byte_range=(binding.span.start_byte, binding.span.end_byte))
    assert "deny 5" in raw.text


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
            [feedback] = list(sdk_feedback(messages).values())
            assert not feedback["evidence_access_feedback"].get("windows")
            [window] = json.loads(messages[-1]["content"])["evidence_working_set"]
            assert PREFIX in window["text"]
            receipt = window["receipt_id"]
            calls = [
                {"id": "duplicate", "type": "function",
                 "function": {"name": "handoff", "arguments": "{}"}}
                for _ in range(2)
            ]
            return completion(calls=calls)
        assert scoping == 3
        assert all(msg.get("role") != "tool" or PREFIX not in msg["content"] for msg in messages)
        return tools_reply("return_result", {"unresolved": ["No further structural evidence"]})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider,
        scoping_limits=ScopingLimits(max_calls=4, case_reserve=()),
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
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if "tools" not in wire and not general:
            return completion(content=SCOPING)
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert "response_format" not in wire
            assert {"look", "claim", "relate", "report"} <= {
                tool["function"]["name"] for tool in wire["tools"]
            }
            verifier += 1
            if verifier == 1:
                return tools_reply("report", {
                    "status": "SUPPORTED", "basis_refs": [raw_ref], "rationale": "Check CE.",
                })
            paired = list(sdk_feedback(messages).values())
            assert any(code in row.get("codes", ()) and row.get("field_path") == "basis_refs"
                       for row in paired)
            return tools_reply("report", {"status": None, "rationale": "No delivered raw text"})

        general += 1
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        rows = material_index(payload["context_pack"])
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
            raw_ref = next(row["evidence_id"] for row in payload["context_pack"]["evidence_catalog"]
                           if row["content_kind"] == "RAW_CAPTURE"
                           and row["evidence_id"] != route_ref)
            if problem == "NOT_FOUND":
                raw_ref = "ev:missing"
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": "Inbound route-map filters the route",
                "rationale": "Look at the applied policy", "fault_targets": ["CE"],
            }]})
        if general == 5:
            if problem == "STALE":
                with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", raw_ref, "Controlled invalidation")
            return tools_reply("revise_hypothesis", {
                "ref": "H", "basis_refs": [raw_ref],
            })
        if general == 6:
            issue = payload["admission_feedback"]
            assert issue["code"] == code
            assert issue["field_path"] == "basis_refs[0]"
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Is the policy applied?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                },
            )
        if general == 7:
            return tools_reply("conclude", {
                "selected_hypotheses": ["H"],
                "anchors": [{"hypothesis_ref": "H", "kind": "CONFIGURATION", "device": "CE",
                             "localization": LOCALIZATION, "evidence_ref": raw_ref,
                             "contribution": "Filters the route"}],
                "causal_adequacy": {"rationale": "Current route observation", "evidence_refs": [route_ref]},
                "explained_symptoms": ["symptom-1"],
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
    assert report.get("conclusion") is None
    assert len(events(result, "evidence_window_delivered")) == 1


@pytest.mark.parametrize(("outside", "collect"), [(False, False), (False, True), (True, False)])
async def test_native_verification_discovers_structure_and_resumes(tmp_path, monkeypatch, outside, collect):
    from anthill.case.orchestration.scoping_runner import ScopingRunner

    discover = ScopingRunner.discover_for_verification

    async def track_graph(runner, proposal, assignment, host, **permissions):
        before = runner.projector.cognition_graph(refs=assignment.goal.hypothesis_refs)
        report = await discover(runner, proposal, assignment, host, **permissions)
        assert runner.projector.cognition_graph(refs=assignment.goal.hypothesis_refs) == before
        return report

    monkeypatch.setattr(ScopingRunner, "discover_for_verification", track_graph)
    gda = hva = scoping = 0
    captured_requests = []
    device = "OTHER" if outside else "CE"
    basis = None

    def provider(request):
        nonlocal gda, hva, scoping, basis
        wire = json.loads(request.content)
        captured_requests.append(wire)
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
            [tool] = list(sdk_feedback(messages).values())
            if scoping == 2:
                assert tool["evidence_access_feedback"]["devices"] == []
                if collect:
                    return tools_reply("read_network", {
                        "device": "CE", "operation": "READ_BGP_PEER_STATUS",
                        "scope": {"vrf": "default", "afi_safi": "ipv4"},
                        "purpose": "Look for BGP neighbor evidence relevant to the structure gap.",
                    })
            ending = {"unresolved": ["No applicable neighborhood report."]}
            if collect:
                ending["summary"] = "The observed peer may be an upstream dependency."
            return tools_reply("return_result", ending)
        if instructions.startswith("# Hypothesis Verification Agent"):
            hva += 1
            payload = json.loads(messages[-1]["content"])
            if hva == 1:
                return tools_reply("query_topology", {"mode": "GET_NEIGHBORS", "device": "CE"})
            if hva == 2:
                feedback = verifier_evidence_feedback(payload, messages)
                assert feedback["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
                assert not feedback["edges"]
                return tools_reply("request_discovery", {
                    "objective": "Check the structural neighborhood of the target.",
                    "known_objects": [{"object_type": "DEVICE", "identity": {"device": device}}],
                    "boundary_devices": [device], "structural_unknowns": ["Known adjacencies"],
                    "expected_result": "Determine which dependency remains unverified.",
                })
            [feedback] = list(sdk_feedback(messages).values())
            if collect and hva == 4:
                material = verifier_evidence_feedback(payload, messages)
                assert material["operation"] == "read"
                assert material["status"] in {"OK", "ALREADY_IN_CONTEXT", "OMITTED"}, material
                [previous] = [row for row in material_index(payload["context"])
                              if row["evidence_id"] == basis]
                assert previous["fact"]["peers"][0]["peer"] == "192.0.2.6"
                return tools_reply("report", {
                    "status": "PROVISIONAL",
                    "rationale": "The child observation identifies an established neighbor.",
                    "basis_refs": [basis],
                    "unresolved": ["The route dependency remains open."],
                })
            if outside:
                assert feedback["status"] == "REJECTED"
                assert feedback["codes"] == ["DISCOVER_OUTSIDE_PARENT_SCOPE"]
            else:
                assert feedback["discovery_report"]["primitive"] == "REPORT"
                assert feedback["discovery_report"]["unresolved"] == ["No applicable neighborhood report."]
            if collect:
                assert any(ref.startswith("topology:edge:") for ref in feedback["discovery_report"]["topology_refs"])
                [record] = [row for row in material_index(payload["context"])
                            if row["fact"].get("peers")]
                basis = record["evidence_id"]
                windows = [row for row in payload["evidence_working_set"]
                           if row["observation_id"] == record["observation_id"]]
                assert any("192.0.2.6" in window["text"] for window in windows)
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "read", "observation_ids": [record["observation_id"]],
                    "stream": "stdout", "line": 1,
                }})
            return tools_reply("report", {"status": None, "rationale": "The requested structure remains uncertain."})
        gda += 1
        if gda == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": "A local dependency is unavailable.",
                "rationale": "The device has no usable route.", "fault_targets": ["CE"],
            }]})
        if gda == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does CE depend on a neighboring device for the route?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [
                        {"device": "CE"},
                        *([{"device": "CE", "vrf": "default", "afi_safi": "ipv4"}] if collect else []),
                    ],
                },
            )
        payload = json.loads(messages[-1]["content"])
        assert payload["feedback"]["status"] == ("PROVISIONAL" if collect else None)
        return tools_reply("abstain", {"reason": "The independent investigation is unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        extra_operations=("READ_BGP_PEER_STATUS",) if collect else (),
        delegated_scoping_limits=replace(DELEGATED_SCOPING_LIMITS, parent_reserve=(
            (BudgetResource.LLM_CALL, 1), (BudgetResource.EVIDENCE_ACCESS, 1),
            (BudgetResource.ARCHIVE_SCAN_BYTES, 4096), (BudgetResource.MODEL_RAW_BYTES, 4096),
        )),
        bgp_summary={
            "vrfName": "default", "totalPeers": 1, "displayedPeers": 1, "as": 65000,
            "routerId": "192.0.2.5",
            "peers": {"192.0.2.6": {"remoteAs": 65001, "state": "Established"}},
        },
    )
    assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
    assert (gda, hva, scoping) == (3, 3 + collect, 0 if outside else 2 + collect)
    started = events(result, "verification_started")
    with store.transaction(write=False) as tx:
        initial, *reports = tx.scoping_results(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert initial.goal.mode == "INITIAL_SCOPE"
    assert initial.stop_reason == "SCOPING_MODEL_BUDGET" and initial.model_calls == 0
    assert budget.used[BudgetResource.LLM_CALL] == 7 + scoping + collect
    if outside:
        assert not reports
    else:
        [report] = reports
        assert report.parent_assignment_ref == started[0]["assignment_ref"]
        assert report.budget_used["LLM_CALL"] == 2 + collect
        assert report.budget_used["EVIDENCE_ACCESS"] == 1 + collect
        if collect:
            assert report.budget_used["NETWORK_READ"] == 1
            assert report.budget_used["MODEL_RAW_BYTES"] == 167
            assert report.budget_used["ARCHIVE_SCAN_BYTES"] == 334
            assert report.topology_refs and "upstream dependency" in report.summary
        else:
            assert set(report.budget_used) == {"LLM_CALL", "EVIDENCE_ACCESS"}
    if collect:
        delivered = events(result, "evidence_window_delivered")
        scoping_sources = {row["observation_id"] for row in delivered if row["actor"].startswith("diagnosis.scoping:")}
        verifier_sources = {
            row["observation_id"] for row in delivered if row["actor"] == started[0]["assignment_ref"]
        }
        assert scoping_sources & verifier_sources
        assert any(
            row["actor"] == started[0]["assignment_ref"] and row["operation"] == "read"
            and row["status"] in {"OK", "ALREADY_IN_CONTEXT"}
            for row in events(result, "evidence_access")
        )
    assert len(events(result, "topology_delivered")) == (1 if outside else 2)
    assert len(events(result, "scoping_read")) == int(collect)
    assert budget.used.get(BudgetResource.NETWORK_READ, 0) == int(collect)
    (tmp_path / "verification-discovery-proof.json").write_text(json.dumps({
        "outside_parent_scope": outside,
        "collect": collect,
        "requests": captured_requests,
        "reports": events(result, "scoping_result"),
        "commits": events(result, "scoping_topology_committed"),
        "tool_results": events(result, "scoping_tool_result"),
        "delivery": events(result, "evidence_window_delivered"),
        "verification_reports": events(result, "verification_report"),
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("disposition", ["deny", "permit"])
async def test_t6_native_gda_revises_from_material_counterfactual(tmp_path, monkeypatch, disposition):
    general = verifier = 0
    observation = None
    hypothesis = {"ref": "local:H", "mechanism": "CE rejects the target prefix under FROM-ISP.",
                  "rationale": "The reported symptom is consistent with import filtering."}
    needle = f"route-map FROM-ISP {disposition} 5"
    expected = "SUPPORTED" if disposition == "deny" else "REFUTED"

    def provider(request):
        nonlocal general, verifier, observation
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
                source = next(row for row in payload["context"]["evidence_catalog"]
                              if row["content_kind"] == "RAW_CAPTURE")
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    source["observation_id"], "route-map FROM-ISP",
                )["request"]})
            window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
            observation = window["observation_id"]
            return tools_reply("report", {
                "status": expected, "basis_refs": ["receipt:" + window["receipt_id"]],
                "rationale": f"The matched sequence is configured to {disposition} the prefix.",
            })
        general += 1
        if general == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [hypothesis]})
        if general == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the configured FROM-ISP rule reject the target prefix?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                    "expected_decision_impact": (
                        "Choose between import filtering and an upstream cause."
                    ),
                },
            )
        if general == 3:
            report = payload["feedback"]
            assert report["status"] == expected and report["coverage"] == "PREMISE_ONLY"
            assert needle not in json.dumps(report)
            return tools_reply("inspect_evidence", {"request": inspect_stdout(
                observation, needle,
            )["request"]})
        if general == 4:
            window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
            return tools_reply("revise_hypothesis", {
                "ref": "H", "status": expected, "basis_refs": ["receipt:" + window["receipt_id"]],
                "rationale": f"The local policy appears to {disposition} the prefix.",
            })
        return tools_reply("abstain", {"reason": (
            "Investigate operational application of the import rule." if expected == "SUPPORTED"
            else "Investigate upstream route advertisement."
        )})

    config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
    result, _ = await run_case(tmp_path, monkeypatch, provider, config=config)
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert (general, verifier) == (5, 3), result.diagnosis_trace[-8:]
    [row] = result.context_pack.epistemic_state.hypotheses
    assert row.evidence_assessment == expected
    [report] = events(result, "verification_report")
    commits = events(result, "cognition_committed")
    [pin] = commits[-1]["hypothesis_evaluation_basis"]["H"]
    assert pin["ref"].startswith("receipt:") and pin["ref"] not in report["basis_refs"]
    assert len(events(result, "verification_report_delivered")) == 1
    assert ("operational application" if expected == "SUPPORTED" else "upstream route") in events(result, "diagnosis_stopped")[-1]["reason"]


async def test_gda_discovers_and_queries_sourced_structural_candidate(tmp_path, monkeypatch):
    general = scoping = 0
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
            [tool] = list(sdk_feedback(messages).values())
            window = next(row for row in payload["evidence_working_set"] if "neighbor" in row["text"])
            if scoping == 4:
                return tools_reply("return_result", {
                    "summary": "A neighbor declaration is present in the BGP configuration.",
                    "unresolved": ["Operational binding verification remains open."],
                })
            if scoping == 2:
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "read", "observation_ids": [window["observation_id"]],
                    "stream": "stdout", "byte_range": [window["start_byte"], window["end_byte"]],
                }})
            source = window["observation_id"]
            return tools_reply("submit_topology_update", {
                "objects": [{
                    "ref": "peer",
                    "object_type": "BGP_PEER", "identity": {
                        "device": "CE", "peer": "192.0.2.6", "vrf": "default", "afi_safi": "ipv4",
                    },
                    "basis_refs": [source],
                }],
            })
        general += 1
        if general in {1, 3}:
            return tools_reply("query_topology", {"mode": "GET_RELATIONS"})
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
        pack = payload["context_pack"]
        assert pack["scoping_result"]["summary"].startswith("A neighbor declaration")
        assert pack["scoping_result"]["topology_refs"]
        assert "leads" not in pack
        assert all(edge["relation_type"] != "PHYSICAL_LINK" for edge in feedback["edges"])
        return tools_reply("abstain", {"reason": "The recorded candidate is a structural lead."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status == CaseStatus.ABSTAINED, json.dumps(received) if received else result.diagnosis_trace[-11:]
    assert (general, scoping) == (4, 4), result.diagnosis_trace[-11:]
    assert len(events(result, "topology_delivered")) == 2
    [report] = [row for row in events(result, "scoping_result") if row["parent_action_id"]]
    assert report["primitive"] == "REPORT" and report["task_type"] == "DISCOVER"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("already_collected, operation", [
    (False, "config"), (True, "config"), (False, "peer"), (False, "route"), (True, "route"),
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
    automatic_projection = operation == "route" and not already_collected
    archive_only = operation == "route" and already_collected
    more_specific = "10.10.10.128/25"
    mixed_route = {
        "vrfId": 0, "vrfName": "default", "tableVersion": 1, "routerId": "192.0.2.5",
        "defaultLocPrf": 100, "localAS": 65000, "totalPrefixCounter": 2,
        "routes": {
            PREFIX: [{"network": PREFIX, "prefix": "10.10.10.0", "prefixLen": 24, "valid": True}],
            more_specific: [{"network": more_specific, "prefix": "10.10.10.128", "prefixLen": 25,
                             "valid": True}],
        },
    }

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1 and not already_collected:
                return tools_reply("read_network", read)
            phase = hva if not already_collected else hva + 1
            if phase == 2:
                [row] = [row for row in payload["context"]["evidence_catalog"]
                         if row["content_kind"] == "RAW_CAPTURE"]
                observed.update(row)
                if not automatic_projection:
                    if archive_only:
                        access = payload["context"]["evidence_access_options"]
                        assert not access["raw_text_authorized"]
                        assert "observe" not in payload["available_tools"]
                    return tools_reply("inspect_evidence", {"request": {
                        "operation": "inspect", "ref": row["evidence_id"],
                    }})
            if phase == (2 if automatic_projection else 3):
                feedback = verifier_evidence_feedback(payload, messages)
                observed["access_status"] = feedback["status"]
                observed["access_code"] = feedback.get("code")
                if feedback["status"] != "OK":
                    return tools_reply("report", {"status": None, "rationale": "The archive is unavailable."})
                if operation == "route":
                    assert not feedback.get("windows") and more_specific not in json.dumps(wire)
                    projection = feedback["normalized_evidence"]
                    assert projection["fact"]["requested_prefix"] == PREFIX
                    assert projection["fact"]["present"] is True
                    basis = projection["evidence_id"]
                else:
                    assert any(expect in row["text"] for row in payload["evidence_working_set"])
                    window = next(
                        row for row in payload["evidence_working_set"] if expect in row["text"]
                    )
                    basis = "receipt:" + window["receipt_id"]
                observed["basis"] = basis
                return tools_reply("report", {
                    "status": "PROVISIONAL", "rationale": "The material establishes one ordinary condition.",
                    "basis_refs": [basis],
                })
            raise AssertionError(hva)
        gda += 1
        if gda == 1 and already_collected:
            return tools_reply("read_network", read)
        phase = gda - int(already_collected)
        if phase == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": "An attached filter affects the local route",
                "rationale": "Check the policy attached to the session", "fault_targets": ["CE"],
            }]})
        if phase == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the import filter deny the route?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [target],
                },
            )
        observed["report"] = payload["feedback"]
        return tools_reply("abstain", {"reason": "Controlled stop after verification."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, extra_operations=("READ_BGP_PEER",) if operation == "peer" else (),
        quotas={BudgetResource.NETWORK_READ: 1} if archive_only else None,
        bgp_route=json.dumps(mixed_route) if operation == "route" else BGP_ROUTE_OUT,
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
    if operation == "route":
        assert not events(result, "evidence_window_delivered")
        [delivery] = events(result, "evidence_projection_delivered")
        assert delivery["actor"] == assignment["assignment_ref"]
        assert delivery["observation_id"] == row.observation_id
    else:
        assert any(
            event["actor"] == assignment["assignment_ref"]
            and event["observation_id"] == row.observation_id
            for event in events(result, "evidence_window_delivered")
        )
    assert observed["report"]["status"] == "PROVISIONAL"
    assert observed["report"]["basis_refs"] == [observed["basis"]]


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
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        rows = material_index(payload["context_pack"])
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
                    original = evidence_access.EvidenceAccess.raw_turn_capacity
                    monkeypatch.setattr(evidence_access.EvidenceAccess, "raw_turn_capacity",
                                        lambda access: min(24, original(access)))
                return tools_reply("propose_hypotheses", {"hypotheses": [{
                    "ref": "local:H", "mechanism": "Local routing and configuration may be related",
                    "rationale": "Compare the current routing and configuration observations",
                    "basis_refs": ["receipt:" + next(
                        row["receipt_id"] for row in payload["evidence_working_set"]
                        if row["observation_id"] == sources["configuration"]["observation_id"]
                    )],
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
        windows = payload.get("evidence_working_set", [])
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
        assert [row["role"] for row in messages] == ["system", "user"]
    (tmp_path / "projection.json").write_text(json.dumps(projected))

    assert [[row["source"] for row in turn] for turn in projected] == [
        [], [], ["E1"], ["E1"], ["E2"], [],
    ]
    expected_bytes = [0, 0, 24, 24, 2832, 0]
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
    assert all(row["reprojected_bytes"] <= row["raw_bytes"]
               for row in events(result, "evidence_working_set_dispatched"))
    assert result.status is CaseStatus.ABSTAINED
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.ref == "H"
    [relation] = result.context_pack.cognition_graph["relations"]
    assert relation["target"]["ref"] == hypothesis.ref and relation["relation"] == "GROUNDS"
    assert relation["source"]["ref"] == "receipt:" + delivered[1]["receipt_id"]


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
            [window] = payload["evidence_working_set"]
            sent.append(window)
            return tools_reply("return_result", {"summary": "Configuration window collected."})
        [window] = payload["evidence_working_set"]
        sent.append(window)
        return tools_reply("abstain", {"reason": "Configuration alone leaves the fault unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, scoping_limits=ScopingLimits(case_reserve=()),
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


@pytest.mark.parametrize("interrupt", ["retry", "cancel", "cancel_before_send", "input_limit", "sqlite"])
async def test_gda_sdk_working_set_charges_each_dispatch_and_only_confirms_envelope(
    tmp_path, monkeypatch, interrupt,
):
    from asyncio import CancelledError

    gda_requests = []
    retries = []
    body_hashes = []

    async def cancel_before_send(request):
        actual = json.loads(request.content)
        if interrupt == "cancel_before_send" and len(gda_requests) == 2 and "tools" in actual:
            assert json.loads(actual["messages"][-1]["content"])["evidence_working_set"]
            raise CancelledError

    if interrupt == "sqlite":
        append = DomainTransaction.append_diagnosis_event

        def fail_receipt(tx, case_id, sequence, event):
            if event["kind"] == "evidence_window_delivered":
                raise OperationalError("controlled delivery write failure")
            append(tx, case_id, sequence, event)

        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_receipt)

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        gda_requests.append(payload)
        body_hashes.append(sha256(request.content).hexdigest())
        if len(gda_requests) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda_requests) == 2:
            [row] = material_index(payload["context_pack"])
            if interrupt == "input_limit":
                monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 1)
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [row["observation_id"]],
                "stream": "stdout", "byte_range": [0, 24],
            }})
        if len(gda_requests) in {3, 4}:
            [window] = payload["evidence_working_set"]
            retries.append(window["receipt_id"])
            if interrupt == "cancel":
                raise CancelledError
            if interrupt == "sqlite":
                return tools_reply("propose_hypotheses", {"hypotheses": [{
                    "ref": "local:H", "mechanism": "Local route", "rationale": "Controlled fixture",
                    "basis_refs": ["receipt:" + window["receipt_id"]],
                }]})
            if len(gda_requests) == 3:
                return httpx.Response(503, json={"error": "controlled provider failure"})
            return tools_reply("propose_hypotheses", {"hypotheses": []})
        [window] = payload["evidence_working_set"]
        assert window["receipt_id"] == retries[0]
        return tools_reply("abstain", {"reason": "Controlled termination."})

    if interrupt in {"cancel", "cancel_before_send"}:
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider, sdk_request_hooks=(cancel_before_send,))
    else:
        result, _ = await run_case(tmp_path, monkeypatch, provider)
        assert result.status is (CaseStatus.ABSTAINED if interrupt == "retry" else CaseStatus.FAILED)

    with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events("case:p01")
        _, budget = tx.budget("case:p01", "VERIFICATION")
    dispatched = [row["payload"] for row in events if row["kind"] == "evidence_working_set_dispatched"]
    delivered = [row["payload"] for row in events if row["kind"] == "evidence_window_delivered"]
    acknowledged = [row["payload"] for row in events
                    if row["kind"] == "model_response_acknowledged"
                    and row["payload"]["invocation"].startswith("diagnosis:2")]
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == sum(row["raw_bytes"] for row in dispatched)
    if interrupt == "retry":
        assert len(set(retries)) == 1
        assert [row["invocation"] for row in dispatched] == ["diagnosis:2", "diagnosis:2:retry:1", "diagnosis:3"]
        assert [row["invocation"] for row in delivered] == ["diagnosis:2:retry:1"]
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 72
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 1
        assert [row["sdk_body_sha256"] for row in acknowledged] == [body_hashes[3]]
        assert [row["transport_attempt"] for row in acknowledged] == [2]
    elif interrupt == "cancel":
        assert [row["invocation"] for row in dispatched] == ["diagnosis:2"]
        assert not delivered and not acknowledged
    elif interrupt == "sqlite":
        assert [row["sdk_body_sha256"] for row in acknowledged] == [body_hashes[2]]
        assert not delivered
        assert not any(row["kind"] == "cognition_committed" for row in events)
    else:
        assert len(gda_requests) == 2
        assert not dispatched and not delivered and not acknowledged


async def test_gda_sdk_reprojection_and_repeat_do_not_reset_no_progress(tmp_path, monkeypatch):
    calls = 0
    route = None

    def provider(request):
        nonlocal calls, route
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        calls += 1
        if calls == 1:
            return tools_reply("read_network", READ_ROUTE)
        if calls == 2:
            [route] = material_index(payload["context_pack"])
        if payload["required_stop"] == "NO_PROGRESS":
            return tools_reply("abstain", {"reason": "The same bytes were already confirmed."})
        return tools_reply("inspect_evidence", {"request": {
            "operation": "read", "observation_ids": [route["observation_id"]],
            "stream": "stdout", "byte_range": [0, 24],
        }})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert calls == 7
    assert len(events(result, "diagnosis_replanning")) == 1
    assert events(result, "diagnosis_stopped")[-1]["stop_code"] == "NO_PROGRESS"
    assert [row["new_coverage_bytes"] for row in events(result, "evidence_window_delivered")] == [24]
    assert [row["status"] for row in events(result, "evidence_access")] == [
        "OK", *["ALREADY_IN_CONTEXT"] * 4,
    ]
    raw_sends = events(result, "evidence_working_set_dispatched")
    assert [row["raw_bytes"] for row in raw_sends] == [24] * 4
    assert [row["reprojected_bytes"] for row in raw_sends] == [0, 24, 24, 24]


@pytest.mark.parametrize("mode", [
    "all", "partial", "capacity", "turn_capacity", "retry", "topology", "limit", "archive", "access",
    "hard", "reasoning",
])
async def test_p1a_gda_pool_batch_sdk(tmp_path, monkeypatch, mode):
    from hashlib import sha256

    from anthill.case import evidence_access
    from anthill.case.orchestration.action_executor import DiagnosisActionExecutor
    from anthill.case.orchestration.turn_admission import TurnAdmissionService
    from anthill.contracts.errors import ContractViolation

    requests = []
    source = {}
    bad_id = "obs:outside-batch-authority"
    if mode == "turn_capacity":
        monkeypatch.setitem(evidence_access.ROLE_RAW_TURN_BYTES, "general", 24)
    if mode == "hard":
        inspect = DiagnosisActionExecutor.inspect_evidence

        def exhaust_pivots(executor, action, *, defer_progress=False):
            _, tool_call = executor.session.pending_access
            material = inspect(executor, action, defer_progress=defer_progress)
            if tool_call is not None and tool_call[1] == "call-0":
                quota = {BudgetResource.SCOPE_PIVOT: executor.session.budget.available(
                    BudgetResource.SCOPE_PIVOT,
                )}
                executor.session.budget.reserve("fixture:pivots", quota)
                executor.session.budget.commit("fixture:pivots", quota)
            return material

        monkeypatch.setattr(DiagnosisActionExecutor, "inspect_evidence", exhaust_pivots)
    if mode == "retry":
        original = TurnAdmissionService.execute_pool_batch

        def replay(service, *args, **kwargs):
            results = original(service, *args, **kwargs)
            with pytest.raises(ContractViolation, match="POOL_BATCH_ALREADY_PROCESSED"):
                original(service, *args, **kwargs)
            return results

        monkeypatch.setattr(TurnAdmissionService, "execute_pool_batch", replay)

    def read(observation, start, end):
        return {"request": {"operation": "read", "observation_ids": [observation],
                            "stream": "stdout", "byte_range": [start, end]}}

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        requests.append(wire)
        match len(requests):
            case 1:
                return tools_reply("read_network", READ_ROUTE)
            case 2:
                [row] = material_index(payload["context_pack"])
                source["route"] = row["observation_id"]
                if mode == "partial":
                    database = SQLiteDomainStore(tmp_path / "p01.db")
                    with database.transaction() as tx:
                        original = tx.observation("case:p01", source["route"])
                        denied = original.request.model_copy(update={"device": "ISP", "request_id": bad_id})
                        tx.append_observation(original.model_copy(update={
                            "observation_id": bad_id, "device": "ISP", "request_id": bad_id,
                            "request": denied,
                        }))
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Collect a second fixture observation",
                })
            case 3:
                rows = material_index(payload["context_pack"])
                source["config"] = next(row["observation_id"] for row in rows
                                        if row["observation_id"] not in {source["route"], bad_id})
                tail = [("inspect_evidence", read(source["config"], 0, 24))]
                if mode == "partial":
                    tail.insert(0, ("inspect_evidence", read(bad_id, 0, 24)))
                elif mode == "reasoning":
                    tail.insert(0, ("propose_hypotheses", {"hypotheses": [{
                        "ref": "local:H", "mechanism": "Potential routing policy",
                        "rationale": "Resolve the material gap with both archived captures",
                    }]}))
                elif mode == "topology":
                    tail = [("query_topology", {"mode": "LIST_DEVICES"})]
                elif mode == "limit":
                    tail = [("inspect_evidence", read(source["route"], i, i + 24))
                            for i in range(24, 120, 24)]
                return tools_reply("inspect_evidence", read(source["route"], 0, 24), *tail)
            case 4 if mode == "retry":
                return httpx.Response(503, json={"error": "controlled provider failure"})
            case 4 if mode == "all":
                results = list(sdk_feedback(messages).values())
                if any(row.get("code") == "FIRST_ACTION_ONLY" for row in results):
                    return tools_reply("inspect_evidence", read(source["config"], 0, 24))
                return tools_reply("abstain", {"reason": "Both requested results reached the fixture."})
            case _:
                return tools_reply("abstain", {"reason": "Fixture comparison complete."})

    quotas = {
        "capacity": {BudgetResource.MODEL_RAW_BYTES: 24},
        "archive": {BudgetResource.ARCHIVE_SCAN_BYTES: 200},
        "access": {BudgetResource.EVIDENCE_ACCESS: 1},
        "hard": {BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.NETWORK_READ: 2},
    }.get(mode)
    result, store = await run_case(
        tmp_path, monkeypatch, provider, first_action_batch=True, quotas=quotas,
        config="router bgp 65000\n! short fixture archive\n" if mode == "archive" else CONFIG,
    )
    observed = []
    for wire in requests[3:]:
        messages = wire["messages"]
        tools = list(sdk_feedback(messages).items())
        payload = json.loads(messages[-1]["content"])
        expected_calls = {"partial": 3, "reasoning": 3, "limit": 5}.get(mode, 2)
        assert [call_id for call_id, _ in tools] == [f"call-{i}" for i in range(expected_calls)]
        if mode == "topology":
            assert tools[1][1]["evidence_access_feedback"]["devices"] == []
        assert all(not item.get("evidence_access_feedback", {}).get("windows") for _, item in tools)
        user_windows = payload.get("evidence_working_set", [])
        observed.append({
            "tool_results": [
                {"id": call_id, "status": item["status"], "code": item.get("code"),
                 "omitted": item.get("evidence_access_feedback", {}).get("undelivered_ranges", [])}
                for call_id, item in tools
            ],
            "windows": [
                {"source": next(key for key, value in source.items()
                                if value == window["observation_id"]),
                 "start": window["start_byte"], "end": window["end_byte"],
                 "sha256": sha256(window["text"].encode()).hexdigest()}
                for window in user_windows
            ],
        })
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    (tmp_path / "batch-proof.json").write_text(json.dumps({
        "actual_requests": observed, "receipt_invocations": [
            row["invocation"] for row in events(result, "evidence_window_delivered")
        ],
        "budget": {key.value: value for key, value in budget.used.items()},
    }, indent=2))
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-6:]
    assert len(requests) == (5 if mode == "retry" else 4)
    expected, statuses, visits = {
        "partial": (["route", "config"], ["OK", "REJECTED", "OK"], 2),
        "reasoning": (["route", "config"], ["OK", "ADMITTED", "OK"], 2),
        "capacity": (["route"], ["OK", "OK"], 2),
        "turn_capacity": (["route"], ["OK", "OK"], 2),
        "topology": (["route"], ["OK", "OK"], 2),
        "limit": (["route"] * 4, ["OK"] * 4 + ["SKIPPED"], 4),
        "archive": (["config"], ["REJECTED", "OK"], 1),
        "access": (["route"], ["OK", "REJECTED"], 1),
        "hard": (["route"], ["OK", "SKIPPED"], 1),
    }.get(mode, (["route", "config"], ["OK", "OK"], 2))
    assert [[row["source"] for row in request["windows"]] for request in observed] == [
        expected
    ] * len(observed)
    for request in observed:
        receipts = request["tool_results"]
        assert [row["id"] for row in receipts] == [f"call-{i}" for i in range(len(receipts))]
        assert [row["status"] for row in receipts] == statuses
        if mode in {"capacity", "turn_capacity"}:
            assert receipts[1]["omitted"] == [[0, 24]]
        reason = {
            "archive": "ARCHIVE_SCAN_BYTES_EXHAUSTED", "access": "EVIDENCE_ACCESS_EXHAUSTED",
            "limit": "POOL_BATCH_LIMIT", "partial": "EVIDENCE_ACCESS_DENIED",
            "hard": "INVESTIGATION_BUDGET_EXHAUSTED",
        }.get(mode)
        if reason:
            assert [row["code"] for row in receipts if row["code"]] == [reason]
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == visits
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == len(expected) * 24 * len(observed)
    assert budget.used[BudgetResource.NETWORK_READ] == 2
    delivered = events(result, "evidence_window_delivered")
    assert len(delivered) == len(expected)
    assert all(row["invocation"] == (
        "diagnosis:3:retry:1" if mode == "retry" else "diagnosis:3"
    ) for row in delivered)


async def test_skill_and_four_archive_windows_share_one_native_response(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        if general == 2:
            [source] = payload["context_pack"]["observation_summary"]
            lookups = tuple(("look", {"request": {
                "operation": "read", "observation_ids": [source["capture_ref"]],
                "stream": "stdout", "byte_range": [offset, offset + 8],
            }}) for offset in range(0, 32, 8))
            return tools_reply("load_skill", {
                "skill_id": "diagnostic.routing", "purpose": "Read route interpretation guidance.",
            }, *lookups)
        results = list(sdk_feedback(messages).values())
        assert len(results) == 5
        assert [item["status"] for item in results] == ["OK"] * 5
        assert results[0]["code"] == "SKILL_LOADED"
        return tools_reply("abstain", {"reason": "The fixture delivered the requested material."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [batch] = events(result, "native_tool_batch")
    assert batch["response_calls"] == batch["executed"] == 5
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 4
    assert len(events(result, "evidence_window_delivered")) == 4


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        (
            (
                "read_cli",
                {
                    "request": {
                        "device": "CE",
                        "command": "show ip bgp summary",
                        "purpose": "Fixture read",
                    }
                },
            ),
            "FIRST_ACTION_ONLY",
        ),
        (
            ("load_skill", {"skill_id": "diagnostic.bgp", "purpose": "Read the mechanism guide"}),
            "SKILL_NOT_FOUND",
        ),
        (("propose_hypotheses", {"hypotheses": []}), "INVALID_TOOL_ARGUMENTS"),
        (
            (
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Check the route",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                },
            ),
            "SINGLE_ACTION_REQUIRED",
        ),
        (("abstain", {"reason": "Fixture stop"}), "TERMINAL_CALL_MUST_BE_ALONE"),
        (
            (
                "inspect_evidence",
                {"request": {"operation": "retain", "receipt_id": "receipt:future"}},
            ),
            "INVALID_TOOL_ARGUMENTS",
        ),
        (
            ("inspect_evidence", {"request": {"operation": "read", "stream": "stdout"}}),
            "INVALID_TOOL_ARGUMENTS",
        ),
        (
            ("inspect_evidence", {"request": {"operation": "inspect", "ref": "span:future"}}),
            "EVIDENCE_SPAN_NOT_FOUND",
        ),
        (("unknown_tools", {}), "TOOL_NOT_EXPOSED"),
        (
            (
                "query_topology",
                {
                    "mode": "FIND_PATH",
                    "path_query": {
                        "kind": "TOPOLOGICAL",
                        "start": {"object_type": "DEVICE", "identity": {"device": "CE"}},
                        "target": {"object_type": "DEVICE", "identity": {"device": "ISP"}},
                    },
                },
            ),
            "FIRST_ACTION_ONLY",
        ),
        (("duplicate_id", {}), "INVALID_TOOL_CALL_ID"),
    ],
)
async def test_p1a_pool_batch_protocol_and_mixed_roles(tmp_path, monkeypatch, tail, expected):
    calls = 0
    captured = []
    inspect = {"request": {"operation": "list_observations"}}

    def provider(request):
        nonlocal calls
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls += 1
        if calls == 1:
            if tail[0] == "duplicate_id":
                function = {"name": "inspect_evidence", "arguments": json.dumps(inspect)}
                return completion(calls=[{"id": "call-0", "type": "function", "function": function}] * 2)
            return tools_reply("inspect_evidence", inspect, tail)
        captured.extend(sdk_feedback(wire["messages"]).values())
        return tools_reply("abstain", {"reason": "Fixture protocol check complete."})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert calls == 2
    accesses = events(result, "evidence_access")
    if expected == "INVALID_TOOL_CALL_ID":
        assert captured == []
        assert not accesses
        [correction] = [row for row in events(result, "diagnosis_correction") if row.get("detail")]
        assert correction["detail"][0]["error_type"] == expected
    else:
        assert len(captured) == 2 and captured[1]["code"] == expected
        if expected == "FIRST_ACTION_ONLY":
            assert captured[0]["status"] == "admitted"
            assert len(accesses) == 1
        elif expected == "SKILL_NOT_FOUND":
            assert [row["status"] for row in captured] == ["OK", "REJECTED"]
            assert all(row["executed"] for row in captured)
            assert len(accesses) == 1
        elif expected == "EVIDENCE_SPAN_NOT_FOUND":
            assert captured[0]["status"] == "OK"
            assert captured[1]["status"] == "REJECTED"
            assert len(accesses) == 2
        elif expected == "SINGLE_ACTION_REQUIRED":
            assert all(row["status"] == "REJECTED" and not row["executed"] for row in captured)
            assert accesses == []
        else:
            assert captured[0]["status"] == "OK"
            assert captured[1]["status"] == "REJECTED" and not captured[1]["executed"]
            assert len(accesses) == 1
    assert not events(result, "diagnosis_cli_read_admitted")
    assert not events(result, "verification_requested")
    assert bool(events(result, "skill_loaded")) == (expected == "SKILL_NOT_FOUND")


@pytest.mark.parametrize("mode", ["scope", "epoch", "cancel", "timeout"])
async def test_p1a_pool_batch_context_change_and_cancel(tmp_path, monkeypatch, mode):
    from asyncio import CancelledError

    from anthill.case.orchestration.action_executor import DiagnosisActionExecutor

    calls = 0
    results = []
    initial = DiagnosisActionExecutor.inspect_evidence

    if mode in {"scope", "epoch"}:
        def external_change(executor, action, *, defer_progress=False):
            _, tool_call = executor.session.pending_access
            value = initial(executor, action, defer_progress=defer_progress)
            if tool_call is not None and tool_call[1] == "call-0":
                session = executor.session
                if mode == "scope":
                    old = session.scope
                    session.scope = old.model_copy(update={"revision": old.revision + 1})
                    with session.store.transaction() as tx:
                        tx.replace_scope(session.scope, expected_revision=old.revision)
                else:
                    session.epochs = session.epochs.model_copy(update={"state_epoch": "external"})
                    session.access.epochs = session.epochs
            return value
        monkeypatch.setattr(DiagnosisActionExecutor, "inspect_evidence", external_change)

    def provider(request):
        nonlocal calls
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls += 1
        if calls == 1:
            return tools_reply("read_network", READ_ROUTE)
        if calls == 2:
            pack = json.loads(wire["messages"][-1]["content"])["context_pack"]
            [row] = pack["observation_summary"]

            def read(start, end):
                return {"request": {"operation": "read", "observation_ids": [row["observation_id"]],
                                    "stream": "stdout", "byte_range": [start, end]}}
            return tools_reply("inspect_evidence", read(0, 24), ("inspect_evidence", read(24, 48)))
        results.extend(sdk_feedback(wire["messages"]).values())
        if mode == "cancel":
            raise CancelledError
        if mode == "timeout":
            raise httpx.ReadTimeout("controlled timeout", request=request)
        return tools_reply("abstain", {"reason": "Fixture checked changed context."})

    if mode == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    else:
        result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
        expected = CaseStatus.FAILED if mode == "timeout" else CaseStatus.ABSTAINED
        assert result.status is expected, result.diagnosis_trace[-10:]

    with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events("case:p01")
        _, budget = tx.budget("case:p01", "VERIFICATION")
    receipts = [row["payload"] for row in events if row["kind"] == "evidence_window_delivered"]
    assert len(results) == (8 if mode == "timeout" else 2)
    if mode in {"cancel", "timeout"}:
        assert not receipts
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 2
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 24 * len(results)
        assert not [r for r in events if r["kind"] == "diagnosis_progress"
                    and r["payload"]["outcome"] == "EVIDENCE_ACCESS"]
    else:
        assert results[1]["status"] == "SKIPPED" and results[1]["code"] == "POOL_BATCH_CONTEXT_CHANGED"
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 1
        if mode == "epoch":
            assert results[0]["evidence_access_feedback"]["code"] == "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"
            assert not receipts
            assert not budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0)
        else:
            assert len(receipts) == 1 and receipts[0]["tool_call_id"] == "call-0"


async def test_p1a_pool_batch_progress_and_overlap_sdk(tmp_path, monkeypatch):
    calls = 0

    def provider(request):
        nonlocal calls
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls += 1
        if calls == 1:
            return tools_reply("read_network", READ_ROUTE)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if payload["required_stop"] == "NO_PROGRESS":
            return tools_reply("abstain", {"reason": "The fixture exhausted new coverage."})
        [row] = payload["context_pack"]["observation_summary"]

        def inspect(start, end):
            return {"request": {"operation": "read", "observation_ids": [row["observation_id"]],
                                "stream": "stdout", "byte_range": [start, end]}}
        if calls == 2:
            return tools_reply("inspect_evidence", inspect(0, 24))
        if calls == 3:
            return tools_reply(
                "inspect_evidence", inspect(0, 24), ("inspect_evidence", inspect(0, 24)),
                ("inspect_evidence", inspect(12, 36)),
            )
        return tools_reply("inspect_evidence", inspect(0, 24), ("inspect_evidence", inspect(12, 36)))

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert calls == 8
    assert len(events(result, "diagnosis_replanning")) == 1
    [stopped] = events(result, "diagnosis_stopped")
    assert stopped["stop_code"] == "NO_PROGRESS"
    progress = [row for row in events(result, "diagnosis_progress") if row["outcome"] == "EVIDENCE_ACCESS"]
    assert [row["consecutive_no_progress"] for row in progress] == [0, 0, 1, 2, 3, 4]
    coverage = [row["new_coverage_bytes"] for row in events(result, "evidence_window_delivered")]
    assert coverage == [24, 12]
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 12
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == sum(
        row["raw_bytes"] for row in events(result, "evidence_working_set_dispatched")
    )
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 168


async def test_scope_revision_uses_dispatched_scope_and_rejects_concurrent_change(
    tmp_path, monkeypatch
):
    calls = 0
    grant = {"device": "CE", "vrf": "new-scope"}
    store = SQLiteDomainStore(tmp_path / "p01.db")

    def provider(request):
        nonlocal calls
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls += 1
        if calls == 1:
            tool = next(
                t["function"] for t in wire["tools"] if t["function"]["name"] == "request_scope"
            )
            assert "base_revision" not in tool["parameters"]["properties"]
            with store.transaction() as tx:
                scope = tx.scope("case:p01")
                tx.replace_scope(
                    scope.model_copy(update={"revision": scope.revision + 1}), scope.revision
                )
            return tools_reply(
                "revise_scope",
                {
                    "proposed_targets": [grant],
                    "rationale": "Review an additional routing instance.",
                },
            )
        return tools_reply("abstain", {"reason": "The scope changed."})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    with store.transaction(write=False) as tx:
        scope = tx.scope(result.case_id)
        assert scope.revision == 1 and all(target.vrf != grant["vrf"] for target in scope.targets)
    assert not events(result, "scope_revised")
    assert any("SCOPE_CHANGED" in json.dumps(row) for row in result.diagnosis_trace)

@pytest.mark.parametrize(("arguments", "path"), [
    ({"coverage": "full_mechanism", "target_hypotheses": ["A", "B"]}, "$"),
    ({"coverage": "premise", "purpose": "distinguish"}, "target_hypotheses"),
    ({"coverage": "full_mechanism", "target_hypotheses": ["hyp:other-case"]}, "target_hypotheses[0]"),
    ({"target_hypotheses": ["hyp:other-case"]}, "target_hypotheses[0]"),
])
async def test_invalid_verification_goal_identifies_public_field(
    tmp_path, monkeypatch, arguments, path
):
    feedback = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        prior = sdk_feedback(messages)
        if not prior:
            return tools_reply("verify", {
                "question": "Check the local routing condition.",
                "rationale": "The hypothesis is relevant to the symptom.",
                "focus_devices": ["CE"], **arguments,
            })
        feedback.extend(prior.values())
        return tools_reply(
            "abstain", {"reason": "The proposed verification has no current subject."}
        )

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "verification_assignment") and not events(
        result, "verification_started"
    )
    assert path in {
        issue.get("field_path") for row in feedback
        for issue in (row.get("issue", {}), *row.get("detail", ()))
    }


async def test_dispatched_mechanism_revision_must_still_be_current(tmp_path, monkeypatch):

    project = DiagnosisContextProjector.model_input
    projector = None
    rounds = 0

    def capture(instance, context):
        nonlocal projector
        projector = instance
        return project(instance, context)

    monkeypatch.setattr(DiagnosisContextProjector, "model_input", capture)

    def provider(request):
        nonlocal rounds
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        rounds += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if rounds == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:h", "mechanism": "An interface loses packets.",
                "rationale": "The reported connection is intermittent.", "fault_targets": ["CE"],
            }]})
        if rounds == 2:
            [sent] = projector.model_context.epistemic_state.hypotheses
            # Inject a competing accepted revision while the original request is in flight.
            prior = projector.session.epistemic.hypothesis(sent.ref)
            projector.session.epistemic.record_hypothesis(
                prior.hypothesis.model_copy(update={"mechanism": "An interface rejects frames."}),
                revision=sent.last_revision + 1,
            )
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": sent.ref},
                "targets": [{"device": "CE"}],
            })
        assert payload["admission_feedback"]["field_path"] == "target_hypotheses[0]"
        assert payload["admission_feedback"]["code"] == "HYPOTHESIS_STALE"
        return tools_reply(
            "abstain", {"reason": "The proposed verification used an older mechanism."}
        )

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "verification_report")
    assert not events(result, "verification_started") and not events(
        result, "verification_assignment"
    )
