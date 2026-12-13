"""P01 regressions through the production Case, OpenAI SDK, and SQLite."""

from native_tool_fixture import scoping_handoff
import json

import httpx
import openai
from native_tool_fixture import primitive_call
from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import BGP_ROUTE_OUT, ENDPOINT, LAB, _fake_docker, inspect_stdout

from gda_fixtures import sdk_feedback

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.dynamic_scoping import DELEGATED_SCOPING_LIMITS, ScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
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
CONFIG_READ = {
    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
    "purpose": "Identify the applicable BGP configuration.",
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
    sdk_request_hooks=(), verification_protection=None, output_spec=None, verification_research=None,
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

        def model_factory(trace, roles):
            return OpenAIStructuredModel(
                trace, roles=roles, api_key="offline-credential-regression-6dba9f40",
                base_url=base_url, model="fixture",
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
        **({} if verification_research is None else {"verification_research": verification_research}),
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:p01", question=question,
        requested_read_devices=devices, excluded_fault_targets=excluded_fault_targets, output_spec=output_spec,
    ))
    return result, store





@pytest.mark.parametrize("seconds", [1, 17])
async def test_handoff_only_uses_scoping_toml_timeout(tmp_path, monkeypatch, seconds):
    from asyncio import sleep
    from pathlib import Path
    from shutil import copytree

    source = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    definitions = copytree(source, tmp_path / "definitions")
    path = definitions / "scoping.toml"
    path.write_text("\n".join(
        f"handoff_timeout_seconds = {seconds}" if line.startswith("handoff_timeout_seconds") else line
        for line in path.read_text().splitlines()
    ))
    monkeypatch.setattr("anthill.agents.registry.files", lambda _: tmp_path)
    sent = []

    async def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        sent.append((payload["remaining_resources"]["seconds"], request.extensions["timeout"]["read"]))
        if len(sent) == 1:
            return completion(content="Informal summary")
        if seconds == 1:
            await sleep(3)
            pytest.fail("The handoff deadline should cancel the slow request")
        return tools_reply("handoff", scoping_handoff(("What is the route?", "No route capture.")))

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=2, seconds=5, case_reserve=()),
    )
    (investigation, _), (handoff, transport) = sent
    assert 0 < investigation <= 5
    assert 0 < handoff <= seconds and transport == seconds
    [scope] = events(result, "scoping_result")
    if seconds == 1:
        assert scope["handoff_mode"] == "HOST_FORCED_STOP"
        assert scope["stop_reason"] == "SCOPING_DEADLINE"
    else:
        assert handoff > 5
        assert scope["handoff_mode"] == "HOST_ASSISTED_RETURN"


