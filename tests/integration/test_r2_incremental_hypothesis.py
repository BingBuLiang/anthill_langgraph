"""Exercise tentative mechanism admission and independent revision on the SDK wire."""

import json

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import claim, claim_rows, working_windows
from test_r1_multihop_integration import CAPTURES, COMMAND, SEED, TRANSIT, _checked_wire, _environment, _observe
from test_runtime_p01 import events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI


async def test_tentative_hypothesis_guides_follow_up_and_independent_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(CAPTURES))
    transit = TRANSIT[0]
    mechanism = "Route disposal on the unseeded transit may interrupt service channel A."
    alternative = "A downstream return-path limitation may interrupt service channel A."
    statement = "The queried transit reports disposal of channel A."
    gap = "The downstream return path was not observed."
    general = verifier = 0
    report_ref = None
    first_version = None
    receiver_ids = set()

    def provider(messages, payload):
        nonlocal general, verifier, report_ref, first_version
        prompt = messages[0]["content"]
        if prompt.startswith("# Scoping Agent"):
            if not working_windows(payload, COMMAND):
                return tools_reply(*_observe(SEED))
            return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})
        if prompt.startswith("# Hypothesis Verification Agent"):
            verifier += 1
            assert {row["device"] for row in payload["exact_targets"]} == set(CAPTURES)
            assert [row["fault_targets"] for row in payload["context"]["cognition_graph"]["nodes"]
                    if row["kind"] == "hypothesis"] == [[transit]]
            if verifier == 1:
                return tools_reply(*_observe(transit))
            if verifier == 2:
                [window] = working_windows(payload, COMMAND)
                assert window["text"] == CAPTURES[transit]
                assert window["source_ref"] not in receiver_ids
                return tools_reply("claim", {"claims": [
                    claim(statement, basis=[window["evidence_ref"]], verdict="SUPPORTED",
                          rationale="The local result explicitly reports disposal."),
                ]})
            premise = claim_rows(payload)[statement]["version_ref"]
            if verifier == 3:
                return tools_reply("relate", {"relations": [{
                    "source_ref": premise, "target_ref": first_version, "relation": "SUPPORTS",
                    "reason": "The transit reports the specific disposition predicted by the candidate.",
                }]})
            return tools_reply("report", {
                "status": "PROVISIONAL", "basis_refs": [premise],
                "rationale": "Local disposal corroborates the premise. Incident attribution is still open.",
                "unresolved": [gap],
            })

        general += 1
        assert "Register the candidate while important causal conditions remain unresolved." in prompt
        assert "Reserve the evidence standards for verification and final diagnosis" in prompt
        assert "Use a candidate's predictions to choose material" in prompt
        names = payload["available_tools"]
        assert "claim" not in names and "relate" in names
        pack = payload["context_pack"]
        receiver_ids.update(row["source_ref"] for row in working_windows(payload, COMMAND))
        candidates = pack.get("epistemic_state", {}).get("hypotheses", ())
        if general == 1:
            assert not candidates and "verify" not in names
            assert not pack.get("prior_verification_reports")
            assert not pack.get("cognition_graph", {}).get("nodes")
            assert [row["device"] for row in working_windows(payload, COMMAND)] == [SEED]
            return tools_reply("hypothesize", {"hypotheses": [
                {"mechanism": mechanism, "rationale": "The symptom allows a transit disposition problem.",
                 "fault_targets": [transit]},
                {"mechanism": alternative, "rationale": "The return path is unobserved.",
                 "fault_targets": [TRANSIT[1]]},
            ]})
        active = next(row for row in candidates if row["mechanism"] == mechanism)
        pending = next(row for row in candidates if row["mechanism"] == alternative)
        assert pending.get("evidence_assessment") is None
        if general == 2:
            first_version = active["version_ref"]
            assert active.get("evidence_assessment") is None
            assert "observe" in names and "verify" in names
            return tools_reply("observe", {
                "device": transit, "command": COMMAND,
                "purpose": "Distinguish local route disposal from a downstream return-path condition.",
            })
        if general == 3:
            assert any(row["text"] == CAPTURES[transit] for row in working_windows(payload, COMMAND))
            return tools_reply("verify", {
                "question": "Does local route disposal on the transit account for the loss of channel A?",
                "rationale": "Independent confirmation distinguishes the candidates.",
                "coverage": "full_mechanism", "purpose": "confirm", "target_hypotheses": [first_version],
                "focus_devices": [transit],
            })
        if general == 4:
            report = payload["feedback"]
            report_ref = report["report_ref"]
            assert report["status"] == "PROVISIONAL"
            premise = claim_rows(payload, key="context_pack")[statement]["version_ref"]
            return tools_reply("revise", {
                "ref": first_version, "status": "PROVISIONAL", "rationale": report["rationale"],
                "basis_refs": [premise], "report_refs": [report_ref],
            })
        assert active["version_ref"] != first_version
        return tools_reply("respond", {
            "decision": "partial", "summary": "Independent investigation corroborated local route disposal.",
            "hypotheses": [active["version_ref"]], "reports": [report_ref], "unresolved": [gap],
        })

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED, *TRANSIT),
        question=f"{SEED} cannot reach service channel A.", excluded_fault_targets=(SEED,),
        scoping_limits=ScopingLimits(max_calls=4, case_reserve=()), first_action_batch=True,
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.NETWORK_READ: 10},
    )
    if errors:
        raise errors[0]
    assert (general, verifier, result.diagnostic_decision) == (5, 4, "partial")
    gda_requests = [
        wire for path in sorted(tmp_path.glob("sdk-*.json"))
        if (wire := json.loads(path.read_text()))["messages"][0]["content"].startswith("# General Diagnosis Agent")
    ]
    tools = {row["function"]["name"]: row["function"] for row in gda_requests[0]["tools"]}
    definition = tools["hypothesize"]
    assert "tentative causal explanation" in definition["description"]
    assert "conditions are still unresolved" in definition["description"]
    parameters = definition["parameters"]
    assert parameters["required"] == ["hypotheses"]
    assert parameters["$defs"]["Candidate"]["required"] == ["mechanism", "rationale", "fault_targets"]
    verifier = next(row["function"] for row in gda_requests[1]["tools"] if row["function"]["name"] == "verify")
    assert "unresolved condition of an unassessed mechanism" in verifier["description"]
    [prior] = result.context_pack.prior_verification_reports
    assert prior["adopted_in_revise"] and prior["adopted_in_response"] and prior["delivered"]
    assert not prior["eligible_for_rca"]
    assert len(events(result, "verification_started")) == 1
    with store.transaction(write=False) as tx:
        first = tx.observations(result.case_id)[0]
    recovered = await VerificationCaseApplication(
        environment=_environment(CAPTURES), domain_store=store, allow_model_raw_output=True,
    ).recover_diagnosis(result.case_id, current_epochs=ContextEpochs(
        config_epoch=first.payload["config_epoch"], state_epoch=first.payload["state_epoch"],
    ))
    assert recovered["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    graph = recovered["current_epistemic"]["cognition_graph"]
    assert any(row["relation"] == "SUPPORTS" and row["source"]["ref"].startswith("claim:")
               for row in graph["relations"])


@pytest.mark.parametrize("invalid", ["unknown-target", "excluded-target", "archive-locator", "foreign-span"])
async def test_tentative_hypothesis_rejects_invalid_target_or_supplied_source(tmp_path, monkeypatch, invalid):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(CAPTURES))
    turns = 0
    foreign_span = None

    if invalid == "foreign-span":
        origin = tmp_path / "origin"
        origin.mkdir()

        def foreign_provider(_, payload):
            nonlocal foreign_span
            if not (windows := working_windows(payload, COMMAND)):
                return tools_reply(*_observe(SEED))
            [window] = windows
            foreign_span = window["evidence_ref"]
            return tools_reply("respond", {
                "decision": "partial", "summary": "The seed reports loss of service channels.",
                "basis": [foreign_span], "unresolved": ["The location of the disruption."],
            })

        source, source_errors = _checked_wire(foreign_provider, origin)
        with monkeypatch.context() as source_patch:
            historical, historical_store = await run_case(
                origin, source_patch, source, operations={READ_CLI}, devices=(SEED,),
                case_id="case:other-diagnosis", first_action_batch=True,
            )
        if source_errors:
            raise source_errors[0]
        assert historical.diagnostic_decision == "partial"
        foreign_span = stored_material(historical_store, historical.case_id)[foreign_span]
        assert foreign_span.startswith("span:")

    def provider(_, payload):
        nonlocal turns
        turns += 1
        if turns == 1:
            return tools_reply(*_observe(SEED))
        if turns == 2:
            [window] = working_windows(payload, COMMAND)
            candidate = {
                "mechanism": "The transit route may discard the affected traffic.",
                "rationale": "This would explain the reachability symptom.",
                "fault_targets": [TRANSIT[0]],
            }
            if invalid == "unknown-target":
                candidate["fault_targets"] = ["absent-device"]
            elif invalid == "excluded-target":
                candidate["fault_targets"] = [SEED]
            elif invalid == "archive-locator":
                candidate["grounds"] = [window["ref"]]
            else:
                candidate["grounds"] = [foreign_span]
            return tools_reply("hypothesize", {"hypotheses": [candidate]})
        assert payload["admission_feedback"]["committed"] is False
        assert not payload.get("committed_hypothesis_refs")
        assert "verify" not in payload["available_tools"]
        return tools_reply("respond", {"decision": "abstain", "summary": "The cause remains unresolved."})

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED, TRANSIT[0]),
        question=f"{SEED} cannot reach channel A.", excluded_fault_targets=(SEED,),
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert turns == 3 and result.diagnostic_decision == "abstain"
    assert not result.context_pack.epistemic_state.hypotheses
