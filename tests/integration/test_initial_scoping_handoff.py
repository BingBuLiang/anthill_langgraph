"""Verify the first StructuredModel input through the Case Application."""

from asyncio import sleep
from collections import Counter
from dataclasses import replace
from inspect import isawaitable
from json import dumps

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import ValidationError
from test_diagnose_entry import LAB, _peer_summary, scenario, write_dotenv
from test_p4_a_2_vertical_slices import event_rows

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
from anthill.network.containerlab import ContainerlabTopology
from anthill.network.environment import LabEnvironment
from anthill.network.frr import READ_BGP_PEER_STATUS

CLI = "show ip ospf neighbor json"
BGP_CLI = "show bgp vrf default ipv4 unicast summary json"
RAW = '{"neighbors":{"10.0.0.2":[{"nbrState":"Init/DROther","ifaceName":"eth0"}]}}'
SECRET = "fixture-ground-truth-do-not-project"
QUESTION = "Destination 203.0.113.78 is unreachable from CE."


def test_scoping_proposal_rejects_internal_fields():
    action = {"kind": "DELEGATE_SCOPING", "goal": {
        "objective": "Locate peer", "known_objects": [{"object_type": "DEVICE", "identity": {"device": "CE"}}],
        "structural_unknowns": ["Which peer?"], "boundary_devices": ["CE"],
    }}
    DiagnosisProposal.model_validate({"action": action})
    with pytest.raises(ValidationError):
        DiagnosisProposal.model_validate({"action": action | {"goal": action["goal"] | {"evidence_refs": ["e1"]}}})
BGP_READ = {
    "device": "CE",
    "operation": READ_BGP_PEER_STATUS,
    "scope": {"vrf": "default", "afi_safi": "ipv4"},
    "purpose": "Identify CE peer leads",
}
DEFAULT_LIMITS = InitialScopingLimits()
EMPTY_TURN = {"hypotheses": [], "critical_unknowns": []}


class Model:
    def __init__(self, scoping, general=None, *, interpret_domains=(), context_needs=()):
        self.scoping = iter(scoping)
        self.general = iter(general or [EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "More investigation is needed."}}])
        self.interpret_domains = interpret_domains
        self.context_needs = context_needs
        self.roles = []
        self.first_gda = None
        self.structured_turns = []
        self.tool_feedback = None
        self.pending_general = []

    async def propose_tools(self, role, instructions, messages, tools):
        from json import loads
        payload = loads(messages[-1]["content"])
        if role == "diagnosis.general":
            from gda_fixtures import diagnosis_response
            self.roles.append(role)
            if self.first_gda is None:
                self.first_gda = payload
            if not self.pending_general:
                proposal = next(self.general)
                result = proposal(payload) if callable(proposal) else proposal
                result = diagnosis_response(payload, await result if isawaitable(result) else result)
                action = dict(result.pop("action"))
                for field, name in (
                    ("hypotheses", "update_hypotheses"),
                    ("critical_unknowns", "update_critical_unknowns"),
                    ("candidate_interpretations", "update_interpretations"),
                    ("question_dispositions", "update_question_dispositions"),
                ):
                    if result.get(field):
                        self.pending_general.append((name, {field: result.pop(field)}))
                name = action.pop("kind").lower()
                self.pending_general.append((name, action))
            name, args = self.pending_general.pop(0)
            if name in {"read_network", "load_skill"}:
                args = args["request"]
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "turn", "type": "function", "function": {
                    "name": name, "arguments": dumps(args)},
            }]}
        self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
            for row in reversed(messages[:-1]) if row.get("role") == "tool"
            and loads(row["content"]).get("evidence_access_feedback") is not None), None)
        self.roles.append(role)
        self.structured_turns.append(payload)
        proposal = next(self.scoping)
        result = proposal(payload) if callable(proposal) else proposal
        result = await result if isawaitable(result) else result
        if "kind" in result:
            name = result["kind"].lower()
            args = {key: value for key, value in result.items() if key != "kind"}
        else:
            name, args = next(iter(result.items()))
            if name == "inspect_evidence":
                args = {"request": args}
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call-{len(self.structured_turns)}", "type": "function",
            "function": {"name": name, "arguments": dumps(args)},
        }]}

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        if role == "diagnosis.scoping":
            proposal = {
                "scope_prior": {
                    "observation_targets": ["CE"],
                    "protocol_domains": self.interpret_domains,
                    "context_need_proposals": self.context_needs,
                }
            }
            if "goal" not in payload["draft"]:
                proposal["goal"] = {
                    "symptoms": [
                        {
                            "symptom_id": "sym-1",
                            "description": payload["question"],
                            "object_hints": ["CE"],
                        }
                    ]
                }
            return validate_scripted_turn(schema, payload, proposal)
        assert role == "diagnosis.general"
        assert "General Diagnosis Agent" in instructions
        if self.first_gda is None:
            self.first_gda = payload
        proposal = next(self.general)
        result = proposal(payload) if callable(proposal) else proposal
        return validate_scripted_turn(schema, payload, await result if isawaitable(result) else result)


