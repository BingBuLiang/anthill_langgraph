"""Direct Evidence conclusions survive production SQLite recovery."""

import json
import subprocess
import sys

import pytest
from test_p4_a_1_vertical_slices import (
    IMPORT_CONFIG,
    DirectRouteModel,
    IndependentRouteModel,
    _app,
    inspect_stdout,
)

from gda_fixtures import material_index, sdk_feedback

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.network.environment import LabEnvironment

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

CASE = "case:p4a5-direct"


@pytest.mark.asyncio
async def test_direct_evidence_decision_survives_restart(tmp_path):
    model = IndependentRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    with store.transaction(write=False) as tx:
        [source] = tx.observations(CASE)
        events = tx.diagnosis_events(CASE)
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
    epochs = ContextEpochs(config_epoch=source.payload["config_epoch"], state_epoch=source.payload["state_epoch"])
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="p4a1-slice", docker_endpoint="unix:///unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )
    snapshot = await restarted.recover_diagnosis(CASE, current_epochs=epochs)
    assert snapshot["events"] == list(events)
    [saved_report] = snapshot["current_epistemic"]["verification_reports"]
    assert saved_report["status"] == "SUPPORTED"
    assert saved_report["delivered"] and saved_report["eligible_for_rca"]
    process = subprocess.run(
        [sys.executable, "-c", """
import asyncio, json, sys
from pathlib import Path
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.network.environment import LabEnvironment
app = VerificationCaseApplication(
    environment=LabEnvironment(lab_name='p4a1-slice', docker_endpoint='unix:///unused',
                               docker_cli='/unavailable-device-transport'),
    domain_store=SQLiteDomainStore(Path(sys.argv[1])), allow_model_raw_output=True,
)
print(json.dumps(asyncio.run(app.recover_diagnosis(
    sys.argv[2], current_epochs=ContextEpochs.model_validate_json(sys.argv[3]),
))))
""", str(store.path), CASE, epochs.model_dump_json()],
        capture_output=True, text=True, check=True, timeout=15,
    )
    independent = json.loads(process.stdout)
    assert independent["events"] == list(events)
    assert {k: v for k, v in independent["current_epistemic"].items() if k != "metrics"} == {
        k: v for k, v in snapshot["current_epistemic"].items() if k != "metrics"
    }
    assert independent["current_epistemic"]["metrics"]["device_reads"] == 0
    assert independent["current_epistemic"]["metrics"]["llm_calls"] == 0
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        assert tx.diagnosis_events(CASE) == events


@pytest.mark.asyncio
async def test_identical_diagnosis_event_replay_rejects_conflicting_payload(tmp_path):
    from anthill.contracts.errors import ContractViolation

    model = IndependentRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    with store.transaction() as tx:
        events = tx.diagnosis_events(CASE)
        sequence = next(index for index, row in enumerate(events, 1) if row["kind"] == "diagnosis_turn")
        event = events[sequence - 1]
        tx.append_diagnosis_event(CASE, sequence, event)
        with pytest.raises(ContractViolation, match="conflicting diagnosis event"):
            tx.append_diagnosis_event(CASE, sequence, {**event, "payload": {}})
        assert tx.diagnosis_events(CASE) == events


