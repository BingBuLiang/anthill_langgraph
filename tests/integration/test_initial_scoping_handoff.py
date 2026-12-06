"""Verify the first StructuredModel input through the Case Application."""

from asyncio import CancelledError, sleep, to_thread
from collections import Counter
from inspect import isawaitable
from json import dumps

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import ValidationError
from test_diagnose_entry import LAB, _peer_summary, scenario, write_dotenv
from test_p4_a_2_vertical_slices import event_rows

from anthill.case import application as case_application
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.scoping_runner import _ScopingPass
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
from anthill.network.containerlab import DockerExecTransport
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.environment import LabEnvironment
from anthill.network.frr import READ_BGP_PEER_STATUS
from anthill.network.raw_outputs import RawOutputError, RawOutputStore

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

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
DEFAULT_LIMITS = ScopingLimits(case_reserve=())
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
        self.tool_result = None
        self.native_tools = []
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
                from gda_fixtures import native_reasoning_delta
                delta = native_reasoning_delta(payload, result)
                if delta:
                    self.pending_general.append(("submit_reasoning_update", delta))
                name = action.pop("kind").lower()
                self.pending_general.append((name, action))
            name, args = self.pending_general.pop(0)
            if name in {"read_network", "load_skill"}:
                args = args["request"]
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "turn", "type": "function", "function": {
                    "name": name, "arguments": dumps(args)},
            }]}
        self.native_tools.append({row["function"]["name"] for row in tools})
        self.tool_result = next((loads(row["content"]) for row in reversed(messages[:-1])
                                 if row.get("role") == "tool"), {})
        self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
            for row in reversed(messages[:-1]) if row.get("role") == "tool"
            and loads(row["content"]).get("evidence_access_feedback") is not None), None)
        self.roles.append(role)
        self.structured_turns.append(payload)
        proposal = next(self.scoping)
        result = proposal(payload) if callable(proposal) else proposal
        result = await result if isawaitable(result) else result
        if "kind" in result:
            actions = [(result["kind"].lower(), {key: value for key, value in result.items() if key != "kind"})]
        else:
            actions = [(name, {"request": args} if name == "inspect_evidence" else args)
                       for name, args in result.items()]
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call-{len(self.structured_turns)}" if len(actions) == 1 else f"batch-{index}",
            "type": "function", "function": {"name": name, "arguments": dumps(args)},
        } for index, (name, args) in enumerate(actions)]}

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        if role == "diagnosis.scoping":
            proposal = {
                "seed_hints": ["CE"],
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
        scoping_limits=limits or ScopingLimits(max_calls=0, case_reserve=()),
        wall_time_seconds=wall_seconds,
        allow_model_raw_output=raw_allowed,
        quotas={BudgetResource.NETWORK_READ: reads, BudgetResource.LLM_CALL: call_limit},
    )
    if question is None:
        question = (
            "CE is behaving unexpectedly." if model.context_needs else QUESTION
        ) if protocol == "bgp" else "OSPF adjacency on CE is stuck before Full."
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


