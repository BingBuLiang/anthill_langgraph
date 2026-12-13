"""Free production-chain convergence and multiple verified cross-hop mechanisms."""

import json
import os
from argparse import Namespace
from collections import Counter
from pathlib import Path

import pytest
import test_runtime_p01 as runtime_fixture
from gda_fixtures import sdk_feedback
from test_p3_s5_verification import claim, working_windows
from test_runtime_p01 import completion, events, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.report_admission import committed_report, report_delivery_record_matches
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.capabilities import CapabilityRegistry

SEED = "SEED_CLIENT"
TRANSIT = ("TRANSIT_A", "TRANSIT_B")
DENIED = "OUTSIDE_DELEGABLE_SCOPE"
COMMAND = "display diagnostic detail"
CAPTURES = {
    SEED: "Observed symptom: neither service channel reaches the far end.\n",
    TRANSIT[0]: "Service channel A route: discarded at transit A.\n",
    TRANSIT[1]: "Service channel B route: discarded at transit B.\n",
}


def _environment(captures):
    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 1, "devices": list(captures),
                        "device_count": len(captures)}
            else:
                device = payload["device_name"]
                assert payload["command"] == COMMAND
                body = {"status": "success", "device_name": device,
                        "command_executed": COMMAND, "result": captures[device]}
            return HTTPReply(200, json.dumps(body).encode())

    return CTBenchEnvironment(Replay(), 1, {device: (COMMAND,) for device in captures})


def _task_interpretation():
    return completion(content={"goal": {"symptoms": [{
        "symptom_id": "service", "description": "Both service channels from SEED_CLIENT are unreachable.",
        "object_hints": [SEED],
    }]}, "seed_hints": [SEED]})


def _observe(device):
    return "observe", {"device": device, "command": COMMAND, "purpose": "Collect the local channel state."}


def _checked_wire(provider, parent):
    errors = []
    requests = []

    def dispatch(request):
        try:
            wire = json.loads(request.content)
            if "tools" not in wire:
                return _task_interpretation()
            requests.append(wire)
            (parent / f"sdk-{len(requests):02d}.json").write_text(json.dumps(wire))
            return provider(wire["messages"], json.loads(wire["messages"][-1]["content"]))
        except Exception as exc:
            errors.append(exc)
            raise

    return dispatch, errors


async def test_empty_query_reuse_then_fresh_observation_and_structure_reset_progress(tmp_path, monkeypatch):
    env = _environment({SEED: CAPTURES[SEED], TRANSIT[0]: CAPTURES[TRANSIT[0]]})
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: env)
    repeated = ("explore", {"mode": "LIST_DEVICES"})
    phase = 0

    def provider(messages, payload):
        nonlocal phase
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("respond", {"decision": "abstain", "summary": "One local observation is available."})
        phase += 1
        feedback = sdk_feedback(messages)
        if phase == 1:
            return tools_reply("explore", {"mode": "FIND_PATH", "path_query": {
                "kind": "STRUCTURAL",
                "start": {"object_type": "DEVICE", "identity": {"device": SEED}},
                "target": {"object_type": "DEVICE", "identity": {"device": TRANSIT[0]}},
            }}, repeated)
        if phase == 2:
            path = feedback["call-0"]["evidence_access_feedback"]
            assert path["path_result"]["completeness"] == "UNKNOWN" and not path["new_knowledge"]
            empty = feedback["call-1"]["evidence_access_feedback"]
            assert empty["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
            assert "still unknown" in empty["meaning"] and not empty["new_knowledge"]
            return tools_reply(*repeated, _observe(SEED))
        if phase == 3:
            reused = feedback["call-0"]["evidence_access_feedback"]
            assert reused["code"] == "QUERY_CONTEXT_CHANGED"
            assert "final_instruction" not in payload
            [window] = material_ranges(payload)
            return tools_reply("structure_update", {"assertions": [{
                "subject": SEED,
                "basis_refs": [window["source_ref"]],
            }]})
        if phase == 4:
            assert feedback["call-0"]["results"][0]["outcome"] == "WRITTEN"
            return tools_reply(*repeated)
        updated = feedback["call-0"]["evidence_access_feedback"]
        assert updated["status"] == "OK"
        assert [row["object"]["identity"]["device"] for row in updated["devices"]] == [SEED]
        return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED, TRANSIT[0]),
        question="SEED_CLIENT cannot reach the service.",
        scoping_limits=ScopingLimits(max_reads=3, max_calls=8, case_reserve=()), first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert phase == 5 and result.diagnostic_decision == "abstain"
    queries = [row for row in events(result, "evidence_access") if row["operation"] == "query_topology"]
    assert [row["backend_executed"] for row in queries] == [True, True, False, True]
    assert queries[2]["status"] == "REUSED_QUERY"
    assert queries[1]["parameters_sha256"] == queries[-1]["parameters_sha256"]
    progress = {row["round"]: row for row in events(result, "scoping_turn") if "no_progress" in row}
    assert progress[1]["progress_effect"] == "INCREMENT"
    assert progress[2]["progress_effect"] == "RESET"
    assert progress[2]["progress_basis"] == ["COMMITTED_OBSERVATION"]
    assert {"DELIVERED_RAW", "COMMITTED_TOPOLOGY"} <= set(progress[3]["progress_basis"])
    budget = result.termination["verification_budget_used"]
    assert budget["NETWORK_READ"] == 1
    assert all(budget[key] > 0 for key in ("EVIDENCE_ACCESS", "ARCHIVE_SCAN_BYTES", "MODEL_RAW_BYTES", "LLM_CALL"))