@pytest.mark.parametrize("limit", [1, 4])
async def test_text_response_cannot_create_or_extend_a_scoping_handoff(tmp_path, monkeypatch, limit):
    menus = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        menus.append([tool["function"]["name"] for tool in wire["tools"]])
        return completion(content="Here is my informal summary.")

    result, store = await run_case(
        tmp_path, monkeypatch, provider, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=limit, case_reserve=()),
    )
    assert len(menus) == limit and menus[-1] == ["handoff"]
    [scope] = events(result, "scoping_result")
    assert scope["model_calls"] == len(menus)
    assert scope["handoff_mode"] == "HOST_FORCED_STOP"
    assert scope["stop_reason"] == "TOOL_CALL_REQUIRED"
    assert not events(result, "scoping_tool_result")
    with store.transaction(write=False) as tx:
        [saved] = tx.scoping_results(result.case_id)
        assert saved.local_payload is None and saved.communication_ref is None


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
            [window] = material_ranges(json.loads(messages[-1]["content"]))
            assert PREFIX in window["text"]
            receipt = window["source_ref"]
            calls = [
                {"id": "duplicate", "type": "function",
                 "function": {"name": "handoff", "arguments": "{}"}}
                for _ in range(2)
            ]
            return completion(calls=calls)
        pytest.fail("Malformed duplicate IDs must not enter a new Initial request")

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        scoping_limits=ScopingLimits(max_calls=4, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert scoping == 2, result.rendered_answer
    [delivered] = [row for row in events(result, "evidence_window_delivered")
                   if row["actor"].startswith("diagnosis.scoping:")]
    assert "receipt:" + delivered["receipt_id"] == stored_material(store, result.case_id)[receipt]
    [stopped] = events(result, "scoping_interaction_stopped")
    assert stopped["code"] == "INVALID_TOOL_CALL_ID" and stopped["assistant_received"]
    assert not any(row["invocation"] == stopped["invocation"]
                   for row in events(result, "scoping_tool_result"))
    assert any(row.get("invocation") == delivered["invocation"]
               for row in events(result, "llm_finished"))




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
                source = next(row for row in payload["context"]["materials"]
                              if "evidence_id" in row)
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    source["ref"], "route-map FROM-ISP",
                )["request"]})
            window = next(row for row in material_ranges(payload) if needle in row["text"])
            observation = window["ref"]
            return tools_reply("report", {
                "status": expected, "basis_refs": [window["source_ref"]],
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
            window = next(row for row in material_ranges(payload) if needle in row["text"])
            return tools_reply("revise_hypothesis", {
                "ref": "H", "status": expected, "basis_refs": [window["source_ref"]],
                "rationale": f"The local policy appears to {disposition} the prefix.",
            })
        return tools_reply("abstain", {"reason": (
            "Investigate operational application of the import rule." if expected == "SUPPORTED"
            else "Investigate upstream route advertisement."
        )})

    from unittest.mock import patch

    from anthill.agents.registry import AgentRoleRegistry

    config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
    with patch.object(AgentRoleRegistry, "from_package", wraps=AgentRoleRegistry.from_package) as load:
        result, _ = await run_case(tmp_path, monkeypatch, provider, config=config)
        load.assert_called_once_with()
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





@pytest.mark.parametrize("truncate", [False, True])
async def test_gda_sdk_handoff_earns_its_own_receipt(tmp_path, monkeypatch, truncate):
    from anthill.case.evidence_access import EvidenceAccess
    prepared = []
    original = EvidenceAccess.prepare_handoff

    def prepare(self, observation_id, *args, **kwargs):
        prepared.append(observation_id)
        return original(self, observation_id, *args, **kwargs)

    monkeypatch.setattr(EvidenceAccess, "prepare_handoff", prepare)
    discarded = []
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
            [window] = material_ranges(payload)
            sent.append(window)
            return tools_reply("handoff", scoping_handoff(statements=(("Local configuration window collected.", (window["evidence_ref"],)),)))
        [window] = material_ranges(payload)
        if truncate and not discarded:
            discarded.append(window)
            broken = tools_reply("read_network", READ_ROUTE).json()
            broken["choices"][0]["finish_reason"] = "length"
            return httpx.Response(200, json=broken)
        if truncate:
            assert window["source_ref"] == discarded[0]["source_ref"]
            assert "response_limit" in payload
        sent.append(window)
        return tools_reply("abstain", {"reason": "Configuration alone leaves the fault unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, scoping_limits=ScopingLimits(case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert len(prepared) == 1
    scoping_window, handoff_window = sent
    assert "projection_source" not in handoff_window
    assert handoff_window["text"] == scoping_window["text"]
    index = stored_material(store, result.case_id)
    assert scoping_window["ref"] == handoff_window["ref"]
    assert scoping_window["evidence_ref"] == handoff_window["evidence_ref"]
    assert handoff_window["source_ref"] != scoping_window["source_ref"]
    deliveries = events(result, "evidence_window_delivered")
    assert {row["receipt_id"] for row in deliveries} == {
        index[row["source_ref"]].removeprefix("receipt:") for row in sent
    }
    assert {row["actor"].split(":")[0] for row in deliveries} == {"diagnosis.scoping", "diagnosis.general"}
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 1
    assert budget.used[BudgetResource.NETWORK_READ] == 1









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


@pytest.mark.parametrize("limit,finish,expected", [
    (1, "length", 1), (4, "length", 2), (4, "content_filter", 1), (4, "refusal", 1),
])
async def test_incomplete_tool_response_is_never_executed(tmp_path, monkeypatch, limit, finish, expected):
    calls = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls.append(wire)
        response = tools_reply("read_network", READ_ROUTE).json()
        choice = response["choices"][0]
        choice["finish_reason"] = "length" if finish == "refusal" else finish
        if finish == "refusal":
            choice["message"]["refusal"] = "Refused."
        return httpx.Response(200, json=response)

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=limit, case_reserve=()),
    )
    assert len(calls) == expected
    if expected == 2:
        assert "response_limit" in str(calls[1]["messages"])
        assert all(row["role"] != "assistant" for row in calls[1]["messages"])
    assert not events(result, "scoping_tool_result")
    [scope] = events(result, "scoping_result")
    assert scope["model_calls"] == expected
    assert scope["handoff_mode"] == "HOST_FORCED_STOP"