async def test_read_limit_preserves_lookup_and_denies_acquisition(tmp_path, monkeypatch, fake_docker):
    def finish(payload):
        assert payload["remaining_resources"]["NETWORK_READ"] == 0
        assert model.tool_result["feedback"]["stage"] == "HOST_ADMISSION"
        return {"return_result": {"unresolved": ["Peer path"]}}

    different = {**BGP_READ, "scope": {"vrf": "other", "afi_safi": "ipv4"}}
    model = Model([{"read_network": BGP_READ}, {"read_network": BGP_READ},
                   {"read_network": different}, finish])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model,
                             limits=ScopingLimits(max_reads=1, case_reserve=()))
    turns = event_rows(result, "scoping_tool_result")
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
            self.messages.append((list(messages), tools))
            if len(self.messages) == 1:
                assert "read_network" in {item["function"]["name"] for item in tools}
                name, args = "read_network", BGP_READ
            else:
                assert messages[-2]["role"] == "tool"
                assert messages[-2]["tool_call_id"] == "call-1"
                name, args = "return_result", {
                    "summary": "A peer was observed.",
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
                "unresolved": ["Whether the peer exchanged a route covering 203.0.113.78."],
            }
        }

    def first_gda(payload):
        assert any("exec" in call and call[-1] == BGP_CLI for call in fake_docker.calls())
        assert not any(row.get("text") for row in payload.get("evidence_working_set", []))
        assert payload["context_pack"]["evidence_summary"][0]["fact"].get("kind") != "raw_cli"
        return EMPTY_TURN | {"action": {"kind": "READ_NETWORK", "request": BGP_READ}}

    def reused(payload):
        assert payload["admission_feedback"] is None
        assert payload["context_pack"]["read_feedback"]["reused"] is True
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "The existing sample already covers the peer inventory."}}

    model = Model([{"read_network": BGP_READ}, finish], [first_gda, reused])
    app, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    assert model.roles == ["diagnosis.scoping"] * 2 + ["diagnosis.general"] * 2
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
    assert not pack.get("device_capabilities", {}).get("CE", {}).get(READ_BGP_PEER_STATUS)
    assert pack["remaining_budget"]["NETWORK_READ"] == 7
    assert payload["remaining_llm_calls"] == pack["remaining_budget"]["LLM_CALL"] == 14
    assert pack["evidence_summary"][0]["fact"]["peers"][0]["state"] == "Established"
    assert "raw_text" not in pack["evidence_summary"][0]["fact"]
    [relation] = pack["topology"]["edges"]
    assert relation["relation_type"] == "BGP_PEER_ON_DEVICE"
    assert pack["scoping_result"]["summary"].startswith("CE's BGP summary")
    assert pack["scoping_result"]["unresolved"]
    assert event_rows(result, "scoping_started")[0]["parent_action_id"] is None
    assert event_rows(result, "scoping_result")[0]["physical_reads"] == 1
    assert sum("exec" in call for call in fake_docker.calls()) == 1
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
    assert recovered["budgets"]["VERIFICATION"]["used"]["LLM_CALL"] == 4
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
                "observation_ids": [pack["observation_summary"][0]["observation_id"]],
            }
        }

    stable_source = {}

    def save_interface(payload):
        [window] = payload["evidence_working_set"]
        source = f"receipt:{window['receipt_id']}"
        stable_source["source"] = source
        return {"submit_topology_update": {"objects": [{
            "ref": "interface", "object_type": "INTERFACE",
            "identity": {"device": "CE", "name": "eth0"}, "basis_refs": [source],
        }]}}

    def finish(payload):
        [interface] = payload["context_pack"]["topology"]["nodes"]
        assert interface["object"]["identity"]["name"] == "eth0"
        return {"return_result": {
            "summary": "CE reports OSPF peer 10.0.0.2 in Init/DROther on eth0. Check the peer-side state.",
            "unresolved": ["Peer-side state and intended parameters."],
        }}

    def load_adjacency(payload):
        pack = payload["context_pack"]
        assert not pack.get("knowledge_slices")
        return {"load_skill": {"skill_id": "diagnostic.ospf", "section": "adjacency"}}

    delivered = []

    def inspect_handoff(payload):
        pack = payload["context_pack"]
        assert "evidence_access_feedback" not in pack
        assert all("raw_text" not in row["fact"] for row in pack["evidence_summary"])
        [observation] = pack["scoping_result"]["observation_refs"]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "inspect", "ref": observation,
        }}}

    def finish_diagnosis(payload):
        [window] = payload["evidence_working_set"]
        assert window["text"] == RAW
        delivered.append(window)
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "The other side is unobserved."}}

    model = Model(
        [load_adjacency, read_cli, inspect, save_interface, finish],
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
    assert not pack.get("topology", {}).get("edges")
    assert not pack.get("leads")
    assert pack["scoping_result"]["unresolved"]
    assert pack["scoping_result"]["outcome"] == "PARTIAL"
    assert pack["scoping_result"]["summary"].startswith("CE reports OSPF peer")
    with SQLiteDomainStore(tmp_path / "case.db").transaction(write=False) as tx:
        [returned] = tx.scoping_results(result.case_id)
        assert not returned.lead_refs and not tx.context(result.case_id).leads
        [node] = tx.topology(result.case_id).nodes.values()
        [source] = node.sources[0].refs
        assert source.startswith("receipt:")
        assert any(row["receipt_id"] == source.removeprefix("receipt:")
                   and row["observation_id"] in returned.observation_refs
                   for row in event_rows(result, "evidence_window_delivered"))
    deliveries = event_rows(result, "evidence_window_delivered")
    child_deliveries = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general_deliveries = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert len(general_deliveries) == 1  # the ordinary inspect reuses the handoff
    general_delivery = general_deliveries[-1]
    assert len(child_deliveries) == 1  # explicit inspection reuses the automatic echo
    child_delivery = child_deliveries[-1]
    assert child_delivery["observation_id"] == general_delivery["observation_id"]
    assert child_delivery["receipt_id"] != general_delivery["receipt_id"]
    assert event_rows(result, "scoping_knowledge_delivered")
    assert Counter(call[-1] for call in fake_docker.calls() if "exec" in call) == {CLI: 1}
    with store.transaction(write=False) as tx:
        assert tx.evidence(result.case_id) and not tx.findings(result.case_id)
        assert not tx.spans(result.case_id)
        assert source == f"receipt:{child_delivery['receipt_id']}"
        assert (child_delivery["start_byte"], child_delivery["end_byte"]) == (0, len(RAW.encode()))
        (observation,) = tx.observations(result.case_id)
        [stdout] = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
        assert stdout.digest == child_delivery["blob_digest"]
        assert window["observation_id"] == observation.observation_id
        assert observation.normalization_error == "RAW_CLI_UNPARSED"
    save_capture(tmp_path / "ospf-capture.json", model, result)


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
        limits=None,
    )
    assert not any("exec" in call for call in fake_docker.calls())
    with store.transaction(write=False) as tx:
        assert not tx.observations("case:initial")
        assert not tx.evidence("case:initial")