async def run(
    tmp_path,
    monkeypatch,
    fake_docker,
    model,
    *,
    protocol="bgp",
    limits=DEFAULT_LIMITS,
    exec_responses=None,
    reads=8,
    call_limit=16,
    raw_allowed=True,
    discovery_reads=2,
    probe=True,
    wall_seconds=600,
    expect_gda=True,
    question=None,
    expected_status=CaseStatus.ABSTAINED,
):
    data = scenario(present=False)
    data["exec"] = exec_responses or {"stdout": _peer_summary() if protocol == "bgp" else RAW}
    fake_docker.configure(data)
    env = LabEnvironment.from_env(
        dotenv_path=write_dotenv(
            tmp_path,
            monkeypatch,
            fake_docker.binary,
        )
    )
    store = SQLiteDomainStore(tmp_path / "case.db")
    app = VerificationCaseApplication(
        environment=env,
        domain_store=store,
        model_factory=lambda _: model,
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            denied_read_devices=frozenset({"ORIGIN"}),
            allowed_operations=frozenset(
                {READ_BGP_PEER_STATUS} if protocol == "bgp" else {READ_CLI}
            ),
        ),
        probe_capabilities=probe,
        initial_scoping=limits,
        discovery_reads=discovery_reads,
        wall_time_seconds=wall_seconds,
        allow_model_raw_output=raw_allowed,
        quotas={BudgetResource.NETWORK_READ: reads, BudgetResource.LLM_CALL: call_limit},
    )
    if question is None:
        question = QUESTION if protocol == "bgp" else "OSPF adjacency on CE is stuck before Full."
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:initial",
            scenario_id=SECRET,
            question=question,
            requested_read_devices=("CE", "ISP"),
            excluded_fault_targets=("ISP",),
            protocol_domains=frozenset(model.interpret_domains),
        )
    )
    assert result.status is expected_status, result.diagnosis_trace[-8:]
    assert (model.first_gda is not None) is expect_gda
    return app, store, result