class FourStateVerificationModel(DirectRouteModel):
    states = ("PROVISIONAL", "SUPPORTED", "REFUTED", "UNDETERMINED")
    proposition = "The route observation is sufficient to explain the CE symptom."

    def __init__(self, final_state):
        super().__init__()
        self.states = tuple(state for state in self.states if state != final_state) + (final_state,)
        self.verifier_states = []
        self.report = None
        self.inspected = False
        self.gda_assessment = "PROVISIONAL" if final_state == "UNDETERMINED" else "UNDETERMINED"

    async def propose_tools(self, role, instructions, messages, tools):
        from native_tool_fixture import native_call, native_payload, report_material

        if role != "diagnosis.verifier":
            return await super().propose_tools(role, instructions, messages, tools)
        payload = native_payload(messages)
        if not self.inspected:
            self.inspected = True
            return native_call("inspect_evidence", {"request": inspect_stdout(
                self.observation_id, self.prefix,
            )["request"]})
        graph = payload["context"].get("cognition_graph") or {}
        claim = next((node for node in graph.get("nodes", ()) if node["kind"] == "claim"), None)
        if len(self.verifier_states) == len(self.states):
            assert claim["evaluations"][0]["status"] == self.states[-1]
            return native_call("report", {
                "status": self.states[-1], "rationale": f"Agent's scoped review is {self.states[-1]}.",
                "basis_refs": [claim["ref"]],
                "unresolved": ["The original control-plane condition remains uncertain."],
            })
        if claim is None:
            self.receipt = report_material(payload, self.prefix)
        state = self.states[len(self.verifier_states)]
        self.verifier_states.append(state)
        return native_call("submit_claims", {"claims": [{
            "ref": claim["ref"] if claim else "local:route",
            "statement": "The captured local routing view explains the scoped symptom.",
            "status": state, "rationale": f"Agent's local evaluation is {state}.",
            "basis_refs": [self.receipt],
        }]})

    def general_action(self, payload):
        from native_tool_fixture import native_call, report_material

        if self.calls <= 3:
            return super().general_action(payload)
        [hypothesis] = payload["committed_hypothesis_refs"]
        if self.calls == 4:
            return native_call("verify_open", {
                "goal": {"mode": "premise", "question": self.proposition, "related_hypotheses": [hypothesis]},
                "targets": [{"device": "CE", **self.route_scope, "prefix": self.prefix}, {"device": "CE"}],
            })
        if self.calls == 5:
            self.report = payload["feedback"]
            graph = payload["context_pack"]["cognition_graph"]
            [claim] = self.report["basis_refs"]
            assert any(row["ref"] == claim for row in graph["nodes"])
            assert payload["context_pack"]["epistemic_state"]["hypotheses"][0].get("evidence_assessment") is None
            return native_call("inspect_evidence", {"request": inspect_stdout(
                self.observation_id, self.prefix,
            )["request"]})
        if self.calls == 6:
            return native_call("revise_hypothesis", {
                "ref": hypothesis, "status": self.gda_assessment,
                "rationale": "The verifier addressed a scoped proposition. The full incident is open.",
                "basis_refs": [report_material(payload, self.prefix)],
            })
        return native_call("abstain", {"reason": "The investigation leaves a material gap."})