async def test_failed_read_and_empty_context_still_start_gda(tmp_path, monkeypatch, fake_docker):
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   {"return_result": {"unresolved": ["Peer state"]}}])
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=ScopingLimits(case_reserve=()),
        exec_responses={"stderr": "daemon not available", "code": 2},
    )
    pack = model.first_gda["context_pack"]
    assert pack["observation_summary"][0]["status"] != "SUCCEEDED"
    assert pack["observation_summary"][0]["error_code"] in pack["scoping_result"]["limitations"]
    assert pack["scoping_result"]["stop_reason"] == "RETURN_RESULT"
    assert pack["scoping_result"]["outcome"] == "BLOCKED"
    assert pack["scoping_result"]["limitations"]
    assert not pack["evidence_summary"]
    with store.transaction(write=False) as tx:
        assert not tx.evidence(result.case_id)
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("archive_failure", [False, True])
async def test_scoping_timeout_and_archive_failure_settle_the_dispatched_read(
    tmp_path, monkeypatch, fake_docker, archive_failure,
):
    command = {"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}
    model = Model([command, {"return_result": {"unresolved": ["Adjacency"]}}])
    if archive_failure:
        def fail_archive(*args):
            raise RawOutputError("RAW_OUTPUT_WRITE_FAILED")

        monkeypatch.setattr(RawOutputStore, "put", fail_archive)
    else:
        exec_read_only = DockerExecTransport.exec_read_only

        async def time_out_read(transport, container_id, command, **kwargs):
            previous_timeout = transport.timeout
            transport.timeout = 0.5
            try:
                return await exec_read_only(transport, container_id, command, **kwargs)
            finally:
                transport.timeout = previous_timeout

        monkeypatch.setattr(DockerExecTransport, "exec_read_only", time_out_read)
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        exec_responses={"stdout": RAW} if archive_failure else {"delay": 2},
        expected_status=CaseStatus.FAILED if archive_failure else CaseStatus.ABSTAINED,
        expect_gda=not archive_failure,
    )
    [read] = event_rows(result, "scoping_read")
    assert read["physical_reads"] == 1
    with store.transaction(write=False) as tx:
        case = tx.get(result.case_id)
        [observation] = tx.observations(result.case_id)
        assert not tx.evidence(result.case_id) and case.diagnosis_result is None
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1 and not budget.reservations
        if archive_failure:
            assert observation.raw_archive_status == "FAILED"
            assert not observation.raw_output_refs
            [terminal] = event_rows(result, "diagnosis_stopped")
            assert terminal["stop_code"] == "RAW_OUTPUT_ARCHIVE_FAILED"
        else:
            assert observation.status.value == "TIMED_OUT"
            assert observation.error_code == "COMMAND_TIMEOUT"


