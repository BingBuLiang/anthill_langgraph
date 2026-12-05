"""Direct evidence-to-conclusion flow through the application and SQLite."""

import pytest
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import ScriptedVerificationFixture
from test_p4_a_1_vertical_slices import _app, inspect_stdout
from test_p4_a_2_vertical_slices import event_rows

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import AlternativeJudgment, DecisionBasis, FaultAnchor
from anthill.contracts.enums import CaseStatus


def test_conclusion_schema_uses_evidence_references():
    for model in (FaultAnchor, DecisionBasis, AlternativeJudgment):
        assert "finding_refs" not in model.model_json_schema()["properties"]
    schema = FaultAnchor.model_json_schema()
    assert "localization" in schema["required"]
    assert "subject_key" not in schema["properties"]


class DirectConclusionModel:
    def __init__(self, invalid=False, prior=False, cli=False):
        self.cli = cli
        self.calls = 0
        self.invalid = invalid
        self.prior = prior
        self.roles = []
        self.evidence_id = None

    inspect_call = 2

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload, {"goal": {"symptoms": [{
                "symptom_id": "s1", "description": "CE has a route", "object_hints": ["CE"],
            }]}})
        assert role == "diagnosis.general"
        self.calls += 1
        if self.calls == 1:
            if self.cli:
                return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                    "device": "CE", "command": "show ip ospf neighbor json",
                    "purpose": "Inspect CE route",
                }}})
            return schema.model_validate({"action": {"kind": "READ_NETWORK", "request": {
                "device": "CE", "operation": "READ_BGP_ROUTE",
                "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                "args": {"prefix": "10.10.10.0/24"},
                "purpose": "Inspect CE route",
            }}})
        pack = payload["context_pack"]
        assert pack.get("evidence_summary"), (pack, payload.get("admission_feedback"))
        evidence = pack["evidence_summary"][0]
        if self.calls == self.inspect_call:
            query = "ospf" if self.cli else "10.10.10.0/24"
            return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], query)})
        self.evidence_id = evidence["evidence_id"]
        hyp = {
            "ref": "H", "mechanism": "The route is present", "rationale": "CE reports the route",
            "fault_targets": ["CE"],
            "supports": [{"meaning": "The observed route", "basis_ids": [self.evidence_id]}],
        }
        if self.prior and self.calls == 3:
            return schema.model_validate({
                "hypotheses": [hyp], "action": {"kind": "LOAD_SKILL", "request": {
                    "query": "BGP", "purpose": "Context",
                }},
            })
        if self.invalid and self.calls > 3:
            return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "Invalid basis"}})
        basis = "ev:missing" if self.invalid else self.evidence_id
        return schema.model_validate({"hypotheses": [] if self.prior else [hyp], "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H"],
            "anchors": [{"hypothesis_ref": "H", "kind": "NON_CONFIGURATION", "device": "CE",
                         "localization": "CE route or policy entry", "evidence_ref": self.evidence_id,
                         "contribution": "Route observed"}],
            "causal_adequacy": {
                "rationale": "Route explains observation", "evidence_refs": [basis],
            },
            "explained_symptoms": ["s1"],
        }})