def save_capture(path, model, result):
    path.write_text(
        dumps(
            {
                "payload": model.first_gda,
                "trace": [
                    event
                    for event in result.diagnosis_trace
                    if event["kind"]
                    in {
                        "capability_probe",
                        "scoping_proposal",
                        "scoping_started",
                        "scoping_turn",
                        "scoping_read",
                        "scoping_result",
                        "scoping_knowledge_delivered",
                        "evidence_window_delivered",
                        "scoping_diagnosis_context",
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )


async def test_native_reuse_at_read_limit_and_reject_new_read(tmp_path, monkeypatch, fake_docker):
    def finish(payload):
        assert payload["remaining_network_reads"] == 0
        assert payload["admission_feedback"]["code"] == "SCOPING_NETWORK_READ_LIMIT"
        return {"return_result": {"unresolved": ["Peer path"]}}

    different = {**BGP_READ, "scope": {"vrf": "other", "afi_safi": "ipv4"}}
    model = Model([{"read_network": BGP_READ}, {"read_network": BGP_READ},
                   {"read_network": different}, finish])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model,
                             limits=InitialScopingLimits(max_reads=1, max_no_progress=3))
    turns = event_rows(result, "scoping_turn")
    assert [row["status"] for row in turns] == ["EXECUTED", "EXECUTED", "REJECTED", "ACCEPTED"]
    assert event_rows(result, "scoping_result")[0]["physical_reads"] == 1


async def test_native_scoping_handoff_replays_tool_results(tmp_path, monkeypatch, fake_docker):
    class NativeModel(Model):
        def __init__(self):
            super().__init__([])
            self.messages = []

        async def propose_tools(self, role, instructions, messages, tools):
            if role == "diagnosis.general":
                return await super().propose_tools(role, instructions, messages, tools)
            from json import loads
            self.messages.append((list(messages), tools))
            payload = loads(messages[-1]["content"])
            if len(self.messages) == 1:
                assert "read_network" in {item["function"]["name"] for item in tools}
                name, args = "read_network", BGP_READ
            else:
                assert messages[-2]["role"] == "tool"
                assert messages[-2]["tool_call_id"] == "call-1"
                evidence = payload["context_pack"]["evidence_summary"][0]
                name, args = "return_result", {
                    "summary": "A peer was observed.",
                    "evidence_refs": [evidence["evidence_id"]],
                    "unresolved": ["Peer path remains unknown."],
                }
            return {"role": "assistant", "content": None, "reasoning_content": "reasoning",
                    "tool_calls": [{"id": f"call-{len(self.messages)}", "type": "function",
                                    "function": {"name": name, "arguments": dumps(args)}}]}

    model = NativeModel()
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model)
    assert model.messages[1][0][-3]["reasoning_content"] == "reasoning"
    assert model.first_gda["context_pack"]["scoping_result"]["summary"] == "A peer was observed."
    assert event_rows(result, "scoping_result")[0]["physical_reads"] == 1


async def test_bgp_initial_handoff_and_query_reuse(tmp_path, monkeypatch, fake_docker):
    def finish(payload):
        pack = payload["context_pack"]
        (evidence,) = pack["evidence_summary"]
        assert evidence["fact"]["peers"][0]["peer"] == "192.0.2.2"
        return {
            "return_result": {
                "summary": "CE's BGP summary identifies a peer at 192.0.2.2.",
                "evidence_refs": [evidence["evidence_id"]],
                "observation_refs": [evidence["observation_id"]],
                "unresolved": ["Whether the peer exchanged a route covering 203.0.113.78."],
            }
        }

    def first_gda(payload):
        assert any("exec" in call and call[-1] == BGP_CLI for call in fake_docker.calls())
        assert not any(row.get("text") for row in payload.get("previously_delivered_windows", []))
        assert payload["context_pack"]["evidence_summary"][0]["fact"].get("kind") != "raw_cli"
        return EMPTY_TURN | {"action": {"kind": "READ_NETWORK", "request": BGP_READ}}

    def reused(payload):
        assert payload["admission_feedback"] is None
        assert payload["context_pack"]["read_feedback"]["reused"] is True
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "The existing sample already covers the peer inventory."}}

    model = Model([{"read_network": BGP_READ}, finish], [first_gda, reused])
    app, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    assert model.roles == ["diagnosis.scoping"] * 3 + ["diagnosis.general"] * 2
    payload = model.first_gda
    pack = payload["context_pack"]
    assert QUESTION == pack["question"]
    assert set(pack["inventory_devices"]) == {"CE", "ISP", "ORIGIN", "CLIENT", "SERVER"}
    assert pack["task_constraints"]["readable_devices"] == ["CE", "ISP"]
    assert "ORIGIN" in pack["task_constraints"]["denied_read_devices"]
    assert pack["investigation_scope"]["observation_targets"] == ["CE"]
    assert pack["investigation_scope"]["fault_search_targets"] == ["CE"]
    assert pack["task_constraints"]["excluded_fault_targets"] == ["ISP"]
    assert pack["device_platforms"] == {"CE": "frr", "ISP": "frr"}
    assert pack["device_capabilities"]["CE"][READ_BGP_PEER_STATUS] == "SUPPORTED"
    assert pack["remaining_budget"]["NETWORK_READ"] == 6  # One probe, one observation.
    assert payload["remaining_llm_calls"] == pack["remaining_budget"]["LLM_CALL"] == 13
    assert pack["evidence_summary"][0]["fact"]["peers"][0]["state"] == "Established"
    assert "raw_text" not in pack["evidence_summary"][0]["fact"]
    [relation] = pack["network_context"]["relevant_relations"]
    assert relation["relation"]["relation_type"] == "BGP_PEER_ON_DEVICE"
    assert pack["scoping_result"]["summary"].startswith("CE's BGP summary")
    assert pack["scoping_result"]["unresolved"]
    assert event_rows(result, "scoping_started")[0]["parent_action_id"] is None
    assert event_rows(result, "scoping_result")[0]["physical_reads"] == 1
    assert sum("exec" in call for call in fake_docker.calls()) == 2
    assert not event_rows(result, "diagnosis_read")
    wire = dumps(payload)
    assert all(item not in wire for item in (SECRET, LAB, "203.0.113.0/24", "inject_fault"))
    with store.transaction(write=False) as tx:
        obs = tx.observations(result.case_id)
        assert [row.initiator for row in obs] == ["diagnosis.scoping"]
        assert obs[0].observation_id == pack["scoping_result"]["observation_refs"][0]
        assert (
            tx.evidence(result.case_id)[0].evidence_id == pack["evidence_summary"][0]["evidence_id"]
        )
        assert tx.scoping_results(result.case_id)[0].goal.mode == "INITIAL_SCOPE"
        assert tx.inventories(result.case_id)[0].devices == set(pack["inventory_devices"])
    calls, docker_calls = list(model.roles), fake_docker.calls()
    recovered = await app.recover_diagnosis(result.case_id)
    assert recovered["budgets"]["VERIFICATION"]["pending_leases"] == {}
    assert recovered["budgets"]["VERIFICATION"]["used"]["LLM_CALL"] == 5
    assert model.roles == calls and fake_docker.calls() == docker_calls
    save_capture(tmp_path / "bgp-capture.json", model, result)