@pytest.mark.parametrize("dispatched", [False, True])
async def test_scoping_cancellation_settles_only_dispatched_reads(
    tmp_path, monkeypatch, fake_docker, dispatched,
):
    async def cancel_read(*args, **kwargs):
        raise CancelledError

    if dispatched:
        monkeypatch.setattr(DockerExecTransport, "exec_read_only", cancel_read)
    else:
        monkeypatch.setattr(ContainerlabReadGateway, "_verified_node", cancel_read)
    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    with pytest.raises(CancelledError):
        await run(tmp_path, monkeypatch, fake_docker, model, protocol="ospf")
    store = SQLiteDomainStore(tmp_path / "case.db", read_only=True)
    with store.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == int(dispatched)
        assert not budget.reservations
        assert not tx.observations(case_id) and not tx.evidence(case_id)
        assert not tx.topology(case_id).edges
        events = tx.diagnosis_events(case_id)
        [read] = [row["payload"] for row in events if row["kind"] == "scoping_read_interrupted"]
        assert read["query_dispatched"] is dispatched
        [scoping] = [row["payload"] for row in events if row["kind"] == "scoping_interrupted"]
        assert scoping["stop_reason"] == "CANCELLED"
    assert model.first_gda is None


async def test_permission_failures_do_not_dispatch(tmp_path, monkeypatch, fake_docker):
    def bad_command(payload):
        assert model.tool_result["code"] == "DISCOVER_DEVICE_NOT_AUTHORIZED"
        return {"read_cli": {"device": "CE", "command": "configure terminal", "purpose": "Denied"}}

    def reject_summary(payload):
        assert model.tool_result["feedback"]["code"] == "MODE_SWITCH_OR_WRITE_DENIED"
        return {"return_result": {"unresolved": ["Authorized state remains unknown."]}}

    model = Model(
        [
            {"load_skill": {"skill_id": "diagnostic.ospf", "section": "adjacency"}},
            {"read_cli": {"device": "ORIGIN", "command": CLI, "purpose": "Unauthorized"}},
            bad_command,
            reject_summary,
            {"return_result": {"unresolved": ["Authorized state remains unknown."]}},
        ]
    )
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=ScopingLimits(case_reserve=()),
    )
    assert not any("exec" in row for row in fake_docker.calls())
    assert (
        event_rows(result, "scoping_result")[0]["stop_reason"] == "RETURN_RESULT"
    )
    assert not model.first_gda["context_pack"].get("observation_summary")
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id) and not tx.findings(result.case_id)


@pytest.mark.parametrize(
    "reads, expected",
    [
        (2, "NO_SAFE_READ_SCOPE"),
        (8, "SCOPING_MODEL_BUDGET"),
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
        limits=ScopingLimits(max_calls=1, case_reserve=((BudgetResource.NETWORK_READ, 2),)),
    )
    if reads == 2:
        assert event_rows(result, "scoping_result")[0]["stop_reason"] == expected
        assert model.first_gda["remaining_llm_calls"] == 15
    else:
        scoping = event_rows(result, "scoping_result")[0]
        assert scoping["stop_reason"] == expected
        assert model.native_tools[0] == {"return_result"}
        assert scoping["physical_reads"] == 0
        assert model.first_gda["remaining_llm_calls"] == 14
    assert model.first_gda["context_pack"]["remaining_budget"]["NETWORK_READ"] >= 2


async def test_scoping_reserves_global_model_calls(tmp_path, monkeypatch, fake_docker):
    model = Model([])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, call_limit=3,
                             limits=ScopingLimits(case_reserve=((BudgetResource.LLM_CALL, 3),)))
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_MODEL_BUDGET"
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
        limits=ScopingLimits(seconds=0.05, case_reserve=()),
    )
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_DEADLINE"
    assert model.first_gda["remaining_llm_calls"] == 15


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
        wall_seconds=3,
        expect_gda=False,
    )
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "SCOPING_DEADLINE"
    assert event_rows(result, "diagnosis_stopped")[0]["stop_code"] == "SCOPING_DEADLINE"
    assert model.roles == ["diagnosis.scoping"]


def seed_initial_needs(monkeypatch, *proposals):
    from anthill.contracts.scopes import ContextNeedProposal, ScopePrior

    monkeypatch.setattr(case_application, "operator_scope_prior", lambda domains, **kwargs: ScopePrior(
        protocol_domains=domains,
        context_need_proposals=tuple(ContextNeedProposal.model_validate(need) for need in proposals),
    ))