@pytest.mark.asyncio
@pytest.mark.parametrize("final_state", FourStateVerificationModel.states)
async def test_four_states_flow_to_gda_without_auto_stop_and_survive_sqlite_recovery(
    tmp_path, final_state,
):
    model = FourStateVerificationModel(final_state)
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert model.verifier_states == list(model.states), [
        (row["kind"], row["payload"]) for row in result.diagnosis_trace
        if row["kind"] in {"diagnosis_turn_rejected", "verification_report"}
    ]
    from anthill.contracts.goals import VerificationReport

    report = VerificationReport.model_validate(next(
        row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_report"
    ))
    assert report.goal_question == model.proposition
    assert report.conclusion == final_state
    assert report.rationale == f"Agent's scoped review is {final_state}."
    assert "The original control-plane condition remains uncertain." in report.unresolved_conditions
    assert report.coverage == "PREMISE_ONLY"
    assert report.stop_reason == "AGENT_STOPPED"
    [claim] = report.claims
    assert report.basis_refs == (claim.ref,)
    assert [row.ref for row in report.material] == [model.receipt]
    evaluations = [
        row["payload"]["evaluations"][0] for row in result.diagnosis_trace
        if row["kind"] == "cognition_committed" and row["payload"]["evaluations"]
    ]
    assert [row["status"] for row in evaluations] == list(model.states)
    assert {row["subject"]["version"] for row in evaluations} == {claim.version}
    assert {row["producer"]["assignment_ref"] for row in evaluations} == {report.assignment_ref}

    with store.transaction(write=False) as tx:
        [source] = tx.observations(CASE)
        events = tx.diagnosis_events(CASE)
    epochs = ContextEpochs(config_epoch=source.payload["config_epoch"],
                           state_epoch=source.payload["state_epoch"])
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="p4a1-slice", docker_endpoint="unix:///unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )
    snapshot = await restarted.recover_diagnosis(CASE, current_epochs=epochs)
    assert snapshot["events"] == list(events)
    [current] = snapshot["current_epistemic"]["verification_reports"]
    assert current["status"] == final_state and current["applicable"] and current["delivered"]
    assert current["report_ref"] == report.report_ref and current["basis_refs"] == [claim.ref]
    [candidate] = snapshot["current_epistemic"]["epistemic_state"]["hypotheses"]
    assert candidate["evidence_assessment"] == model.gda_assessment
    graph = snapshot["current_epistemic"]["cognition_graph"]
    [node] = [node for node in graph["nodes"] if node["kind"] == "claim"]
    assert node["evaluations"][0]["status"] == final_state
    changed = await restarted.recover_diagnosis(
        CASE, current_epochs=epochs.model_copy(update={"config_epoch": "new-config"}),
    )
    [historical] = changed["current_epistemic"]["verification_reports"]
    assert historical["status"] == final_state and not historical["applicable"]
    assert changed["events"] == list(events)


@pytest.mark.asyncio
@pytest.mark.parametrize(("event_kind", "schema_version"), [
    ("verification_assessment_committed", 1),
    ("verification_finding_committed", 4),
])
async def test_previous_verification_checkpoint_is_rejected_without_rewriting_database(
    tmp_path, event_kind, schema_version,
):
    from anthill.contracts.errors import ContractViolation

    app, store = _app(tmp_path, IndependentRouteModel())
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    with store.transaction() as tx:
        old_checkpoint = {
            "kind": event_kind, "payload": {},
            "epistemic_commit": {"schema_version": schema_version},
        }
        tx.append_diagnosis_event(CASE, len(tx.diagnosis_events(CASE)) + 1, old_checkpoint)
        before = tx.diagnosis_events(CASE)
    with pytest.raises(ContractViolation, match="EPISTEMIC_SCHEMA_UNSUPPORTED.*new Case"):
        await app.recover_diagnosis(CASE)
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_events(CASE) == before