async def test_ospf_initial_handoff_with_distinct_actor_receipts(
    tmp_path, monkeypatch, fake_docker
):
    def read_cli(payload):
        pack = payload["context_pack"]
        assert pack["skill_feedback"]["status"] == "LOADED"
        assert any(
            row["skill_id"] == "diagnostic.ospf" and row["content"]
            for row in pack["knowledge_slices"]
        )
        return {"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe the peer state"}}

    def inspect(payload):
        pack = payload["context_pack"]
        assert pack["observation_summary"][0]["normalization_error"] == "RAW_CLI_UNPARSED"
        return {
            "inspect_evidence": {
                "operation": "read",
                "stream": "stdout",
                "line": 1,
                "observation_ids": [pack["read_feedback"]["observation_id"]],
            }
        }

    def retain(payload):
        window = model.tool_feedback["windows"][0]
        assert window["text"] == RAW
        return {"inspect_evidence": {"operation": "retain", "receipt_id": window["receipt_id"]}}

    def finish(payload):
        span = model.tool_feedback["span"]["span_id"]
        return {
            "return_result": {
                "summary": "CE reports OSPF peer 10.0.0.2 in Init/DROther on eth0.",
                "suggested_next_steps": ["Check the peer-side OSPF state."],
                "unresolved": ["Peer-side state and intended parameters."],
                "candidates": [
                    {
                        "source_object": {
                            "object_type": "INTERFACE",
                            "identity": {
                                "device": "CE",
                                "name": "eth0",
                            },
                        },
                        "target_object": {"object_type": "DEVICE", "identity": {"device": "ISP"}},
                        "relation_type": "OSPF_PEER_LEAD",
                        "interpretation": "The local OSPF peer may correspond to ISP.",
                        "conditions": ["Confirm the peer's identity independently."],
                        "span_refs": [span],
                    }
                ],
            }
        }

    def load_adjacency(payload):
        pack = payload["context_pack"]
        assert not pack.get("knowledge_slices")
        return {"load_skill": {"skill_id": "diagnostic.ospf", "section": "adjacency"}}

    delivered = []

    def inspect_handoff(payload):
        pack = payload["context_pack"]
        assert "evidence_access_feedback" not in pack
        assert all("raw_text" not in row["fact"] for row in pack["evidence_summary"])
        [span] = pack["scoping_result"]["span_refs"]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "inspect", "ref": span,
        }}}

    def finish_diagnosis(payload):
        [window] = payload["context_pack"]["evidence_access_feedback"]["windows"]
        assert window["text"] == RAW
        delivered.append(window)
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "The other side is unobserved."}}

    model = Model(
        [load_adjacency, read_cli, inspect, retain, finish],
        [inspect_handoff, finish_diagnosis],
    )
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model, protocol="ospf")
    assert model.roles == ["diagnosis.scoping"] * 6 + ["diagnosis.general"] * 2
    pack = model.first_gda["context_pack"]
    [window] = delivered
    assert pack["evidence_summary"]
    assert not pack["finding_summary"]
    assert not pack.get("knowledge_slices")
    assert any(
        row["skill_id"] == "diagnostic.ospf" and not row.get("loaded_sections")
        for row in pack["skill_catalog"]
    )
    assert not pack["network_context"]["relevant_relations"]
    assert "OSPF_PEER_LEAD" in dumps(pack["network_context"]["relation_groups"])
    assert pack["scoping_result"]["unresolved"]
    assert pack["scoping_result"]["outcome"] == "PARTIAL"
    assert pack["scoping_result"]["summary"].startswith("CE reports OSPF peer")
    assert pack["scoping_result"]["suggested_next_steps"] == ["Check the peer-side OSPF state."]
    assert "candidates" not in pack["scoping_result"]
    [delivery] = event_rows(result, "scoping_diagnosis_context")
    [candidate_id] = delivery["candidate_refs"]
    from anthill.contracts.scoping import result_candidates
    with SQLiteDomainStore(tmp_path / "case.db").transaction(write=False) as tx:
        [returned] = tx.scoping_results(result.case_id)
        [(saved_id, candidate)] = result_candidates(returned)
    assert saved_id == candidate_id
    assert list(candidate.span_refs) == delivery["span_refs"]
    deliveries = event_rows(result, "evidence_window_delivered")
    child_deliveries = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general_deliveries = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert len(general_deliveries) == 2  # automatic handoff and selected span
    general_delivery = general_deliveries[-1]
    assert len(child_deliveries) == 2  # automatic echo and explicit inspection
    child_delivery = child_deliveries[-1]
    assert child_delivery["observation_id"] == general_delivery["observation_id"]
    assert child_delivery["receipt_id"] != general_delivery["receipt_id"]
    assert event_rows(result, "scoping_knowledge_delivered")
    assert Counter(call[-1] for call in fake_docker.calls() if "exec" in call) == {CLI: 1}
    with store.transaction(write=False) as tx:
        assert tx.evidence(result.case_id) and not tx.findings(result.case_id)
        (span,) = tx.spans(result.case_id)
        (observation,) = tx.observations(result.case_id)
        assert span.retained_by == child_delivery["actor"]
        assert span.observation_id == window["observation_id"] == observation.observation_id
        assert observation.normalization_error == "RAW_CLI_UNPARSED"
    save_capture(tmp_path / "ospf-capture.json", model, result)


@pytest.mark.parametrize("enabled", [False, True])
async def test_probe_runs_without_context_need_and_toggle(
    tmp_path, monkeypatch, fake_docker, enabled
):
    monkeypatch.setattr("anthill.case.scoping.seed_initial_scoping", lambda *a, **kw: None)

    async def unexpected_discovery(**kwargs):
        pytest.fail("There are no deterministic ContextNeeds.")

    monkeypatch.setattr("anthill.case.application.run_context_discovery", unexpected_discovery)
    model = Model([{"return_result": {"summary": "No queried state", "unresolved": ["Runtime"]}}])
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        limits=InitialScopingLimits() if enabled else None,
        discovery_reads=0,
        question="A baseline observation on CE has changed.",
    )
    assert not event_rows(result, "scoping_approved")[0]["context_need_seeds"]
    assert event_rows(result, "capability_probe")[0]["probed_devices"] == ["CE"]
    pack = model.first_gda["context_pack"]
    assert pack["device_capabilities"]["CE"][READ_BGP_PEER_STATUS] == "SUPPORTED"
    assert "findings" not in pack.get("scoping_result", {})
    assert bool(event_rows(result, "scoping_result")) is enabled
    assert model.roles.count("diagnosis.scoping") == 1 + int(enabled)
    assert sum("exec" in call for call in fake_docker.calls()) == 1