async def test_initial_scoping_owns_open_need_and_without_automatic_probe(
    tmp_path, monkeypatch, fake_docker,
):
    from anthill.case.diagnosis_trace import recover_diagnosis_trace

    def read(payload):
        pack = payload["context_pack"]
        [need] = [
            item for item in pack["context_needs"]["open"] if item["question"] == question
        ]
        assert not pack.get("observation_summary") and not pack["evidence_summary"]
        assert not pack["context_needs"].get("resolved")
        assert sum("exec" in call for call in fake_docker.calls()) == 0
        with SQLiteDomainStore(tmp_path / "case.db", read_only=True).transaction(write=False) as tx:
            revision, budget = tx.budget("case:initial", "VERIFICATION")
            assert revision >= 0
            assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
            assert budget.used[BudgetResource.LLM_CALL] >= 1
            assert budget.reservations == {}
            assert tx.get("case:initial").status is CaseStatus.RUNNING
            assert tx.context("case:initial").need(need["need_id"]).status.value == "PENDING"
            assert len(tx.inventories("case:initial")) == 1
        return {"read_network": BGP_READ}

    def commit(payload):
        pack = payload["context_pack"]
        [evidence] = pack["evidence_summary"]
        return {
            "submit_topology_update": {"objects": [{
                "object_type": "DEVICE", "identity": {"device": "CE"},
                "basis_refs": [evidence["evidence_id"]],
            }]},
            "return_result": {"summary": "CE reports a BGP peer.", "unresolved": ["RIB"]},
        }

    question = "Which BGP peers does CE report?"
    need = {
        "kind": "LOGICAL_RELATION", "answer_target": "BGP_PEER_LEAD",
        "question": question, "purpose": "Identify peer leads.",
        "related_object_hints": ["CE"], "related_symptom_indices": [0],
    }
    seed_initial_needs(monkeypatch, need)
    model = Model([read, commit], interpret_domains=("bgp",), context_needs=(need,))
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    [dispatch] = event_rows(result, "scoping_read")
    [update] = event_rows(result, "scoping_topology_committed")
    assert dispatch["physical_reads"] == 1
    assert dispatch["remaining_network_reads"] == 7 - 0
    assert len(event_rows(result, "capability_probe_dispatched")) == 0
    assert sum("exec" in call for call in fake_docker.calls()) == 1 + 0
    pack = model.first_gda["context_pack"]
    assert set(update["topology_refs"]) <= set(pack["scoping_result"]["topology_refs"])
    assert pack["remaining_budget"]["NETWORK_READ"] == 7 - 0
    assert "discovery_feedback" not in pack
    reopened = SQLiteDomainStore(store.path, read_only=True)
    with reopened.transaction(write=False) as tx:
        case = tx.get(result.case_id)
        [observation] = tx.observations(result.case_id)
        assert observation.observation_id == dispatch["observation_id"]
        topology = tx.topology(result.case_id)
        assert set(update["topology_refs"]) <= topology.nodes.keys()
        assert tx.evidence(result.case_id)
        assert tx.scoping_results(result.case_id)
    assert "192.0.2.2" in reopened.read_raw_output(
        case, observation.observation_id, "stdout", line=1,
    ).text
    checkpoint = recover_diagnosis_trace(reopened, result.case_id)
    [stage] = checkpoint["budgets"]
    assert stage == "VERIFICATION"
    assert checkpoint["budgets"][stage]["used"]["NETWORK_READ"] == 1 + 0
    assert checkpoint["budgets"][stage]["pending_leases"] == {}
    assert "discovery_rounds" not in checkpoint and "discovery_events" not in checkpoint


async def test_diagnosis_checkpoint_modes_read_scoping_records_locally(
    tmp_path, monkeypatch, fake_docker, capsys,
):
    from json import loads

    from anthill.entrypoints.cli import main

    model = Model([{"read_network": BGP_READ}, {"return_result": {"unresolved": ["RIB"]}}])
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    previous_calls = fake_docker.calls()
    base = ["resume", "--case-id", result.case_id, "--state-db", str(store.path)]
    for mode in ("--diagnosis", "--project-diagnosis"):
        assert await to_thread(main, [*base, mode, "--dotenv", str(tmp_path / ".env")]) == 0
        data = loads(capsys.readouterr().out)
        assert any(event["kind"] == "scoping_result" for event in data["events"])
        assert data["observations"] and data["evidence"]
        assert data["budgets"]["VERIFICATION"]["used"]["NETWORK_READ"] == 1
    assert fake_docker.calls() == previous_calls


