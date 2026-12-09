"""Exercise one tentative mechanism from its first SDK turn to formal adoption."""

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
            return tools_reply("handoff", {"sufficiency": "PARTIAL", "summary": "Local symptom captured."})
        if prompt.startswith("# Hypothesis Verification Agent"):
            verifier += 1
            assert [row["device"] for row in payload["exact_targets"]] == [transit]
            if verifier == 1:
                return tools_reply(*_observe(transit))
            if verifier == 2:
                [window] = working_windows(payload, COMMAND)
                assert window["text"] == CAPTURES[transit]
                assert window["receipt_id"] not in receiver_ids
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
        assert "Save the candidate while important conditions are still unresolved." in prompt
        assert "Use a candidate's predictions to choose material" in prompt
        names = payload["available_tools"]
        assert "claim" not in names and "relate" in names
        pack = payload["context_pack"]
        receiver_ids.update(row["receipt_id"] for row in working_windows(payload, COMMAND))
        candidates = pack.get("epistemic_state", {}).get("hypotheses", ())
        if general == 1:
            assert not candidates and "verify" not in names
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