@pytest.mark.parametrize("decision", ["complete", "partial"])
async def test_two_unseeded_mechanisms_are_independently_investigated_and_recoverable(decision, tmp_path, monkeypatch):
    env = _environment(CAPTURES | {DENIED: "This capture must not be read.\n"})
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: env)
    turns = Counter()
    answers = {}
    anchors = {}
    mechanisms = {
        device: f"Local route disposal on {device} blocks its service channel." for device in TRANSIT
    }

    def provider(messages, payload):
        role = messages[0]["content"].splitlines()[0]
        if role == "# Scoping Agent":
            if "scoping_request" in payload:
                turns["directed"] += 1
                assert payload["scoping_request"]["focus_devices"] == [TRANSIT[1]]
                if turns["directed"] == 1:
                    return tools_reply(*_observe(DENIED))
                assert "DISCOVER_DEVICE_NOT_AUTHORIZED" in json.dumps(messages)
                return tools_reply("report", {"answer_status": "UNANSWERED"})
            turns[role] += 1
            if turns[role] == 1:
                return tools_reply(*_observe(SEED))
            return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})
        if role == "# Hypothesis Verification Agent":
            [device] = payload["goal"]["mechanism_fault_targets"]
            assert payload["goal"]["investigation_focus"] == [{"device": device}]
            assert {target["device"] for target in payload["exact_targets"]} == {SEED, *TRANSIT}
            assert device in TRANSIT
            turns[device] += 1
            round_in_assignment = turns[device]
            if device == TRANSIT[0]:
                if round_in_assignment == 1:
                    return tools_reply("request_discovery", {
                        "question": "What can be established about the far attachment?",
                        "purpose": "Consider alternative evidence without changing the parent grant.",
                        "focus_devices": [TRANSIT[1]],
                    })
                round_in_assignment -= 1
            if round_in_assignment == 1:
                visible = {row["device"] for row in payload["context"].get("materials", ())}
                # The new grant includes both transits. Only the first has been read.
                assert visible == ({TRANSIT[0]} if device == TRANSIT[1] else set())
                if visible:
                    assert any(row["text"] == CAPTURES[TRANSIT[0]]
                               for row in working_windows(payload, COMMAND))
                return tools_reply(*_observe(device))
            if round_in_assignment == 2:
                [window] = [row for row in working_windows(payload, COMMAND) if row["device"] == device]
                assert window["device"] == device and window["text"] == CAPTURES[device]
                return tools_reply("claim", {"claims": [claim(
                    f"{device} reports disposal of its service channel.",
                    basis=[window["evidence_ref"]], verdict="SUPPORTED",
                    rationale="This capture explicitly reports the local disposal state.",
                )]})
            [assessment] = [node for node in payload["context"]["cognition_graph"]["nodes"]
                            if node["kind"] == "claim" and device in node["statement"]]
            supported = decision == "complete" or device == TRANSIT[0]
            return tools_reply("report", {
                "status": "SUPPORTED" if supported else "PROVISIONAL",
                "basis_refs": [assessment["version_ref"]],
                "rationale": ("The local disposal was established for the assigned service channel."
                              if supported else "Impact on the second channel remains unverified."),
                "unresolved": [] if supported else ["The second channel's incident impact."],
            })

        assert role == "# General Diagnosis Agent"
        turns[role] += 1
        turn = turns[role]
        if turn == 1:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": mechanism, "rationale": "Check each transit independently.", "fault_targets": [device],
            } for device, mechanism in mechanisms.items()]})
        hypotheses = {row["fault_targets"][0]: row["version_ref"]
                      for row in payload["context_pack"]["epistemic_state"]["hypotheses"]}
        if turn in {3, 4}:
            device = TRANSIT[turn - 3]
            answers[device] = payload["feedback"]["report_ref"]
            [window] = [row for row in working_windows(payload, COMMAND) if row["device"] == device]
            anchors[device] = {
                "device": device, "kind": "NON_CONFIGURATION", "object": "Service channel route",
                "entry": window["text"].strip(), "evidence": window["evidence_ref"],
            }
        if turn in {2, 3}:
            device = TRANSIT[turn - 2]
            return tools_reply("verify", {
                "question": mechanisms[device], "rationale": "Check the channel's independent contribution.",
                "coverage": "full_mechanism", "purpose": "confirm",
                "target_hypotheses": [hypotheses[device]], "focus_devices": [device],
            })
        if decision == "partial":
            return tools_reply("respond", {
                "decision": "partial", "summary": "The first service channel has a verified transit fault.",
                "hypotheses": [hypotheses[TRANSIT[0]]], "reports": [answers[TRANSIT[0]]],
                "basis": [anchors[TRANSIT[0]]["evidence"]],
                "unresolved": ["The second channel's incident impact remains unresolved."],
            })
        if turn == 5:
            assert any(issue["code"] == "EXCLUDED_FAULT_TARGET" for issue in payload["admission_feedback"]["errors"])
        return tools_reply("respond", {
            "decision": "complete", "summary": "The two transit disposals explain the channel outage.",
            "selected": [{
                "hypothesis": hypotheses[device], "reports": [answers[device]],
                "anchor": anchors[device] | ({"device": SEED} if turn == 4 and device == TRANSIT[0] else {}),
            } for device in TRANSIT],
            "basis": [anchors[device]["evidence"] for device in TRANSIT],
            "explained_symptoms": ["Transit A discarded channel A and transit B independently discarded channel B."],
        })

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=(SEED, *TRANSIT), operations={READ_CLI},
        question="Both service channels from SEED_CLIENT are unreachable.",
        excluded_fault_targets=(SEED,), scoping_limits=ScopingLimits(max_reads=4, max_calls=8, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.EVIDENCE_ACCESS: 30},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == decision
    assert set(answers) == set(TRANSIT)
    assert len(events(result, "verification_report_delivered")) == 2
    assert any(row.get("code") == "DISCOVER_DEVICE_NOT_AUTHORIZED" and row["parent_assignment_ref"]
               for row in events(result, "scoping_tool_result"))
    used = result.termination["verification_budget_used"]
    assert used.get("SCOPE_PIVOT", 0) == 0 and used["NETWORK_READ"] == 3
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        commits = [row for row in journal if row["kind"] == "verification_report"]
        confirmations = [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"]
        assert len(commits) == len(confirmations) == 2
        for event, confirmation in zip(commits, confirmations, strict=True):
            pointer = event["payload"]
            assert "rationale" not in pointer and "basis_refs" not in pointer
            formal = committed_report(tx, result.case_id, pointer)
            assert formal.report_ref in answers.values()
            assert report_delivery_record_matches(formal, confirmation)
            assert event["epistemic_commit"]["communication_sources"]["communications"]
        assert tx.scope(result.case_id).observation_targets == {SEED}
        assert {row.device for row in tx.observations(result.case_id)} == {SEED, *TRANSIT}
        seed = tx.observations(result.case_id)[0]
    reopened = await VerificationCaseApplication(
        environment=env, domain_store=SQLiteDomainStore(store.path, read_only=True),
        allow_model_raw_output=True, capabilities=CapabilityRegistry(()),
    ).recover_diagnosis(result.case_id, current_epochs=ContextEpochs(**{
        key: seed.payload[key] for key in ContextEpochs.model_fields
    }))
    assert reopened["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    reports = reopened["current_epistemic"]["verification_reports"]
    assert len({row["assignment_ref"] for row in reports}) == 2
    assert sum(row["adopted_in_response"] for row in reports) == (2 if decision == "complete" else 1)


@pytest.mark.parametrize("typed_handoff", [False, True])
async def test_latest_successful_q1_exact_replay_refuses_a_shifted_scp_role_cut(
    tmp_path, monkeypatch, request, typed_handoff,
):
    root = Path(__file__).resolve().parents[2]
    configured = os.environ.get("ANTHILL_R1_Q1_ARCHIVE")
    archive = Path(configured) if configured else root / ".anthill/ctbench/20261209-005213-Q1"
    if not configured and not (archive / "state.sqlite3").is_file():
        pytest.skip("Latest successful Q1 archive is required")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    from run_p3_stabilization_replay import replay

    # This adapter is an exact role-sequence replay, not a transcript repair tool.
    # The original HANDOFF leaves Scoping active at the first GDA slot.
    # After a valid HANDOFF, deliberately supply an HVA record at the first GDA slot.
    if typed_handoff:
        request.getfixturevalue("typed_archive_handoff")
    role = "Scoping Agent" if not typed_handoff else "General Diagnosis Agent"
    with pytest.raises(ValueError, match=rf"Request 10: role order changed .*{role}"):
        await replay(Namespace(
            archive=archive, run_dir=tmp_path / "q1", model="deepseek-flash",
            recorded_sequence={10: 24} if typed_handoff else {},
            disable_query_reuse=False, stop_after=None,
        ))