async def test_session_start_rejects_budget_revised_after_initialization(
    tmp_path, monkeypatch, fake_docker,
):
    from anthill.case.diagnosis_trace import DiagnosisTrace

    record = DiagnosisTrace.record

    def revise_budget(trace, kind, payload):
        if kind == "scoping_approved":
            assert trace.store is not None
            with trace.store.transaction() as tx:
                revision, budget = tx.budget(trace.case_id, "VERIFICATION")
                budget.reserve("concurrent-reservation", {BudgetResource.NETWORK_READ: 1})
                tx.replace_budget(
                    trace.case_id, "VERIFICATION", budget, expected_revision=revision,
                )
        record(trace, kind, payload)

    monkeypatch.setattr(DiagnosisTrace, "record", revise_budget)
    with pytest.raises(ContractViolation, match="DIAGNOSIS_INITIAL_BUDGET_MISMATCH"):
        await run(tmp_path, monkeypatch, fake_docker, Model([]))
    assert not any("exec" in call for call in fake_docker.calls())
    store = SQLiteDomainStore(tmp_path / "case.db", read_only=True)
    with store.transaction(write=False) as tx:
        assert tx.get("case:initial").status is CaseStatus.CREATED
        assert not tx.observations("case:initial") and not tx.inventories("case:initial")
        revision, budget = tx.budget("case:initial", "VERIFICATION")
        assert revision == 1
        assert budget.reservations == {"concurrent-reservation": {BudgetResource.NETWORK_READ: 1}}


async def test_scoping_read_commit_rolls_back_material_after_journal_failure(
    tmp_path, monkeypatch, fake_docker,
):
    append_event = DomainTransaction.append_diagnosis_event

    def fail_after_journaling(tx, case_id, sequence, event):
        append_event(tx, case_id, sequence, event)
        if event["kind"] == "scoping_read":
            raise ContractViolation("injected Scoping read journal failure")

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_after_journaling)
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, Model([{"read_network": BGP_READ}]),
        expect_gda=False, expected_status=CaseStatus.FAILED,
    )
    [failure] = event_rows(result, "diagnosis_failed")
    assert failure["read_commit"] == "ROLLED_BACK" and failure["physical_reads"] == 1
    assert sum("exec" in call for call in fake_docker.calls()) == 1
    with store.transaction(write=False) as tx:
        case = tx.get(result.case_id)
        assert case.status is CaseStatus.FAILED and case.diagnosis_result is None
        assert not tx.observations(result.case_id) and not tx.evidence(result.case_id)
        assert not tx.topology(result.case_id).edges
        assert all(event["kind"] != "scoping_read" for event in tx.diagnosis_events(result.case_id))
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1 and not budget.reservations
    assert store.orphan_raw_digests(result.case_id) == store.raw_outputs(result.case_id).digests()
    assert store.orphan_raw_digests(result.case_id)