async def test_explicit_out_of_domain_skill_load_is_advisory(tmp_path, monkeypatch, fake_docker):
    def request_skill(payload):
        pack = payload["context_pack"]
        assert not pack.get("knowledge_slices")
        return EMPTY_TURN | {"action": {"kind": "LOAD_SKILL", "request": {
            "skill_id": "diagnostic.ospf", "purpose": "Compare another protocol mechanism",
        }}}

    def check_skill(payload):
        pack = payload["context_pack"]
        assert pack["skill_feedback"]["status"] == "LOADED"
        assert pack["skill_feedback"]["applicability_status"] == "PROTOCOL_UNSCOPED"
        assert any(row["skill_id"] == "diagnostic.ospf" for row in pack["knowledge_slices"])
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "No device evidence."}}

    model = Model([], [request_skill, check_skill], interpret_domains=("bgp",))
    _, store, _ = await run(
        tmp_path, monkeypatch, fake_docker, model,
        limits=None, discovery_reads=0, probe=False,
    )
    assert not any("exec" in call for call in fake_docker.calls())
    with store.transaction(write=False) as tx:
        assert not tx.observations("case:initial")
        assert not tx.evidence("case:initial")


async def test_failed_read_and_empty_context_still_start_gda(tmp_path, monkeypatch, fake_docker):
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=InitialScopingLimits(max_no_progress=1),
        exec_responses={"stderr": "daemon not available", "code": 2},
    )
    pack = model.first_gda["context_pack"]
    assert pack["observation_summary"][0]["status"] != "SUCCEEDED"
    assert pack["observation_summary"][0]["error_code"] == pack["scoping_result"]["stop_reason"]
    assert pack["scoping_result"]["outcome"] == "BLOCKED"
    assert pack["scoping_result"]["limitations"]
    assert not pack["evidence_summary"]
    with store.transaction(write=False) as tx:
        assert not tx.evidence(result.case_id)
        assert len(tx.observations(result.case_id)) == 1


async def test_permission_failures_do_not_dispatch(tmp_path, monkeypatch, fake_docker):
    def bad_command(payload):
        assert payload["admission_feedback"]["code"] == "TOOL_NOT_ADMITTED"
        return {"read_cli": {"device": "CE", "command": "configure terminal", "purpose": "Denied"}}

    def reject_summary(payload):
        assert payload["admission_feedback"]["code"] == "MODE_SWITCH_OR_WRITE_DENIED"
        return {
            "return_result": {
                "summary": "Fabricated topology.",
                "observation_refs": ["obs:fake"],
                "unresolved": ["State"],
            }
        }

    model = Model(
        [
            {"load_skill": {"skill_id": "diagnostic.ospf", "section": "adjacency"}},
            {"read_cli": {"device": "ORIGIN", "command": CLI, "purpose": "Unauthorized"}},
            bad_command,
            reject_summary,
        ]
    )
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=InitialScopingLimits(max_no_progress=3),
    )
    assert not any("exec" in row for row in fake_docker.calls())
    assert (
        event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_INVALID_OBSERVATION_REF"
    )
    assert not model.first_gda["context_pack"].get("observation_summary")
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id) and not tx.findings(result.case_id)


@pytest.mark.parametrize(
    "reads, expected",
    [
        (2, "NO_SAFE_READ_SCOPE"),
        (8, "SCOPING_MODEL_TURN_LIMIT"),
    ],
)
async def test_physical_budget_and_model_turn_limits(
    tmp_path,
    monkeypatch,
    fake_docker,
    reads,
    expected,
):
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        reads=reads,
        limits=InitialScopingLimits(max_turns=1, max_no_progress=1),
    )
    if reads == 2:
        assert event_rows(result, "initial_scoping_skipped")[0]["reason"] == expected
        assert model.first_gda["remaining_llm_calls"] == 15
    else:
        scoping = event_rows(result, "scoping_result")[0]
        assert scoping["stop_reason"] == expected
        assert scoping["physical_reads"] == 1
        assert model.first_gda["remaining_llm_calls"] == 14
    assert model.first_gda["context_pack"]["remaining_budget"]["NETWORK_READ"] >= 2


async def test_scoping_reserves_global_model_calls(tmp_path, monkeypatch, fake_docker):
    model = Model([])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, call_limit=4)
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "DIAGNOSIS_MODEL_CALL_RESERVED"
    assert model.first_gda["remaining_llm_calls"] == 3


async def test_scoping_local_deadline_hands_off(tmp_path, monkeypatch, fake_docker):
    async def slow(_):
        await sleep(5)
        pytest.fail("The local Scoping deadline should cancel this call.")

    model = Model([slow])
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        probe=False,
        limits=InitialScopingLimits(seconds=0.05),
    )
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_DEADLINE"
    assert model.first_gda["remaining_llm_calls"] == 14


