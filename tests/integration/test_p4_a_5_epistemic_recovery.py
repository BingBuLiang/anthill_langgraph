"""Direct Evidence conclusions survive production SQLite recovery."""

import json
import subprocess
import sys

import pytest
from native_tool_fixture import ScriptedVerificationFixture
from test_p4_a_1_vertical_slices import (
    IMPORT_CONFIG,
    DirectRouteModel,
    IndependentRouteModel,
    _app,
    inspect_stdout,
)

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.network.capabilities import READ_BGP_ROUTE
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
    assert not snapshot["current_epistemic"]["verified_claims"]
    assert snapshot["current_epistemic"]["open_assessments"][0]["assessment"]["status"] == "SUPPORTED"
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


class FourStateVerificationModel(ScriptedVerificationFixture, DirectRouteModel):
    states = ("PROVISIONAL", "SUPPORTED", "REFUTED", "UNDETERMINED")
    proposition = "The route observation is sufficient to explain the CE symptom."

    def __init__(self, final_state):
        super().__init__()
        self.states = tuple(state for state in self.states if state != final_state) + (final_state,)
        self.verifier_states = []
        self.report = None
        self.inspected = False
        self.gda_assessment = "PROVISIONAL" if final_state == "UNDETERMINED" else "UNDETERMINED"

    async def propose(self, role, instructions, payload, schema):
        if role == "diagnosis.scoping" or (role == "diagnosis.general" and not self.calls):
            return await super().propose(role, instructions, payload, schema)
        if role == "diagnosis.verifier":
            if not self.inspected:
                self.inspected = True
                evidence = payload["context"]["evidence_summary"][0]
                return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], "10.10.10.0/24")})
            prior = payload["progress"]["admitted_assessments"]
            if len(self.verifier_states) == len(self.states):
                return schema.model_validate({"action": {
                    "kind": "REPORT_VERIFICATION", "summary": "The broader mechanism remains open.",
                    "assessment_refs": [record["assessment_id"] for record in prior],
                }})
            state = self.states[len(self.verifier_states)]
            self.verifier_states.append(state)
            direct = {
                "ref": "local:direct",
                "judgment": state, "rationale": f"Agent's scoped review is {state}.",
            }
            conditions = []
            if len(self.verifier_states) == 1:
                conditions = [
                    {"ref": "local:route", "role": "SUPPORTING",
                     "statement": "A route was observed on CE."},
                    {"ref": "local:gap", "role": "DISCRIMINATING",
                     "statement": "The original control-plane condition remains uncertain."},
                ]
                local = {
                    "ref": "local:evaluated",
                    "subject": "local:route",
                    "judgment": "SUPPORTED",
                    "basis_refs": [
                        {
                            "source": self.evidence_id,
                            "quote": payload["evidence_working_set"][0]["text"],
                        }
                    ],
                    "rationale": "The active route is present.",
                }
                direct["basis_refs"] = ["local:evaluated"]
                judgments = [local, direct]
            else:
                premise = next(record for record in prior if not record["direct_goal_answer"])
                previous = next(record for record in prior if record["direct_goal_answer"])
                direct["basis_refs"] = [premise["assessment_id"]]
                direct["supersedes"] = previous["assessment_id"]
                judgments = [direct]
            return schema.model_validate({"action": {
                "kind": "SUBMIT_VERIFICATION_UPDATE", "conditions": conditions, "assessments": judgments,
            }})
        assert role == "diagnosis.general"
        self.calls += 1
        if self.calls == 2:
            self.evidence_id = payload["context_pack"]["evidence_summary"][0]["evidence_id"]
            return schema.model_validate(
                {
                    "hypotheses": [
                        {
                            "ref": "H",
                            "mechanism": "A route failure explains the incident.",
                            "rationale": "A broader hypothesis about the fault.",
                            "fault_targets": ["CE"],
                        }
                    ],
                    "action": {
                        "kind": "VERIFY_OPEN",
                        "goal": {
                            "mode": "premise",
                            "question": self.proposition,
                            "related_hypotheses": ["H"],
                        },
                        "targets": [
                            {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": "10.10.10.0/24",
                            },
                            {"device": "CE"},
                        ],
                    },
                }
            )
        self.report = payload["feedback"]
        pack = payload["context_pack"]
        premise = next(row for row in self.report.accepted_assessments if not row.direct_goal_answer)
        assert any(row["id"] == premise.assessment_id for row in pack["reasoning_graph"]["nodes"])
        hypothesis = pack["epistemic_state"]["hypotheses"][0]
        assert hypothesis.get("evidence_assessment") is None
        return schema.model_validate({
            "hypotheses": [{
                "ref": "H",
                "rationale": "The Verifier addressed a scoped proposition. The full incident is open.",
                "evidence_assessment": self.gda_assessment,
                "supports": [{"meaning": "The observed route", "basis_ids": [premise.assessment_id]}],
            }],
            "action": {"kind": "ABSTAIN", "reason": "The investigation leaves a material gap."},
        })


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
    report = model.report
    assert report.goal_question == model.proposition
    assert report.agent_assessment.status == final_state
    assert report.agent_assessment.explanation == f"Agent's scoped review is {final_state}."
    assert "The original control-plane condition remains uncertain." in report.unresolved_conditions
    assert report.status.value == "UNRESOLVED"
    assert report.stop_reason == "AGENT_STOPPED"
    assert report.finding_refs == ()
    assert report.evidence_refs == (model.evidence_id,)
    assert result.partial_diagnosis["open_assessments"][0]["assessment"]["status"] == final_state
    local, *direct = report.accepted_assessments
    assert [row.proposal.assessment for row in direct] == list(model.states)
    assert all(row.proposal.evidence_refs == (model.evidence_id,) for row in direct)
    assert all(row.argument.basis_refs == (local.assessment_id,) for row in direct)
    assert [row.previous_assessment_ref for row in direct] == [
        None, *(row.assessment_id for row in direct[:-1]),
    ]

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
    [current] = snapshot["current_epistemic"]["open_assessments"]
    assert current["assessment"]["status"] == final_state, json.dumps(current)
    [hypothesis] = snapshot["current_epistemic"]["epistemic_state"]["hypotheses"]
    assert hypothesis["evidence_assessment"] == model.gda_assessment
    assert current["assessment"]["basis_assessment_refs"] == [direct[-1].assessment_id]
    graph = snapshot["current_epistemic"]["explanation_graph"]
    nodes = {node["id"]: node for node in graph["nodes"] if node["kind"] == "assessment_record"}
    assert [nodes[row.assessment_id]["status"] for row in direct] == list(model.states)
    edges = {(edge["kind"], edge["source"], edge["target"]) for edge in graph["edges"]}
    assert nodes[direct[-1].assessment_id]["payload"]["argument"]["basis_refs"] == [local.assessment_id]
    assert ("REVISED_FROM", direct[-1].assessment_id, direct[-2].assessment_id) in edges
    assert ("GROUNDED_IN", direct[-1].assessment_id, model.evidence_id) in edges

    changed = await restarted.recover_diagnosis(
        CASE, current_epochs=epochs.model_copy(update={"config_epoch": "new-config"}),
    )
    [reopened] = changed["current_epistemic"]["open_assessments"]
    assert reopened["assessment"]["status"] is None
    assert reopened["historical_status"] == final_state
    assert reopened["reopen_reasons"] == ["ASSESSMENT_MATERIAL_CHANGED"]
    [candidate] = changed["current_epistemic"]["epistemic_state"]["hypotheses"]
    if model.gda_assessment == "PROVISIONAL":
        assert candidate["evidence_assessment"] is None
        stale = set(candidate["unavailable_assessment_basis"])
        assert {model.evidence_id, local.assessment_id} <= stale
        extra = stale - {model.evidence_id, local.assessment_id}
        with store.transaction(write=False) as tx:
            assert extra <= {span.span_id for span in tx.spans(CASE)}

    else:
        assert candidate["evidence_assessment"] == "UNDETERMINED"
    assert changed["events"] == list(events)