@pytest.mark.parametrize("device", ["ORIGIN", "ISP"])
async def test_host_scope_pivot_after_initial_scoping(tmp_path, monkeypatch, fake_docker, device):
    def revise(payload):
        context = payload["context_pack"]
        scope = context["investigation_scope"]
        assert scope["observation_targets"] == ["CE"]
        return EMPTY_TURN | {
            "action": {
                "kind": "REVISE_SCOPE",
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
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    with store.transaction(write=False) as tx:
        committed = tx.scoping_results(result.case_id)
        assert [row.goal.mode for row in committed] == (
            ["INITIAL_SCOPE"] if device == "ORIGIN" else ["INITIAL_SCOPE", "SCOPE_REVISIT"]
        )
        assert tx.scope(result.case_id).fault_search_targets == {"CE"}


@pytest.mark.parametrize(("material", "outcome"), [
    ("empty", "BLOCKED"), ("archive_only", "BLOCKED"), ("raw_denied", "BLOCKED"),
    ("stale", "BLOCKED"), ("revoked", "BLOCKED"), ("current", "PARTIAL"),
])
async def test_raw_only_fallback_respects_output_and_access_policy(
    tmp_path,
    monkeypatch,
    fake_docker,
    material, outcome,
):
    raw = "" if material == "empty" else RAW
    raw_enabled = material != "raw_denied"
    if material in {"stale", "revoked"}:
        qualify = _ScopingPass.delivered_material_observation

        def recheck(self):
            access = self.child_access
            assert any(access.confirmed_stdout_receipt(ref) for ref in access.receipts)
            with monkeypatch.context() as changed:
                if material == "stale":
                    session = self.runner.session
                    epochs = session.epochs.model_copy(update={"state_epoch": "stale"})
                    changed.setattr(session, "epochs", epochs)
                    changed.setattr(access, "epochs", epochs)
                else:
                    changed.setattr(self, "permits_observation", lambda _: False)
                    changed.setattr(access, "permits_observation", self.permits_observation)
                return qualify(self)

        monkeypatch.setattr(_ScopingPass, "delivered_material_observation", recheck)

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
        assert payload["evidence_working_set"][0]["text"] == raw
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "More investigation is needed."}}

    model = Model(
        [{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
         {"return_result": {"summary": "Review the local OSPF adjacency state.",
                            "unresolved": ["Peer-side state is unknown."], "sufficiency": "PARTIAL"}}],
        [inspect_raw, after_read] if raw and raw_enabled else None,
    )
    _, store, result = await run(
        tmp_path,
        monkeypatch,
        fake_docker,
        model,
        protocol="ospf",
        limits=ScopingLimits(max_calls=3, max_raw_bytes=0 if material == "archive_only" else 64 * 1024,
                             case_reserve=()),
        exec_responses={"stdout": raw},
        raw_allowed=raw_enabled,
    )
    pack = model.first_gda["context_pack"]
    assert "evidence_access_feedback" not in pack
    assert pack["evidence_summary"] and not pack["finding_summary"]
    assert pack["scoping_result"]["outcome"] == outcome
    if raw and raw_enabled:
        receipts = event_rows(result, "evidence_window_delivered")
        assert {row["actor"].split(":")[0] for row in receipts} == (
            {"diagnosis.general"} if material == "archive_only" else {"diagnosis.scoping", "diagnosis.general"}
        )
        assert len({row["receipt_id"] for row in receipts}) == len(receipts)
    else:
        if not raw:
            assert "RAW_CLI_EMPTY_STDOUT" in pack["scoping_result"]["limitations"]
        assert not event_rows(result, "evidence_window_delivered")
    with store.transaction(write=False) as tx:
        [stored] = tx.scoping_results(result.case_id)
        assert stored.outcome == outcome and not stored.topology_refs and not stored.lead_refs
        assert not tx.topology(result.case_id).nodes and not tx.context(result.case_id).open_needs
        assert len(tx.observations(result.case_id)) == 1
        assert not tx.spans(result.case_id)


async def test_handoff_model_failure_does_not_register_delivery(tmp_path, monkeypatch, fake_docker):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    class FailingModel(Model):
        async def propose_tools(self, role, instructions, messages, tools):
            if role == "diagnosis.general":
                from json import loads
                self.first_gda = loads(messages[-1]["content"])
                assert self.first_gda["evidence_working_set"][0]["text"] == RAW
                raise ModelCallFailed("simulated transport failure")
            if self.structured_turns:
                raise ModelCallFailed("simulated Scoping closure transport failure")
            return await super().propose_tools(role, instructions, messages, tools)

    model = FailingModel([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}])
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        limits=ScopingLimits(max_calls=2, max_raw_bytes=len(RAW.encode())),
        expected_status=CaseStatus.FAILED,
    )
    assert not event_rows(result, "evidence_window_delivered")
    assert not event_rows(result, "scoping_diagnosis_context")
    with store.transaction(write=False) as tx:
        assert tx.observations(result.case_id)


async def test_handoff_rejects_evidence_changed_before_dispatch(tmp_path, monkeypatch, fake_docker):
    import sqlite3

    from anthill.case.evidence_access import EvidenceAccess
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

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
    def fail_closure(_):
        raise ModelCallFailed("simulated Scoping closure transport failure")

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}}, fail_closure])
    _, _, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        limits=ScopingLimits(max_calls=2, max_raw_bytes=len(RAW.encode())),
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
        limits=ScopingLimits(max_calls=1, case_reserve=((BudgetResource.NETWORK_READ, 2),)),
    )
    pack = model.first_gda["context_pack"]
    assert "evidence_access_feedback" not in pack
    assert not event_rows(result, "evidence_window_delivered")
    assert "MODEL_RAW_OUTPUT_NOT_AUTHORIZED" in pack["scoping_result"]["limitations"]
    assert RAW not in dumps(model.first_gda)


async def test_zero_case_read_budget_records_no_safe_read_scope(tmp_path, monkeypatch, fake_docker):
    model = Model([])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, reads=0)
    assert event_rows(result, "scoping_result")[0]["stop_reason"] == "NO_SAFE_READ_SCOPE"
    assert model.roles == ["diagnosis.general"]
    assert not any("exec" in row for row in fake_docker.calls())