async def test_case_deadline_is_not_restarted_after_scoping(tmp_path, monkeypatch, fake_docker):
    async def slow(_):
        await sleep(8)
        pytest.fail("The Case deadline should cancel this call.")

    model = Model([slow])
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        probe=False,
        wall_seconds=3,
        expect_gda=False,
    )
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_DEADLINE"
    assert event_rows(result, "diagnosis_stopped")[0]["stop_code"] == "LLM_CASE_DEADLINE"
    assert model.roles == ["diagnosis.scoping"] * 2


async def test_deterministic_discovery_cost_and_material_carry_forward(
    tmp_path,
    monkeypatch,
    fake_docker,
):
    def finish(payload):
        assert payload["admission_feedback"] is None
        assert payload["context_pack"]["evidence_summary"]
        return {"return_result": {"summary": "Use current peer evidence.", "unresolved": ["RIB"]}}

    model = Model([{"read_network": BGP_READ}, finish], interpret_domains=("bgp",),
                  context_needs=({
                      "kind": "LOGICAL_RELATION", "answer_target": "BGP_PEER_LEAD",
                      "question": "Which BGP peers does CE report?", "purpose": "Identify peer leads.",
                      "related_object_hints": ["CE"], "related_symptom_indices": [0],
                  },))
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model)
    pack = model.first_gda["context_pack"]
    assert pack["discovery_feedback"]
    assert pack["remaining_budget"]["NETWORK_READ"] == 6
    assert pack["scoping_result"]["physical_reads"] == 0
    assert not event_rows(result, "scoping_read")
    assert sum("exec" in call for call in fake_docker.calls()) == 2


@pytest.mark.parametrize("device", ["ORIGIN", "ISP"])
async def test_host_scope_pivot_after_initial_scoping(tmp_path, monkeypatch, fake_docker, device):
    def revise(payload):
        context = payload["context_pack"]
        scope = context["investigation_scope"]
        assert scope["observation_targets"] == ["CE"]
        return EMPTY_TURN | {
            "action": {
                "kind": "REVISE_SCOPE",
                "base_revision": scope["revision"],
                "proposed_targets": [{"device": device}],
                "rationale": "Compare the upstream device.",
            }
        }

    def delegate(payload):
        scope = payload["context_pack"]["investigation_scope"]
        if device == "ORIGIN":
            assert scope["observation_targets"] == ["CE"]
            return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "Upstream access was denied."}}
        assert scope["observation_targets"] == ["CE", "ISP"]
        assert scope["fault_search_targets"] == ["CE"]
        return EMPTY_TURN | {
            "action": {
                "kind": "DELEGATE_SCOPING",
                "goal": {
                    "objective": "Identify the upstream side of the dependency.",
                    "known_objects": [{"object_type": "DEVICE", "identity": {"device": "ISP"}}],
                    "structural_unknowns": ["Where does the dependency terminate?"],
                    "boundary_devices": ["ISP"],
                },
            }
        }

    def stop(payload):
        assert payload["context_pack"]["scoping_result"]["goal"]["objective"] == "Identify the upstream side of the dependency."
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "Upstream dependencies remain unverified."}}

    partial = {"return_result": {"summary": "No runtime result.", "unresolved": ["State"]}}
    model = Model([partial, partial], [revise, delegate, stop])
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model, probe=False)
    with store.transaction(write=False) as tx:
        committed = tx.scoping_results(result.case_id)
        assert [row.goal.mode for row in committed] == (
            ["INITIAL_SCOPE"] if device == "ORIGIN" else ["INITIAL_SCOPE", "SCOPE_REVISIT"]
        )
        assert tx.scope(result.case_id).fault_search_targets == {"CE"}


@pytest.mark.parametrize("raw", ["", RAW])
async def test_raw_only_fallback_respects_output_and_access_policy(
    tmp_path,
    monkeypatch,
    fake_docker,
    raw,
):
    def inspect_raw(payload):
        pack = payload["context_pack"]
        assert "evidence_access_feedback" not in pack
        (observation,) = pack["observation_summary"]
        assert pack["evidence_summary"]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "read", "observation_ids": [observation["observation_id"]],
            "stream": "stdout", "line": 1,
        }}}

    def after_read(payload):
        assert payload["context_pack"]["evidence_access_feedback"]["windows"][0]["text"] == raw
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "More investigation is needed."}}

    model = Model(
        [{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}],
        [inspect_raw, after_read] if raw else None,
    )
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=InitialScopingLimits(max_turns=1),
        exec_responses={"stdout": raw},
    )
    pack = model.first_gda["context_pack"]
    assert "evidence_access_feedback" not in pack
    assert pack["evidence_summary"] and not pack["finding_summary"]
    if raw:
        assert pack["scoping_result"]["outcome"] == "PARTIAL"
        assert len(event_rows(result, "evidence_window_delivered")) == 2  # automatic and explicit GDA reads
    else:
        assert "RAW_CLI_EMPTY_STDOUT" in pack["scoping_result"]["limitations"]
        assert not event_rows(result, "evidence_window_delivered")
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert not tx.spans(result.case_id)