@pytest.mark.asyncio
async def test_previous_verification_checkpoint_is_rejected_without_rewriting_database(tmp_path):
    from anthill.contracts.errors import ContractViolation

    app, store = _app(tmp_path, IndependentRouteModel())
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    with store.transaction() as tx:
        old_checkpoint = {
            "kind": "verification_assessment_committed", "payload": {},
            "epistemic_commit": {"schema_version": 1},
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
    source_id = None
    target = {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
              "table": "loc_rib", "prefix": "10.10.10.0/24"}

    def respond(request):
        nonlocal general, verifier, source_id
        wire = json.loads(request.content)
        messages = wire["messages"]
        system = messages[0]["content"]
        payload = json.loads(messages[-1]["content"])

        def reply(name, arguments):
            return completion(calls=native_call(name, arguments)["tool_calls"])
        rows.append((system, payload))
        if "Hypothesis Verification Agent" in system and system.startswith("# Hypothesis"):
            verifier += 1
            assert payload["investigation_mode"] == "OPEN"
            [option] = payload["executable_read_targets"]["READ_BGP_ROUTE"]
            assert option["scope"] == {key: target[key] for key in ("vrf", "afi_safi", "table")}
            assert option["args"] == {"prefix": target["prefix"]}
            if verifier == 1:
                return reply("submit_verification_update", '{"assessments":[],"assessments":[]}')
            if verifier == 2:
                [error] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
                assert error["detail"][0]["error_type"] == "duplicate_json_key"
                return reply("submit_verification_update", {"assessments": [{
                    "ref": "local:unknown",
                    "judgment": "UNDETERMINED", "rationale": "No observation yet.",
                }]})
            elif verifier == 3:
                assert payload["progress"]["agent_assessment"]["status"] == "UNDETERMINED"
                content = {"action": {"kind": "READ_NETWORK", "request": {
                    "device": option["device"], "operation": "READ_BGP_ROUTE",
                    "scope": option["scope"], "args": option["args"], "purpose": "Check the local route.",
                }}}
            elif verifier == 4:
                [evidence] = payload["context"]["evidence_summary"]
                assert "raw_text" not in evidence["fact"]
                source_id = evidence["evidence_id"]
                content = {"action": inspect_stdout(evidence["observation_id"], target["prefix"])}
            else:
                window = payload["evidence_working_set"][0]
                assert target["prefix"] in window["text"]
                [previous] = payload["progress"]["admitted_assessments"]
                answer = native_call(
                    "submit_verification_update",
                    {
                        "assessments": [
                            {
                                "ref": "local:checked",
                                "judgment": final_state,
                                "basis_refs": [{"source": source_id, "quote": window["text"]}],
                                "rationale": "The local route was checked.",
                                "supersedes": previous["assessment_id"],
                            }
                        ]
                    },
                )
                answer["tool_calls"].extend(native_call("report", {
                    "summary": "Check the CE import configuration next.",
                    "assessment_refs": ["local:checked"],
                }, call_id="fixture-report")["tool_calls"])
                return completion(calls=answer["tool_calls"])
            return completion(calls=native_action(content["action"], payload)["tool_calls"])
        if system.startswith("# General Diagnosis Agent"):
            general += 1
            if general == 1:
                assert payload["decision_input"]["action_availability"]["VERIFY_OPEN"] == {
                    "available": True, "target_devices": ["CE"],
                }
                return reply("submit_reasoning_update", {"hypotheses": [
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
                assert report["agent_assessment"]["status"] == final_state
                assert report["accepted_assessments"][0]["provenance_only"]["evidence_refs"] == [source_id]
                assert report["stop_reason"] == "AGENT_STOPPED"
                assert report["decision_impact"] == "Check the CE import configuration next."
                assert payload["context_pack"]["reasoning_graph"]["nodes"]
                return reply("submit_reasoning_update", {"hypotheses": [
                    {"ref": "H2", "rationale": report["decision_impact"]},
                ]})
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
        "SUBMIT_VERIFICATION_UPDATE", "READ_NETWORK", "INSPECT_EVIDENCE",
        "SUBMIT_VERIFICATION_UPDATE", "REPORT_VERIFICATION",
    ]
    assert actions[0]["outcome"] == "COMMITTED"
    assert actions[0]["resources"].get("NETWORK_READ", 0) == 0
    assert actions[-1]["outcome"] == "STOPPED"
    report = next(row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_report")
    assert report["status"] == "UNRESOLVED"
    assert not report["obligations"]


@pytest.mark.parametrize("policy_applies", [True, False])
async def test_shared_claims_drive_next_goal_and_configuration_rca(tmp_path, policy_applies):
    targets = [
        {"device": "CE"},
        {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
         "table": "loc_rib", "prefix": "10.10.10.0/24"},
    ]

    class Model(ScriptedVerificationFixture, DirectRouteModel):
        verifier_calls = 0
        route_claim = None
        goal = None
        policy_report = None
        policy_window = None

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping" or (role == "diagnosis.general" and not self.calls):
                return await super().propose(role, instructions, payload, schema)

            def turn(action, **changes):
                return schema.model_validate({"action": action, **changes})

            if role == "diagnosis.verifier":
                self.verifier_calls += 1
                expected_refs = {"H", "P"} if self.verifier_calls <= 2 else {"P"}
                assert {h["ref"] for h in payload["context"]["epistemic_state"]["hypotheses"]} == expected_refs
                context = payload["context"]
                if self.verifier_calls == 1:
                    [row] = context["evidence_summary"]
                    assert "raw_text" not in row["fact"]
                    return turn(inspect_stdout(row["observation_id"], "10.10.10.0/24"))
                if self.verifier_calls == 3:
                    assert all(
                        node["id"] != self.route_claim
                        for node in context["reasoning_graph"]["nodes"]
                    )
                    return turn({"kind": "READ_CLI", "request": {
                        "device": "CE", "command": "show running-config bgpd", "purpose": "Check import rules.",
                    }})
                if self.verifier_calls == 4:
                    return turn(inspect_stdout(context["read_feedback"]["observation_id"], "route-map"))
                [window, *_] = payload["evidence_working_set"]
                is_policy = self.verifier_calls == 5
                obs = window["observation_id"]
                evidence = next(row for row in context["evidence_summary"] if row["observation_id"] == obs)
                assert "raw_text" not in evidence["fact"]
                if is_policy and not policy_applies:
                    assert any("IMPORT permit 10" in item["text"] for item in payload["evidence_working_set"])
                return turn(
                    {
                        "kind": "STOP",
                        "reason": "The archived output answers the scoped goal.",
                        "decision_impact": (
                            (
                                "The deny sequence matches the prefix."
                                if policy_applies
                                else "The applied policy permits the prefix."
                            )
                            if is_policy
                            else "Check the import policy for partial route suppression."
                        ),
                        "assessments": [
                            {
                                "assessment": (
                                    "REFUTED" if is_policy and not policy_applies else "SUPPORTED"
                                ),
                                "basis_refs": [
                                    {"source": evidence["evidence_id"], "quote": window["text"]}
                                ],
                                **(
                                    {
                                        "hypothesis_relations": [
                                            {
                                                "hypothesis_ref": "P",
                                                "relation": "SUPPORTS"
                                                if policy_applies
                                                else "REFUTES",
                                                "explanation": (
                                                    "The configured matching sequence determines "
                                                    "the policy action."
                                                ),
                                            }
                                        ]
                                    }
                                    if is_policy
                                    else {}
                                ),
                                "explanation": (
                                    "The delivered window contains the matching policy or route "
                                    "entry."
                                ),
                            }
                        ],
                    }
                )

            self.calls += 1
            pack = payload["context_pack"]
            if self.calls == 2:
                return turn(
                    {
                        "kind": "VERIFY_OPEN",
                        "targets": targets,
                        "goal": {
                            "mode": "premise",
                            "question": (
                                "Is the target network represented in any path in the archived "
                                "RIB?"
                            ),
                            "related_hypotheses": ["H", "P"],
                        },
                        "expected_decision_impact": (
                            "Distinguish total withdrawal from selective policy."
                        ),
                    },
                    hypotheses=[
                        {
                            "ref": "H",
                            "mechanism": "Complete withdrawal",
                            "rationale": "Possible source issue.",
                        },
                        {
                            "ref": "P",
                            "mechanism": "Selective import policy",
                            "fault_targets": ["CE"],
                            "rationale": "Possible import issue.",
                        },
                    ],
                )
            if self.calls == 3:
                report = payload["feedback"]
                assert report.stop_reason == "AGENT_STOPPED", report.unresolved_conditions
                self.route_claim = report.agent_assessment.basis_assessment_refs[0]
                self.evidence_id = report.evidence_refs[0]
                self.goal = report.goal_id
                return turn({"kind": "INSPECT_EVIDENCE", "request": {
                    "operation": "get_reasoning_graph", "refs": [self.route_claim],
                }})
            if self.calls == 4:
                graph = pack["evidence_access_feedback"]["reasoning_graph"]
                assert any(node["id"] == self.route_claim for node in graph["nodes"])
                return turn(
                    {
                        "kind": "VERIFY_OPEN",
                        "targets": targets,
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": "P",
                            "investigation_focus": (
                                "Does CE's applied import route-map deny the target prefix?"
                            ),
                        },
                        "expected_decision_impact": "Localize the affecting configuration.",
                        "cli_reads": [{"device": "CE", "command": "show running-config bgpd"}],
                    },
                    hypotheses=[
                        {
                            "ref": "H",
                            "rationale": "The scoped route claim contradicts total withdrawal.",
                            "evidence_assessment": "REFUTED",
                            "conflicts": [
                                {
                                    "meaning": "A path was observed for the target.",
                                    "basis_ids": [self.route_claim],
                                }
                            ],
                        }
                    ],
                )
            if self.calls == 5:
                self.policy_report = payload["feedback"]
            report = self.policy_report
            assert report.stop_reason == "AGENT_STOPPED" and report.goal_id != self.goal
            claim = report.agent_assessment.basis_assessment_refs[0]
            if not policy_applies:
                assert report.decision_impact == "The applied policy permits the prefix."
                return turn({"kind": "ABSTAIN", "reason": "The controlled configuration refutes the policy mechanism."},
                            hypotheses=[{"ref": "P", "rationale": report.decision_impact,
                                         "evidence_assessment": "REFUTED",
                                         "conflicts": [{"meaning": "The policy permits this prefix.", "basis_ids": [claim]}]}])
            assert report.decision_impact == "The deny sequence matches the prefix."
            [config_source] = report.accepted_assessments[0].argument.observation_refs
            config = next(row for row in pack["evidence_summary"]
                          if row["observation_id"] == config_source)
            ref = config["evidence_id"]
            if self.calls == 5:
                return turn(inspect_stdout(config["observation_id"], "route-map"))
            if self.calls == 6:
                self.policy_window = next(row for row in payload["evidence_working_set"]
                                          if "IMPORT deny" in row["text"])
                self.config_span = {
                    "source": self.policy_window["observation_id"],
                    "quote": self.policy_window["text"],
                }
                route = next(row for row in pack["evidence_summary"] if row["evidence_id"] == self.evidence_id)
                return turn(inspect_stdout(route["observation_id"], "10.10.10.0/24"))
            return turn({"kind": "CONCLUDE", "selected_hypotheses": ["P"],
                         "anchors": [{"hypothesis_ref": "P", "kind": "CONFIGURATION", "device": "CE",
                                      "localization": "CE import policy entry", "evidence_ref": ref,
                                      "span_ref": self.config_span,
                                      "contribution": "IMPORT deny sequence 10 matches BLOCKED."}],
                         "causal_adequacy": {"rationale": "The applied import policy suppresses the matching path.",
                                             "evidence_refs": [ref]},
                         "alternatives": [{"hypothesis_ref": "H", "disposition": "REFUTED",
                                           "rationale": "The archived route includes a path.",
                                           "evidence_refs": [self.evidence_id]}],
                         "explained_symptoms": ["s1"]},
                        hypotheses=[{"ref": "P", "rationale": report.decision_impact,
                                     "fault_targets": ["CE"], "evidence_assessment": "SUPPORTED",
                                     "supports": [{"meaning": "Applied policy denies the prefix.", "basis_ids": [claim]}]}])

    model = Model()
    config = IMPORT_CONFIG if policy_applies else IMPORT_CONFIG.replace("deny 10", "permit 10")
    app, store = _app(tmp_path, model, config=config, host_policy=HostPolicy(
        readable_devices=frozenset({"CE", "ISP"}),
        allowed_operations=frozenset({READ_BGP_ROUTE, READ_CLI}),
        allowed_config_sections=frozenset({"bgp"}),
    ))
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:shared-claims", question="Why is the target route impaired?",
        requested_read_devices=("CE",),
    ))
    if policy_applies:
        assert result.status is CaseStatus.COMPLETED, result.rendered_answer
        assert result.diagnosis_result.proposal.anchors[0].kind == "CONFIGURATION"
    else:
        assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
        assert result.diagnosis_result is None
    candidate = next(row for row in result.context_pack.epistemic_state.hypotheses if row.ref == "P")
    assert candidate.evidence_assessment == ("SUPPORTED" if policy_applies else "REFUTED")
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 2
    events = result.diagnosis_trace
    reports = [row["payload"] for row in events if row["kind"] == "verification_report"]
    assert len(reports) == 2
    assert [row["investigation"]["physical_reads"] for row in reports] == [0, 1]
    reads = [row["payload"] for row in events if row["kind"] == "evidence_window_delivered"]
    assert len({row["observation_id"] for row in reads}) == 2
    assert len({(row["actor"], row["observation_id"], row["start_byte"], row["end_byte"]) for row in reads}) == len(reads)
    reprojected = [row["payload"] for row in events if row["kind"] == "evidence_working_set_dispatched"
                   and row["payload"]["reprojected_bytes"]]
    assert reprojected
    assert all(row["reprojected_bytes"] <= row["raw_bytes"] for row in reprojected)
