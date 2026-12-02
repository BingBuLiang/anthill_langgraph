"""Controlled VERIFY_OPEN handoff through assessment and diagnosis."""

from test_p4_a_1_vertical_slices import DirectRouteModel, _app, inspect_stdout

from anthill.case.policies.resolution import HostPolicy
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus


async def test_open_assessment_supports_non_configuration_conclusion(tmp_path):
    class Model(DirectRouteModel):
        claim = None

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping" or (role == "diagnosis.general" and not self.calls):
                return await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.verifier":
                evidence = payload["context"]["evidence_summary"][0]
                if not self.claim:
                    self.claim = "inspected"
                    return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], "10.10.10.0/24")})
                return schema.model_validate({"action": {
                    "kind": "STOP", "reason": "The route was observed.",
                    "assessment": {
                        "assessment": "SUPPORTED", "basis_refs": [evidence["evidence_id"]],
                        "hypothesis_relations": [{
                            "hypothesis_ref": "H", "relation": "SUPPORTS",
                            "explanation": "Supports the assigned route hypothesis.",
                        }],
                        "explanation": "The route is present in the delivered output.",
                    },
                }})
            self.calls += 1
            pack = payload["context_pack"]
            if self.calls == 2:
                return schema.model_validate({
                    "hypotheses": [{"ref": "H", "mechanism": "The route is present",
                                    "rationale": "Check the local route", "fault_targets": ["CE"]}],
                    "action": {"kind": "VERIFY_OPEN", "hypothesis_refs": ["H"],
                               "question": "Is the local route present?", "targets": [
                                   {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                    "table": "loc_rib", "prefix": "10.10.10.0/24"}, {"device": "CE"}]}, 
                })
            evidence = pack["evidence_summary"][0]
            if self.calls == 3:
                report = payload["feedback"]
                self.claim = report.agent_assessment.basis_assessment_refs[0]
                assert any(node["id"] == self.claim for node in pack["reasoning_graph"]["nodes"])
                return schema.model_validate({"action": inspect_stdout(
                    evidence["observation_id"], "10.10.10.0/24",
                )})
            return schema.model_validate({
                "hypotheses": [{"ref": "H", "rationale": "The scoped observation supports this hypothesis.",
                                "evidence_assessment": "SUPPORTED", "supports": [
                                    {"meaning": "Route observed", "basis_ids": [self.claim]}]}],
                "action": {"kind": "CONCLUDE", "selected_hypotheses": ["H"],
                           "anchors": [{"hypothesis_ref": "H", "kind": "NON_CONFIGURATION", "device": "CE",
                                        "localization": "CE route or policy entry", "evidence_ref": evidence["evidence_id"],
                                        "contribution": "Route observed"}],
                           "causal_adequacy": {"rationale": "Route explains observation",
                                               "evidence_refs": [evidence["evidence_id"]]},
                           "explained_symptoms": ["s1"]},
            })

    model = Model()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:open-nonconfig", scenario_id="scenario:open-nonconfig",
        question="Does CE have the route?", requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-8:]
    assert result.diagnosis_result.proposal.anchors[0].kind == "NON_CONFIGURATION"
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.evidence_assessment == "SUPPORTED"
    assert model.claim in str(hypothesis.supports)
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
            }]}, "scope_prior": {"observation_targets": ["CE"]}})

        async def propose_tools(self, role, instructions, messages, tools):
            self.general += 1
            payload = json.loads(messages[-1]["content"])
            self.packs.append(payload)
            if self.general == 1:
                return call("update_hypotheses", {"hypotheses": [
                    {"ref": "bad", "mechanism": "Bad candidate"}]})
            if self.general == 2:
                assert payload["admission_feedback"]["code"] == "HYPOTHESIS_DESCRIPTION_REQUIRED"
                return call("update_hypotheses", {"hypotheses": [
                    {"ref": "H", "mechanism": "Policy blocks route", "rationale": "Route is missing"}]})
            if self.general == 3:
                assert [h["ref"] for h in payload["context_pack"]["epistemic_state"]["hypotheses"]] == ["H"]
                return call("update_critical_unknowns", {"critical_unknowns": [
                    {"ref": "Q", "question": "Does policy block the route?", "hypothesis_refs": ["H"]}]})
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
    assert {"UPDATE_HYPOTHESES", "UPDATE_CRITICAL_UNKNOWNS"} <= {row["next_action"] for row in admitted}


async def test_open_verifier_cannot_read_denied_operation(tmp_path):
    class Model:
        general = 0
        verifier = 0

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({"goal": {"symptoms": [{
                    "symptom_id": "s1", "description": "CE route is impaired", "object_hints": ["CE"],
                }]}, "scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.general":
                self.general += 1
                if self.general == 1:
                    return schema.model_validate({"hypotheses": [{"ref": "H", "mechanism": "CE policy impairs the route",
                                                  "rationale": "Check the configuration"}], "action": {
                        "kind": "VERIFY_OPEN", "hypothesis_refs": ["H"], "question": "What is CE's configuration?",
                        "targets": [{"device": "CE"}],
                    }})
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
    assert model.verifier >= 1, result.diagnosis_trace
    actions = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_action_result"]
    assert any(row["action_kind"] == "READ_CLI" and row["outcome"] != "SUCCEEDED" for row in actions), actions
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not budget.reservations