class IndependentlyVerifiedConclusionModel(ScriptedVerificationFixture, DirectConclusionModel):
    requested = False
    assessment_ref = None
    checked = False

    @property
    def proposition(self):
        return (
            "The OSPF neighbor appears in Full state in the CE observation"
            if self.cli else "The route is present"
        )

    async def propose(self, role, instructions, payload, schema):
        query = "Full" if self.cli else "10.10.10.0/24"
        if role == "diagnosis.verifier":
            self.roles.append(role)
            [source] = payload["context"]["evidence_summary"]
            if not self.checked:
                self.checked = True
                return schema.model_validate({"action": inspect_stdout(source["observation_id"], query)})
            assert any(query in row["text"] for row in payload["evidence_working_set"])
            return schema.model_validate(
                {
                    "action": {
                        "kind": "STOP",
                        "reason": "The supplied observation answers the scoped question.",
                        "assessments": [
                            {
                                "assessment": "SUPPORTED",
                                "basis_refs": [
                                    {
                                        "source": source["evidence_id"],
                                        "quote": payload["evidence_working_set"][0]["text"],
                                    }
                                ],
                                "hypothesis_relations": [
                                    {
                                        "hypothesis_ref": "H",
                                        "relation": "SUPPORTS",
                                        "explanation": self.proposition,
                                    }
                                ],
                                "explanation": (
                                    "The delivered source directly shows the stated observation."
                                ),
                            }
                        ],
                    }
                }
            )
        if role == "diagnosis.general" and self.calls == (3 if self.prior else 2) and not self.requested:
            self.requested = True
            targets = [{"device": "CE"}]
            if not self.cli:
                targets.append({"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                "table": "loc_rib", "prefix": "10.10.10.0/24"})
            return schema.model_validate(
                {
                    **(
                        {}
                        if self.prior
                        else {
                            "hypotheses": [
                                {
                                    "ref": "H",
                                    "mechanism": self.proposition,
                                    "rationale": "Check what the captured CE output establishes.",
                                    "fault_targets": ["CE"],
                                }
                            ]
                        }
                    ),
                    "action": {
                        "kind": "VERIFY_OPEN",
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": "H",
                            "investigation_focus": self.proposition,
                        },
                        "targets": targets,
                    },
                }
            )
        turn = await super().propose(role, instructions, payload, schema)
        if role != "diagnosis.general" or turn.action.kind != "CONCLUDE":
            return turn
        if self.assessment_ref is None:
            self.assessment_ref = payload["feedback"].agent_assessment.basis_assessment_refs[0]
        data = turn.model_dump(mode="json", exclude_unset=True)
        data["hypotheses"] = [{
            "ref": "H", "evidence_assessment": "SUPPORTED",
            "supports": [{"meaning": self.proposition, "basis_ids": [self.assessment_ref]}],
        }]
        return schema.model_validate(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [False, True])
async def test_direct_evidence_conclusion_persisted(tmp_path, prior):
    model = IndependentlyVerifiedConclusionModel(prior=prior)
    app, store = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:direct", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.COMPLETED, outcome.diagnosis_trace[-8:]
    assert outcome.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert "diagnosis.verifier" in model.roles
    with store.transaction(write=False) as tx:
        assert tx.get("case:direct").diagnosis_result == outcome.diagnosis_result
    turn = event_rows(outcome, "diagnosis_turn")[-1]
    assert turn["host_admission"] == "ACCEPTED_GROUNDED_AGENT_JUDGMENT"
    assert next(check for check in turn["host_checks"] if check["code"] == "C2")["passed"] is True
    stopped = event_rows(outcome, "diagnosis_stopped")[-1]
    hypothesis = next(row for row in stopped["epistemic_state"]["hypotheses"] if row["ref"] == "H")
    assert hypothesis["explanation_status"] == "ADEQUATE"
    assert stopped["l5_input"]["conclude_eligible"] is True


@pytest.mark.asyncio
async def test_raw_cli_evidence_can_close_after_independent_review(tmp_path):
    model = IndependentlyVerifiedConclusionModel(cli=True)
    app, store = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:raw-direct", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.COMPLETED, outcome.diagnosis_trace[-8:]
    assert outcome.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert "diagnosis.verifier" in model.roles
    with store.transaction(write=False) as tx:
        assert tx.evidence("case:raw-direct")[0].fact["kind"] == "raw_cli"


@pytest.mark.asyncio
async def test_invalid_decision_evidence_is_rejected(tmp_path):
    model = DirectConclusionModel(invalid=True)
    app, _ = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:invalid", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.ABSTAINED
    assert any(
        "EVIDENCE_NOT_FOUND" in row["reason"]
        for row in event_rows(outcome, "diagnosis_turn_rejected")
    )
    assert outcome.diagnosis_result is None


async def test_selected_refuted_hypothesis_cannot_complete_case(tmp_path):
    class ContradictoryConclusion(DirectConclusionModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.general" and self.calls == 3:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "SELECTED_HYPOTHESIS_REFUTED"
                assert "H" in feedback["reason"] and "ABSTAIN" in feedback["reason"]
                return schema.model_validate({"action": {
                    "kind": "ABSTAIN", "reason": "The selected mechanism was refuted.",
                }})
            turn = await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.general" and self.calls == 3:
                data = turn.model_dump(mode="json")
                data["action"]["alternatives"] = [{
                    "hypothesis_ref": "H", "disposition": "REFUTED",
                    "rationale": "The evidence refutes this mechanism.",
                    "evidence_refs": [self.evidence_id],
                }]
                return schema.model_validate(data)
            return turn

    model = ContradictoryConclusion()
    app, store = _app(tmp_path, model)
    case_id = "case:refuted"
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:refuted", question="Does CE have the route?",
        requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnosis_result is None
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).diagnosis_result is None


async def test_reachability_conclusion_keeps_open_downstream_question(tmp_path):
    class PrematureConclusion(DirectConclusionModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({})
            if self.calls == 3:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "REACHABILITY_PATH_QUESTIONS_OPEN"
                assert feedback["open_path_questions"][0]["target_objects"] == ["ISP"]
                return schema.model_validate({"action": {
                    "kind": "ABSTAIN", "reason": "The downstream forwarding state is unknown.",
                }})
            turn = await super().propose(role, instructions, payload, schema)
            if self.calls == 3:
                data = turn.model_dump(mode="json")
                data["action"]["explained_symptoms"] = ["symptom-1"]
                data["critical_unknowns"] = [{
                    "ref": "path", "hypothesis_refs": ["H"], "target_objects": ["ISP"],
                    "question": "Does the downstream ISP carry traffic to the destination?",
                }]
                return schema.model_validate(data)
            return turn

    app, _ = _app(tmp_path, PrematureConclusion())
    result = await app.start(StartDiagnosisCommand(
        case_id="case:open-path", scenario_id="scenario:direct",
        question="Destination 10.10.10.10 is unreachable from CE.",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert any(row["reason"] == "REACHABILITY_PATH_QUESTIONS_OPEN"
               for row in event_rows(result, "diagnosis_turn_rejected"))


@pytest.mark.parametrize("load_skill", [False, True])
async def test_vrrp_checklist_is_loaded_on_request(tmp_path, load_skill):
    class VrrpModel:
        def __init__(self):
            self.calls = 0

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({})
            self.calls += 1
            pack = payload["context_pack"]
            if self.calls == 1:
                assert not pack.get("knowledge_slices")
                assert any(row["skill_id"] == "diagnostic.vrrp" and not row.get("loaded_sections")
                           for row in pack["skill_catalog"])
                if load_skill:
                    return schema.model_validate({"action": {"kind": "LOAD_SKILL", "request": {
                        "skill_id": "diagnostic.vrrp", "purpose": "Understand VRRP before investigation",
                    }}})
            else:
                assert load_skill and self.calls == 2
                assert pack["skill_feedback"]["status"] == "LOADED"
                [skill] = pack["knowledge_slices"]
                assert skill["skill_id"] == "diagnostic.vrrp"
                assert "real interface address" in skill["content"]
            return schema.model_validate({"action": {
                "kind": "ABSTAIN", "reason": "Peer observations have not been collected.",
            }})

    model = VrrpModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:vrrp-checklist", scenario_id="scenario:vrrp",
        question="CE and ISP report VRRP dual-master.",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert model.calls == (2 if load_skill else 1)
    deliveries = event_rows(result, "diagnosis_knowledge_delivered")
    vrrp_refs = [ref for delivery in deliveries for ref in delivery["knowledge_refs"]
                 if ref.startswith("diagnostic.vrrp:SKILL@")]
    assert bool(vrrp_refs) is load_skill


async def test_route_capture_cannot_be_used_as_configuration_anchor(tmp_path):
    class MissingConfiguration(DirectConclusionModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.general" and self.calls == 3:
                assert payload["admission_feedback"]["code"] == "CONFIGURATION_ANCHOR_WRONG_SOURCE"
                return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "No configuration sampled."}})
            proposal = await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.general" and proposal.action.kind == "CONCLUDE":
                data = proposal.model_dump(mode="json")
                data["action"]["anchors"][0]["kind"] = "CONFIGURATION"
                return schema.model_validate(data)
            return proposal

    app, _ = _app(tmp_path, MissingConfiguration())
    result = await app.start(StartDiagnosisCommand(
        case_id="case:route-anchor", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnosis_result is None
    [rejection] = event_rows(result, "diagnosis_turn_rejected")
    assert rejection["admission_issue"]["code"] == "CONFIGURATION_ANCHOR_WRONG_SOURCE"