async def test_handoff_model_failure_does_not_register_delivery(tmp_path, monkeypatch, fake_docker):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    class FailingModel(Model):
        async def propose_tools(self, role, instructions, messages, tools):
            if role == "diagnosis.general":
                from json import loads
                self.first_gda = loads(messages[-1]["content"])
                assert self.first_gda["previously_delivered_windows"][0]["text"] == RAW
                raise ModelCallFailed("simulated transport failure")
            return await super().propose_tools(role, instructions, messages, tools)

    model = FailingModel([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        limits=InitialScopingLimits(max_turns=1, max_raw_bytes=0),
        expected_status=CaseStatus.FAILED,
    )
    assert not event_rows(result, "evidence_window_delivered")
    assert not event_rows(result, "scoping_diagnosis_context")
    with store.transaction(write=False) as tx:
        assert tx.observations(result.case_id)


async def test_handoff_rejects_evidence_changed_before_dispatch(tmp_path, monkeypatch, fake_docker):
    import sqlite3

    from anthill.case.evidence_access import EvidenceAccess

    original = EvidenceAccess.revalidate_detached
    checked = []

    def change_before_validation(access, state, *args):
        if access.actor.startswith("diagnosis.general:"):
            observation_id = state[2][1].root.observation_ids[0]
            with access.store.transaction(write=False) as tx:
                observation = next(row for row in tx.observations("case:initial")
                                   if row.observation_id == observation_id)
            changed = observation.model_copy(update={"payload": observation.payload | {"state_epoch": "changed"}})
            with sqlite3.connect(access.store.path) as db:
                db.execute("UPDATE observations SET payload = ? WHERE case_id = ? AND observation_id = ?",
                           (changed.model_dump_json(), observation.case_id, observation_id))
            result = original(access, state, *args)
            checked.append(result)
            return result
        return original(access, state, *args)

    monkeypatch.setattr(EvidenceAccess, "revalidate_detached", change_before_validation)
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, _, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        limits=InitialScopingLimits(max_turns=1, max_raw_bytes=0),
    )
    assert len(checked) == 1
    assert checked[0][0]["status"] == "REJECTED"
    assert checked[0][0]["code"] == "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"
    assert checked[0][1] == {}
    assert RAW not in dumps(model.first_gda)
    assert not event_rows(result, "evidence_window_delivered")


async def test_host_raw_access_restriction_survives_handoff(tmp_path, monkeypatch, fake_docker):
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        raw_allowed=False,
        limits=InitialScopingLimits(max_turns=1),
    )
    pack = model.first_gda["context_pack"]
    assert "evidence_access_feedback" not in pack
    assert not event_rows(result, "evidence_window_delivered")
    assert "MODEL_RAW_OUTPUT_NOT_AUTHORIZED" in pack["scoping_result"]["limitations"]
    assert RAW not in dumps(model.first_gda)


async def test_zero_case_read_budget_skips_initial_model(tmp_path, monkeypatch, fake_docker):
    model = Model([])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, reads=0)
    assert event_rows(result, "initial_scoping_skipped")[0]["reason"] == "NO_SAFE_READ_SCOPE"
    assert model.roles == ["diagnosis.scoping", "diagnosis.general"]
    assert not any("exec" in row for row in fake_docker.calls())


@pytest.mark.parametrize("disable", [False, True])
def test_live_cli_scoping_toggle(tmp_path, monkeypatch, fake_docker, capsys, disable):
    from test_diagnose_entry import diagnose_args

    from anthill.entrypoints.cli import main

    model = Model([{"return_result": {"summary": "No runtime result.", "unresolved": ["State"]}}])
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": _peer_summary()}})
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setattr(
        "anthill.entrypoints.bootstrap.OpenAIStructuredModel", lambda *a, **k: model
    )
    args = diagnose_args(tmp_path, dotenv, question=QUESTION) + [
        "--live-agents",
        "--state-db",
        str(tmp_path / "cli-state.db"),
    ]
    if disable:
        args.append("--no-initial-scoping")
    assert main(args) == 0
    assert '"status": "ABSTAINED"' in capsys.readouterr().out
    assert model.roles == ["diagnosis.scoping"] * (1 if disable else 2) + ["diagnosis.general"]
    assert model.first_gda["context_pack"]["device_capabilities"]["CE"]
    assert sum("exec" in call for call in fake_docker.calls()) == 1


async def test_cached_probe_results_are_reused(tmp_path, monkeypatch, fake_docker):
    connect = LabEnvironment.connect

    async def with_cached_capabilities(environment):
        session = await connect(environment)
        return replace(
            session,
            topology=ContainerlabTopology(
                session.topology.lab_name,
                session.topology.devices,
                device_capabilities={
                    "CE": {
                        operation: "SUPPORTED"
                        for operation in (
                            READ_BGP_PEER_STATUS,
                            "READ_BGP_PEER",
                            "READ_BGP_ROUTE",
                        )
                    }
                },
            ),
        )

    monkeypatch.setattr(LabEnvironment, "connect", with_cached_capabilities)
    model = Model([])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, limits=None)
    assert not event_rows(result, "capability_probe")[0]["probed_devices"]
    assert model.first_gda["context_pack"]["device_capabilities"]["CE"]
    assert not any("exec" in row for row in fake_docker.calls())