async def test_initial_scoping_can_select_an_authorized_device_without_seeds(
    tmp_path, monkeypatch, fake_docker,
):
    class UnanchoredTask(Model):
        async def propose(self, role, instructions, payload, schema):
            self.roles.append(role)
            return schema.model_validate({
                "goal": {"symptoms": [{"symptom_id": "s1", "description": payload["question"]}]},
            })

    def choose(payload):
        authority = payload["context_pack"]["authorized_investigation"]
        assert authority["seeds"] == authority["footprint"] == []
        assert set(authority["network_read_operations_by_device"]) == {"CE", "ISP"}
        return {"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe one device."}}

    model = UnanchoredTask([choose, {"return_result": {"unresolved": ["Where is the peer?"]}}])
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, model, protocol="ospf",
        question="An OSPF adjacency is stuck before Full.",
    )
    [handoff] = event_rows(result, "scoping_result")
    assert handoff["goal"]["known_objects"] == [] and handoff["physical_reads"] == 1
    with store.transaction(write=False) as tx:
        assert tx.scope(result.case_id).observation_targets == {"CE"}


async def test_scoping_raw_budget_keeps_gda_handoff_available(tmp_path, monkeypatch, fake_docker):
    def inspect(payload):
        [window] = payload["evidence_working_set"]
        assert window["text"] == RAW
        return {"inspect_evidence": {
            "operation": "read",
            "observation_ids": [window["observation_id"]],
            "stream": "stdout",
            "line": 1,
        }}

    def stop(payload):
        assert payload["remaining_resources"]["MODEL_RAW_BYTES"] == 0
        assert model.tool_result["code"] == "SKIPPED_BUDGET_EXHAUSTED"
        assert model.tool_result["resource"] == "MODEL_RAW_BYTES"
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
        assert payload["evidence_working_set"][0]["text"] == RAW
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
        limits=ScopingLimits(max_raw_bytes=len(RAW.encode())),
    )
    assert model.first_gda["context_pack"]["evidence_summary"]
    assert "evidence_access_feedback" not in model.first_gda["context_pack"]
    assert event_rows(result, "scoping_result")[0]["budget_used"]["MODEL_RAW_BYTES"] == len(RAW.encode())
    deliveries = event_rows(result, "evidence_window_delivered")
    [child] = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    gda = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert len(gda) == 1
    assert all(row["receipt_id"] != child["receipt_id"] for row in gda)


async def test_zero_remaining_reads_commits_discovery_and_rejects_fabricated_source(
    tmp_path, monkeypatch, fake_docker,
):
    identity = {"object_type": "DEVICE", "identity": {"device": "CE"}}

    def submit_invalid(payload):
        assert payload["remaining_resources"]["NETWORK_READ"] == 0
        return {"submit_topology_update": {"objects": [{
            **identity, "basis_refs": ["ev:invalid"],
        }]}}

    def submit_corrected(payload):
        assert model.tool_result["feedback"]["code"] == "TOPOLOGY_SOURCE_UNAVAILABLE"
        [evidence] = payload["context_pack"]["evidence_summary"]
        return {
            "submit_topology_update": {"objects": [{
                **identity, "basis_refs": [evidence["evidence_id"]],
            }]},
            "return_result": {"summary": "CE investigation handoff.", "sufficiency": "SUFFICIENT"},
        }

    model = Model([{"read_network": BGP_READ}, submit_invalid, submit_corrected], interpret_domains=("bgp",), context_needs=({
        "kind": "LOGICAL_RELATION", "answer_target": "BGP_PEER_LEAD",
        "question": "Which BGP peers does CE report?", "purpose": "Identify peer leads.",
        "related_object_hints": ["CE"], "related_symptom_indices": [0],
    },))
    _, store, result = await run(
        tmp_path, monkeypatch, fake_docker, model, reads=4,
        limits=ScopingLimits(max_reads=1, case_reserve=()),
    )
    [committed] = event_rows(result, "scoping_topology_committed")
    [handoff] = event_rows(result, "scoping_result")
    assert handoff["physical_reads"] == 1
    assert set(committed["topology_refs"]) <= set(handoff["topology_refs"])
    assert model.first_gda["context_pack"]["scoping_result"]["summary"] == "CE investigation handoff."
    with store.transaction(write=False) as tx:
        assert len(tx.topology(result.case_id).edges) == 1
        assert len(tx.topology(result.case_id).nodes) == 2