@pytest.mark.parametrize("final_state", FourStateVerificationModel.states)
async def test_http_model_collaboration_reads_and_explicitly_stops(tmp_path, monkeypatch, final_state):
    import httpx
    import openai
    from native_tool_fixture import native_action, native_call
    from test_p4_a_1_vertical_slices import ENDPOINT, LAB, _fake_docker
    from test_runtime_p01 import completion

    from anthill.case.policies.resolution import HostPolicy
    from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

    sdk_client = openai.AsyncOpenAI
    rows = []
    general = 0
    verifier = 0
    target = {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
              "table": "loc_rib", "prefix": "10.10.10.0/24"}

    def respond(request):
        nonlocal general, verifier
        wire = json.loads(request.content)
        messages = wire["messages"]
        system = messages[0]["content"]
        payload = json.loads(messages[-1]["content"])

        def reply(name, arguments):
            return completion(calls=native_call(name, arguments)["tool_calls"])
        rows.append((system, payload))
        if "Hypothesis Verification Agent" in system and system.startswith("# Hypothesis"):
            verifier += 1
            assert payload["goal"]["verification_scope"] in {"FULL_MECHANISM", "PREMISE_ONLY"}
            [option] = payload["executable_read_targets"]["READ_BGP_ROUTE"]
            assert option["scope"] == {key: target[key] for key in ("vrf", "afi_safi", "table")}
            assert option["args"] == {"prefix": target["prefix"]}
            if verifier == 1:
                return reply("submit_claims", '{"claims":[],"claims":[]}')
            if verifier == 2:
                [error] = list(sdk_feedback(messages).values())
                assert error["detail"][0]["error_type"] == "duplicate_json_key"
                return reply("submit_claims", {"claims": [{
                    "ref": "local:unknown", "statement": "The reported route could be present.",
                    "status": "UNDETERMINED", "rationale": "No observation yet.",
                }]})
            elif verifier == 3:
                [claim] = [node for node in payload["context"]["cognition_graph"]["nodes"]
                           if node["kind"] == "claim"]
                assert claim["evaluations"][0]["status"] == "UNDETERMINED"
                content = {"action": {"kind": "READ_NETWORK", "request": {
                    "device": option["device"], "operation": "READ_BGP_ROUTE",
                    "scope": option["scope"], "args": option["args"], "purpose": "Check the local route.",
                }}}
            elif verifier == 4:
                [evidence] = material_index(payload["context"])
                assert "fact" not in evidence and evidence["content_kind"] == "RAW_CAPTURE"
                content = {"action": inspect_stdout(evidence["observation_id"], target["prefix"])}
            else:
                window = payload["evidence_working_set"][0]
                assert target["prefix"] in window["text"]
                return reply("report", {
                    "status": final_state, "basis_refs": ["receipt:" + window["receipt_id"]],
                    "rationale": "The local route was checked.",
                    "unresolved": ["Check the CE import configuration next."],
                })
            return completion(calls=native_action(content["action"])["tool_calls"])
        if system.startswith("# General Diagnosis Agent"):
            general += 1
            if general == 1:
                assert payload["context_pack"]["action_availability"]["VERIFY_OPEN"] == {
                    "available": True, "target_devices": ["CE"],
                }
                return reply("propose_hypotheses", {"hypotheses": [
                    {"ref": "local:H", "mechanism": "The routing view explains the symptom.",
                     "rationale": "Check the route."},
                    {"ref": "local:H2", "mechanism": "CE import policy suppresses the route.",
                     "rationale": "Policy can suppress an advertised prefix."},
                ]})
            if general == 2:
                return reply(
                    "verify_open",
                    {
                        "goal": {
                            "mode": "premise",
                            "question": "What does the local route observation establish?",
                            "related_hypotheses": ["H"],
                        },
                        "expected_decision_impact": (
                            "Distinguish a missing route from a downstream problem."
                        ),
                        "targets": [target, {"device": "CE"}],
                    },
                )
            if general == 3:
                report = payload["feedback"]
                assert report["status"] == final_state
                assert report["observation_refs"] and report["basis_refs"][0].startswith("receipt:")
                assert report["stop_reason"] == "AGENT_STOPPED"
                [follow_up] = report["unresolved"]
                return reply("revise_hypothesis", {"ref": "H2", "rationale": follow_up})
            return reply("abstain", {"reason": "The broader mechanism remains open."})
        assert "Scoping" in system and "tools" not in wire
        return completion(content={"seed_hints": ["CE"]})

    def client(**kwargs):
        return sdk_client(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    store = SQLiteDomainStore(tmp_path / "controlled.sqlite3")
    app = VerificationCaseApplication(
        environment=LabEnvironment(lab_name=LAB, docker_endpoint=ENDPOINT, engine_id="eng-p4a1",
                                   docker_cli=str(_fake_docker(tmp_path))),
        domain_store=store, allow_model_raw_output=True,
        host_policy=HostPolicy(readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"}),
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda trace: OpenAIStructuredModel(
            trace, api_key="controlled", base_url="https://fixture.invalid/v1", model="fixture",
        ),
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:http-collaboration", question="Destination 10.10.10.0/24 is unreachable from CE.",
        requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert (general, verifier) == (4, 5)
    [error] = [event["payload"] for event in result.diagnosis_trace
               if event["kind"] == "verification_model_failure"]
    assert error["code"] == "duplicate_json_key"
    revised = next(row for row in result.context_pack.epistemic_state.hypotheses if row.ref == "H2")
    assert revised.rationale == "Check the CE import configuration next."
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1
    actions = [event["payload"] for event in result.diagnosis_trace if event["kind"] == "verification_action_result"]
    assert [row["action_kind"] for row in actions] == [
        "SUBMIT_CLAIMS", "READ_NETWORK", "INSPECT_EVIDENCE", "REPORT_VERIFICATION",
    ]
    assert actions[0]["outcome"] == "COMMITTED"
    assert actions[0]["resources"].get("NETWORK_READ", 0) == 0
    assert actions[-1]["outcome"] == "STOPPED"
    report = next(row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_report")
    assert report["conclusion"] == final_state and report["execution_outcome"] == "COMPLETED"
    assert "obligations" not in report


@pytest.mark.parametrize("policy_applies", [True, False])
async def test_shared_claims_drive_next_goal_and_configuration_rca(tmp_path, monkeypatch, policy_applies):
    from test_runtime_p01 import READ_ROUTE, SCOPING, completion, events, run_case, tools_reply

    general = 0
    hva = {}
    refs = {}
    errors = []
    action = "deny" if policy_applies else "permit"
    needle = f"route-map IMPORT {action} 10"
    config = IMPORT_CONFIG.replace("route-map IMPORT deny 10", needle)

    def handle(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            goal = payload["goal"]["proposition"]
            route = goal.startswith("Is the target")
            phase = hva[goal] = hva.get(goal, 0) + 1
            context = payload["context"]
            if route and phase == 1:
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["route_source"], "10.10.10.0/24")["request"],
                })
            if route and phase == 2:
                [window] = payload["evidence_working_set"]
                return tools_reply("submit_claims", {
                    "claims": [{
                        "ref": "local:route", "statement": "A route is present in the archived Loc-RIB.",
                        "status": "SUPPORTED", "basis_refs": ["receipt:" + window["receipt_id"]],
                        "rationale": "The target prefix appears in the archive.",
                    }],
                })
            if route:
                [claim] = [row for row in context["cognition_graph"]["nodes"] if row["kind"] == "claim"]
                refs["route_claim"] = claim["ref"]
                if phase == 3:
                    return tools_reply("relate", {"relations": [{
                        "source_ref": claim["ref"], "target_ref": refs["withdrawal"], "relation": "REFUTES",
                        "reason": "The archive contains a path, inconsistent with complete withdrawal.",
                    }]})
                return tools_reply("report", {
                    "status": "SUPPORTED", "basis_refs": [claim["ref"]],
                    "rationale": "A path exists. Selective suppression remains a separate investigation.",
                })
            assert refs["route_claim"] not in {row["ref"] for row in context["cognition_graph"]["nodes"]}
            if phase == 1:
                return tools_reply("read_cli", {"request": {
                    "device": "CE", "command": "show running-config bgpd", "purpose": "Check import rules.",
                }})
            if phase == 2:
                raw = next(row for row in context["evidence_catalog"]
                           if row["observation_id"] != refs["route_source"]
                           and row["content_kind"] == "RAW_CAPTURE")
                refs.update(config_source=raw["observation_id"], config=raw["evidence_id"])
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(raw["observation_id"], needle)["request"],
                })
            window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
            return tools_reply("report", {
                "status": "SUPPORTED" if policy_applies else "REFUTED",
                "basis_refs": ["receipt:" + window["receipt_id"]],
                "rationale": f"The matching sequence has a configured {action} action.",
            })

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        if general == 2:
            [row] = material_index(pack)
            refs.update(route_source=row["observation_id"], route_evidence=row["evidence_id"])
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "Complete withdrawal", "rationale": "Possible source issue.",
            }, {
                "mechanism": "Selective import policy", "fault_targets": ["CE"],
                "rationale": "Possible import issue.",
            }]})
        if general == 3:
            for row in pack["epistemic_state"]["hypotheses"]:
                refs["policy" if row["mechanism"] == "Selective import policy" else "withdrawal"] = row["ref"]
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Is the target network represented in the archived RIB?",
                         "related_hypotheses": [refs["withdrawal"], refs["policy"]]},
                "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                             "table": "loc_rib", "prefix": "10.10.10.0/24"}],
            })
        if general == 4:
            report = payload["feedback"]
            assert report["basis_refs"] == [refs["route_claim"]]
            assert report["coverage"] == "PREMISE_ONLY"
            assert any(node["ref"] == refs["route_claim"] for node in pack["cognition_graph"]["nodes"])
            return tools_reply("revise_hypothesis", {
                "ref": refs["withdrawal"], "status": "REFUTED",
                "basis_refs": [refs["route_claim"]],
                "rationale": "An independently identified path contradicts total withdrawal.",
            })
        if general == 5:
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": refs["policy"]},
                "targets": [{"device": "CE"}],
                "cli_reads": [{"device": "CE", "command": "show running-config bgpd"}],
            })
        if general == 6:
            report = payload["feedback"]
            status = "SUPPORTED" if policy_applies else "REFUTED"
            assert report["status"] == status
            assert report["observation_refs"] == [refs["config_source"]]
            refs["report"] = report["report_ref"]
            return tools_reply("revise_hypothesis", {
                "ref": refs["policy"], "status": status, "report_refs": [refs["report"]],
                "rationale": report["rationale"],
            })
        if not policy_applies:
            return tools_reply("abstain", {"reason": "The independent configuration refutes the mechanism."})
        if general == 7:
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(refs["config_source"], needle)["request"],
            })
        return tools_reply("conclude", {
            "selected_hypotheses": [refs["policy"]], "report_refs": [refs["report"]],
            "anchors": [{
                "hypothesis_ref": refs["policy"], "kind": "CONFIGURATION", "device": "CE",
                "localization": "CE import policy entry", "evidence_ref": refs["config"],
                "span_ref": {"source": refs["config_source"], "quote": needle},
                "contribution": "IMPORT sequence 10 rejects the matching route.",
            }],
            "causal_adequacy": {"rationale": "The applied import policy suppresses the matching path.",
                                "evidence_refs": [refs["config"]]},
            "explained_symptoms": ["symptom-1"],
        })

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, config=config,
        quotas={BudgetResource.LLM_CALL: 20},
    )
    if errors:
        raise errors[0]
    if policy_applies:
        assert result.status is CaseStatus.COMPLETED, result.rendered_answer
        assert result.diagnosis_result.proposal.anchors[0].kind == "CONFIGURATION"
    else:
        assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
        assert result.diagnosis_result is None
    candidate = next(row for row in result.context_pack.epistemic_state.hypotheses if row.ref == refs["policy"])
    assert candidate.evidence_assessment == ("SUPPORTED" if policy_applies else "REFUTED")
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
    local, complete = events(result, "verification_report")
    assert local["basis_refs"] == [refs["route_claim"]]
    assert complete["target_ref"] == refs["policy"] and complete["coverage"] == "FULL_MECHANISM"
    assert len(events(result, "verification_read")) == 1
    reads = events(result, "evidence_window_delivered")
    assert len({row["observation_id"] for row in reads}) == 2
    assert len({(row["actor"], row["observation_id"], row["start_byte"], row["end_byte"]) for row in reads}) == len(reads)
    reprojected = [row for row in events(result, "evidence_working_set_dispatched") if row["reprojected_bytes"]]
    assert all(row["reprojected_bytes"] <= row["raw_bytes"] for row in reprojected)