async def test_scoping_raw_budget_keeps_gda_handoff_available(tmp_path, monkeypatch, fake_docker):
    def inspect(payload):
        read = payload["context_pack"]["read_feedback"]
        return {
            "inspect_evidence": {
                "operation": "read",
                "observation_ids": [read["observation_id"]],
                "stream": "stdout",
                "line": 1,
            }
        }

    def stop(payload):
        assert model.tool_feedback["code"] == (
            "MODEL_RAW_BYTES_EXHAUSTED"
        )
        return {"return_result": {"summary": "Raw budget reached.", "unresolved": ["Peer state"]}}

    def general_read(payload):
        pack = payload["context_pack"]
        assert "evidence_access_feedback" not in pack
        (observation,) = pack["observation_summary"]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "read", "observation_ids": [observation["observation_id"]],
            "stream": "stdout", "line": 1,
        }}}

    def general_stop(payload):
        assert payload["context_pack"]["evidence_access_feedback"]["windows"][0]["text"] == RAW
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "More investigation is needed."}}

    model = Model(
        [
            {"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
            inspect,
            stop,
        ],
        [general_read, general_stop],
    )
    _, _, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=InitialScopingLimits(max_raw_bytes=0),
    )
    assert model.first_gda["context_pack"]["evidence_summary"]
    assert "evidence_access_feedback" not in model.first_gda["context_pack"]
    assert "MODEL_RAW_BYTES" not in event_rows(result, "scoping_result")[0]["budget_used"]
    deliveries = event_rows(result, "evidence_window_delivered")
    assert len(deliveries) == 2  # automatic handoff and explicit GDA read
    assert all(row["actor"].startswith("diagnosis.general:") for row in deliveries)


@pytest.mark.parametrize("basis", ["candidate", "observation", "advice"])
async def test_zero_remaining_reads_projects_each_scoping_return(
    tmp_path, monkeypatch, fake_docker, basis,
):
    original_discover = VerificationCaseApplication._discover

    async def discover_then_exhaust(self, **kwargs):
        discovery = await original_discover(self, **kwargs)
        budget = kwargs["budget"]
        request = {BudgetResource.NETWORK_READ: budget.available(BudgetResource.NETWORK_READ)}
        budget.reserve("fixture:prior-case-reads", request)
        budget.commit("fixture:prior-case-reads", request)
        return discovery

    monkeypatch.setattr(VerificationCaseApplication, "_discover", discover_then_exhaust)

    def submit_invalid(payload):
        assert payload["remaining_network_reads"] == 0
        assert payload["context_pack"]["remaining_budget"]["NETWORK_READ"] == 0
        assert payload["context_pack"]["authorized_investigation"][
            "network_read_operations_by_device"
        ] == {"CE": [READ_BGP_PEER_STATUS]}
        return {"return_result": {
            "summary": "A return with fabricated references is rejected.",
            "evidence_refs": ["ev:invalid"],
            "observation_refs": ["obs:invalid"],
            "unresolved": ["Which peer?"],
        }}

    def submit_corrected(payload):
        feedback = payload["admission_feedback"]
        assert [row["invalid_refs"] for row in feedback["issues"]] == [
            ["ev:invalid"], ["obs:invalid"],
        ]
        [evidence] = payload["context_pack"]["evidence_summary"]
        response = {
            "summary": "CE investigation handoff.",
            "suggested_next_steps": ["Verify the direction of route exchange."],
            "unresolved": [],
        }
        if basis == "candidate":
            response["candidates"] = [{
                "source_object": {"object_type": "DEVICE", "identity": {"device": "CE"}},
                "target_object": {"object_type": "DEVICE", "identity": {"device": "ISP"}},
                "relation_type": "CE_PEER_CANDIDATE",
                "interpretation": "The local peer may correspond to ISP.",
                "conditions": ["Confirm device identity."],
                "evidence_refs": [evidence["evidence_id"]],
            }]
        elif basis == "observation":
            response["observation_refs"] = [evidence["observation_id"]]
        return {"return_result": response}

    model = Model([submit_invalid, submit_corrected], interpret_domains=("bgp",), context_needs=({
        "kind": "LOGICAL_RELATION", "answer_target": "BGP_PEER_LEAD",
        "question": "Which BGP peers does CE report?", "purpose": "Identify peer leads.",
        "related_object_hints": ["CE"], "related_symptom_indices": [0],
    },))
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, reads=4)
    [committed] = event_rows(result, "scoping_result")
    assert committed["physical_reads"] == 0
    assert committed["outcome"] == ("BLOCKED" if basis == "advice" else "ANSWERED")
    delivered = model.first_gda["context_pack"]["scoping_result"]
    assert delivered["summary"] == "CE investigation handoff."
    assert delivered["suggested_next_steps"] == ["Verify the direction of route exchange."]
    [handoff] = event_rows(result, "scoping_diagnosis_context")
    assert bool(handoff["candidate_refs"]) == (basis == "candidate")
    assert bool(handoff["observation_refs"]) == (basis == "observation")
