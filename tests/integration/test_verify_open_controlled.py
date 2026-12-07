"""Controlled VERIFY_OPEN handoff through assessment and diagnosis."""

import pytest
from native_tool_fixture import ScriptedVerificationFixture
from test_p4_a_1_vertical_slices import IndependentRouteModel, _app

from anthill.case.policies.resolution import HostPolicy
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

async def test_direct_report_supports_non_configuration_conclusion(tmp_path):
    model = IndependentRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:open-nonconfig", scenario_id="scenario:open-nonconfig",
        question="Does CE have the route?", requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-8:]
    assert result.diagnosis_result.proposal.anchors[0].kind == "NON_CONFIGURATION"
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.evidence_assessment == "SUPPORTED"
    assert result.diagnosis_result.proposal.report_refs == (model.report_ref,)
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result


async def test_native_independent_updates_commit_and_reject_atomically(tmp_path):
    import json

    def call(name, args):
        return {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}

    class Model:
        supports_native_tools = True
        general = 0
        packs = []

        async def propose(self, role, instructions, payload, schema):
            return schema.model_validate({"goal": {"symptoms": [{
                "symptom_id": "s1", "description": "CE route is impaired", "object_hints": ["CE"],
            }]}, "seed_hints": ["CE"]})

        async def propose_tools(self, role, instructions, messages, tools):
            self.general += 1
            payload = json.loads(messages[-1]["content"])
            self.packs.append(payload)
            if self.general == 1:
                return call("submit_reasoning_update", {"hypotheses": [
                    {"ref": "local:bad", "mechanism": "Bad candidate"}]})
            if self.general == 2:
                assert payload["admission_feedback"]["code"] == "HYPOTHESIS_DESCRIPTION_REQUIRED"
                return call("submit_reasoning_update", {"hypotheses": [
                    {"ref": "local:H", "mechanism": "Policy blocks route", "rationale": "Route is missing"}]})
            if self.general == 3:
                assert [h["ref"] for h in payload["context_pack"]["epistemic_state"]["hypotheses"]] == ["H"]
                return call("submit_reasoning_update", {"questions": [
                    {"ref": "local:Q", "question": "Does policy block the route?", "hypothesis_refs": ["H"]}]})
            return call("abstain", {"reason": "The policy is not yet verified."})

    model = Model()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:native-updates", scenario_id="scenario:native-updates",
        question="Why is the route missing?", requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert [h.ref for h in result.context_pack.epistemic_state.hypotheses] == ["H"]
    assert [q.ref for q in result.context_pack.epistemic_state.critical_unknowns] == ["Q"]
    with store.transaction(write=False) as tx:
        assert tx.get(result.case_id).status is CaseStatus.ABSTAINED
    admitted = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "diagnosis_turn"]
    assert sum(row["next_action"] == "SUBMIT_REASONING_UPDATE" for row in admitted) == 2


async def test_open_verifier_cannot_read_denied_operation(tmp_path):
    class Model(ScriptedVerificationFixture):
        general = 0
        verifier = 0

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({"goal": {"symptoms": [{
                    "symptom_id": "s1", "description": "CE route is impaired", "object_hints": ["CE"],
                }]}, "seed_hints": ["CE"]})
            if role == "diagnosis.general":
                self.general += 1
                if self.general == 1:
                    return schema.model_validate(
                        {
                            "hypotheses": [
                                {
                                    "ref": "H",
                                    "mechanism": "CE policy impairs the route",
                                    "rationale": "Check the configuration",
                                }
                            ],
                            "action": {
                                "kind": "VERIFY_OPEN",
                                "goal": {
                                    "mode": "premise",
                                    "question": "What is CE's configuration?",
                                    "related_hypotheses": ["H"],
                                },
                                "targets": [{"device": "CE"}],
                            },
                        }
                    )
                return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "Read is unauthorized."}})
            self.verifier += 1
            if self.verifier == 1:
                return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                    "device": "CE", "command": "show running-config bgpd", "purpose": "Check policy",
                }}})
            return schema.model_validate({"action": {"kind": "STOP", "reason": "Read is unauthorized."}})

    model = Model()
    app, store = _app(tmp_path, model, host_policy=HostPolicy(
        readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"}, denied_operations={"READ_CLI"},
    ))
    result = await app.start(StartDiagnosisCommand(
        case_id="case:open-denied", scenario_id="scenario:open-denied",
        question="What is CE's configuration?", requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert model.verifier == 0, result.diagnosis_trace
    actions = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_action_result"]
    assert not any(row["action_kind"] == "READ_CLI" for row in actions)
    [report] = [
        row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_report"
    ]
    assert report["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
    assert report["assignment_ref"].startswith("unissued:")
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not budget.reservations


async def exercise_formal_assignment(tmp_path, monkeypatch, *, check):
    import json

    from test_runtime_p01 import SCOPING, completion, run_case, tools_reply

    seen = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        menu = {row["function"]["name"] for row in wire["tools"]}
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            if "formal" in seen:
                return tools_reply("report", {"status": None, "rationale": "The route check has returned."})
            assert "check_claims" in menu
            payload = json.loads(wire["messages"][-1]["content"])
            catalog = payload["verification_capabilities"]
            assert catalog and all(
                item["authorized_operations"] == ["READ_BGP_ROUTE"] for item in catalog
            )
            seen.append("formal")
            if check:
                [target] = payload["exact_targets"]
                [predicate] = catalog
                return tools_reply(
                    "check_claims",
                    {
                        "claims": [
                            {
                                "role": "DECISIVE",
                                "relevance": "Resolve presence of the selected route.",
                                "claim": {
                                    "predicate": predicate["predicate"],
                                    "subject": {
                                        "object_type": predicate["object_type"],
                                        "identity": target,
                                    },
                                    "scope": {
                                        k: target[k] for k in ("device", "vrf", "afi_safi", "table")
                                    },
                                },
                            }
                        ]
                    },
                )
            return tools_reply("report", {"status": None, "rationale": "No outstanding proof was discharged."})
        if not seen:
            seen.append("general")
            assert "verify_formal" in menu
            return tools_reply("verify_formal", {
                "requested_operation": "READ_BGP_ROUTE",
                "goal": {"mode": "premise", "question": "Is the route present?"},
                "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                             "table": "loc_rib", "prefix": "10.10.10.0/24"}],
            })
        return tools_reply("abstain", {"reason": "Insufficient support."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED and seen == ["general", "formal"]
    with store.transaction(write=False) as tx:
        if check:
            [source] = tx.observations(result.case_id)
            assert source.operation == "READ_BGP_ROUTE" and source.raw_output_refs
        return tx.findings(result.case_id)


async def test_formal_enabled(tmp_path, monkeypatch):
    assert not await exercise_formal_assignment(tmp_path, monkeypatch, check=False)


async def test_formal_catalog_supports_authorized_checker(tmp_path, monkeypatch):
    [finding] = await exercise_formal_assignment(tmp_path, monkeypatch, check=True)
    # This adapter retains raw stdout. It has not issued a typed route witness.
    assert finding.checker_id == "core.exists.v1"
    assert finding.assertion_truth.value == "UNKNOWN"
    assert finding.reason_code == "PROOF_INSUFFICIENT"
    assert "bgp_route.witness" in finding.missing_requirements and not finding.evidence_refs
