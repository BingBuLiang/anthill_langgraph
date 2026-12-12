"""S5 execution tests. Mock decisions depend on material carried on the real SDK Wire."""

import json
import os
from pathlib import Path

import httpx
from native_tool_fixture import stored_material
import pytest

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.cognition import stage_cognition
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.cognition import CognitionCommit, Producer, ReviseHypothesis, SubmitClaims
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.capabilities import CapabilityRegistry

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def s5(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import run_p3_s5_verification

    def network_disabled(**kwargs):
        pytest.fail("Offline S5 tried to create a real HTTP transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", network_disabled)
    return run_p3_s5_verification


def claim_rows(payload, *, key="context"):
    return {row["statement"]: row for row in payload[key]["cognition_graph"]["nodes"]
            if row["kind"] == "claim"}


def working_windows(payload, command):
    return [window for window in material_ranges(payload) if window["command"] == command]


def restore(captures):
    return [("look", {"request": {"operation": "restore", "observation_ids": [row["ref"]],
                                   "stream": "stdout"}}) for row in captures]


def events(result, kind):
    return [row["payload"] for row in result.diagnosis_trace if row["kind"] == kind]


def sdk_role(directory, title):
    for path in sorted((directory / "sdk").glob("*-request.json")):
        wire = json.loads(path.read_bytes())["body"]
        if wire["messages"][0]["content"].startswith(title):
            yield wire, json.loads(wire["messages"][-1]["content"])


def claim(statement, *, basis=(), verdict=None, rationale=None):
    return {"statement": statement, "basis_refs": list(basis),
            **({"status": verdict, "rationale": rationale} if verdict else {})}


async def recover(s5, fixture, result, store):
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
    first = observations[0]
    environment = CTBenchEnvironment(s5.StaticReplay(fixture.replies))
    app = VerificationCaseApplication(
        environment=environment, domain_store=store, capabilities=CapabilityRegistry(()),
        allow_model_raw_output=True,
    )
    return await app.recover_diagnosis(
        result.case_id, current_epochs=ContextEpochs(
            config_epoch=first.payload["config_epoch"], state_epoch=first.payload["state_epoch"],
        ),
    )


@pytest.mark.parametrize("scenario", ["support", "refute"])
async def test_s5_t2_claim_update_uses_the_new_observation(s5, tmp_path, scenario):
    fixture = s5.synthetic_fixture(scenario)
    directory = tmp_path / scenario
    initial_basis = None
    new_basis = None
    status = None
    reason = None
    superseded = None
    precise = s5.CONDITION + " The remote peer is 192.0.2.2 on Ethernet1."

    def hva(turn, payload, menu):
        nonlocal initial_basis, new_basis, status, reason, superseded
        assert "revise" not in menu and "hypothesize" not in menu
        if turn == 1:
            [window] = working_windows(payload, s5.INITIAL_COMMAND)
            assert window["text"] == s5.INITIAL
            assert not claim_rows(payload)
            initial_basis = window["evidence_ref"]
            return [("claim", {"claims": [
                claim(s5.OBSERVED, basis=[initial_basis], verdict="SUPPORTED", rationale="The state is Init."),
                claim(s5.CONDITION, basis=[initial_basis], verdict="UNDETERMINED",
                      rationale="Init alone does not establish how received Hellos are handled."),
            ]})]
        claims = claim_rows(payload)
        if turn == 2:
            assert claims[s5.CONDITION]["evaluations"][0]["status"] == "UNDETERMINED"
            return [("observe", {"device": s5.DEVICE, "command": s5.FOLLOWUP_COMMAND,
                                 "purpose": "Check the local receipt, interval comparison and disposition."})]
        if turn == 3:
            [window] = working_windows(payload, s5.FOLLOWUP_COMMAND)
            new_basis = window["evidence_ref"]
            text = window["text"]
            if "discarded the peer hello because the hello intervals differ" in text:
                status, reason = "SUPPORTED", "The receive record shows unequal intervals and a discard."
            else:
                assert "accepted the peer hello" in text and "received hello interval 10 s" in text
                status, reason = "REFUTED", "Intervals match and the handler accepted the Hello."
            return [("claim", {"claims": [{
                "ref": claims[s5.CONDITION]["version_ref"], "basis_refs": [new_basis],
                "status": status, "rationale": reason,
            }]})]
        if turn == 4:
            subject = claims[s5.CONDITION]
            assert subject["version"] == 1
            assert subject["evaluations"][0]["basis"] == [{"ref": new_basis, "version": new_basis}]
            [edge] = [edge for edge in payload["context"]["cognition_graph"]["relations"]
                      if edge["target"]["ref"] == subject["ref"]]
            assert edge["source"]["ref"] == new_basis and edge["relation"] == "GROUNDS"
            assert edge["evaluation_producers"] == [subject["producer"]]
            # A different wording makes the endpoint and proposition version explicit.
            superseded = subject["version_ref"]
            return [("claim", {"claims": [{
                "ref": superseded, **claim(precise, basis=[new_basis], verdict=status, rationale=reason),
            }]})]
        if turn == 5:
            subject = claims[precise]
            assert subject["version"] == 2
            hypothesis = next(row for row in payload["context"]["cognition_graph"]["nodes"]
                              if row["kind"] == "hypothesis")
            return [("relate", {"relations": [{
                "source_ref": new_basis, "target_ref": subject["version_ref"],
                "relation": "SUPPORTS" if status == "SUPPORTED" else "REFUTES", "reason": reason,
            }, {
                "source_ref": claims[s5.OBSERVED]["version_ref"], "target_ref": hypothesis["version_ref"],
                "relation": "GROUNDS", "reason": "Establish the observed adjacency state.",
            }]})]
        if turn == 6:
            return [("report", {"status": status, "basis_refs": [superseded], "rationale": reason})]
        assert turn == 7
        return [("report", {"status": status, "rationale": reason, "basis_refs": [
            claims[s5.OBSERVED]["version_ref"], claims[precise]["version_ref"],
        ], "unresolved": ["The synthetic receive record is local to the stated capture interval."]})]

    def gda(turn, payload, menu):
        assert "claim" not in menu
        subject = claim_rows(payload, key="context_pack")[precise]
        assert subject["version"] == 2
        if turn == 3:
            assert payload["feedback"]["status"] == status
            assert subject["evaluations"][0]["status"] == status
            hypothesis = payload["context_pack"]["epistemic_state"]["hypotheses"][0]["version_ref"]
            return [("revise", {"ref": hypothesis, "status": status, "rationale": reason,
                                "basis_refs": [subject["version_ref"]],
                                "report_refs": [payload["feedback"]["report_ref"]]})]
        return [("respond", {"decision": "abstain", "summary": "The controlled feedback exchange is complete."})]

    result, store = await s5.run(fixture, directory, offline_hva=hva, offline_gda=gda)
    assert result.status == CaseStatus.ABSTAINED
    assert status == ("SUPPORTED" if scenario == "support" else "REFUTED")
    [assignment] = events(result, "verification_assignment")
    identity = assignment["assignment_ref"]
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "COMPLETED" and report["conclusion"] == status
    assert {row["version"] for row in report["claims"]} == {1, 2}
    index = stored_material(store, result.case_id)
    initial_basis, new_basis = index[initial_basis], index[new_basis]
    assert {pin["ref"] for pin in report["material"]} == {initial_basis, new_basis}
    assert all(any(row["actor"] == identity and row.get("evidence_ref") == pin["ref"]
               for row in events(result, "evidence_window_delivered")) for pin in report["material"])
    assert len(events(result, "verification_report_delivered")) == 1
    [rejected] = [row for row in events(result, "verification_action_result")
                  if row["outcome"] == "REJECTED"]
    assert rejected["reason_codes"] == ["CLAIM_STALE"]
    assert not events(result, "diagnosis_turn_rejected")

    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        history = [CognitionCommit.model_validate(row["payload"]) for row in journal
                   if row["kind"] == "cognition_committed"]
        case = tx.get(result.case_id)
        scope = tx.scope(result.case_id)
        observations = tx.observations(result.case_id)
    owns = [commit for commit in history if commit.producer.assignment_ref == identity]
    assert any(new_basis in evaluation.basis_receipts for commit in owns for evaluation in commit.evaluations)
    assert [eval.status for commit in owns for eval in commit.evaluations
            if eval.subject.ref == superseded.partition("@")[0]] == ["UNDETERMINED", status, status]
    assert [row.statement for commit in owns for row in commit.claims
            if row.ref == superseded.partition("@")[0]] == [s5.CONDITION, precise]
    assert len(observations) == 2 and {row.payload["config_epoch"] for row in observations} == {
        observations[0].payload["config_epoch"],
    }
    state = EpistemicState(case_id=result.case_id)
    for commit in history:
        state.record_cognition(commit)
    assert len(state.hypothesis_refs) == 1
    settings = dict(
        revision=0, task=case.task, devices=scope.devices,
        resolve_material=lambda ref, field: ref,
        current_material=lambda ref, field: ref,
        bind_version=lambda ref, field, version, kind: ref.partition("@")[0],
    )
    general = Producer(role="diagnosis.general")
    create = SubmitClaims(claims=({"ref": "local:legacy", "statement": precise,
                                  "status": "UNDETERMINED", "rationale": "Historical evaluation."},))
    old_commit, with_legacy = stage_cognition(
        state, create, producer=general, tool_call=("test", "legacy"), **settings,
    )
    [legacy] = old_commit.claims
    verifier = Producer(role="diagnosis.verifier", assignment_ref=identity)
    edit = SubmitClaims(claims=({"ref": legacy.ref + "@1", "statement": "Rewrite a legacy Claim."},))
    with pytest.raises(ContractViolation, match="CLAIM_STATEMENT_EDIT_FORBIDDEN"):
        stage_cognition(with_legacy, edit, producer=verifier, tool_call=("test", "edit"), **settings)
    assess = SubmitClaims(claims=({"ref": legacy.ref + "@1", "status": status,
                                 "rationale": reason, "basis_refs": [new_basis]},))
    independent, updated = stage_cognition(
        with_legacy, assess, producer=verifier, tool_call=("test", "assess"), **settings,
    )
    assert not independent.claims and updated.claims[legacy.ref] == legacy
    assert {evaluation.producer for evaluation in updated.claim_evaluations.values()
            if evaluation.subject.ref == legacy.ref} == {general, verifier}
    with pytest.raises(ContractViolation, match="HYPOTHESIS_WRITE_FORBIDDEN"):
        stage_cognition(
            state, ReviseHypothesis(ref=state.hypothesis_refs[0], rationale="Forbidden"),
            producer=Producer(role="diagnosis.verifier", assignment_ref=identity), tool_call=("test", "deny"),
            revision=0, task=case.task, devices=scope.devices, resolve_material=None,
            current_material=None, bind_version=None,
        )
    recovered = await recover(s5, fixture, result, store)
    graph = recovered["current_epistemic"]["cognition_graph"]
    assert any(row["relation"] == ("SUPPORTS" if scenario == "support" else "REFUTES")
               and row["source"]["ref"] == new_basis and row["target"]["version"] == 2
               for row in graph["relations"])
    assert any(row["relation"] == "GROUNDS" and row["source"]["ref"] == new_basis
               and row["target"]["ref"] == superseded.partition("@")[0] and row["target"]["version"] == 2
               for row in graph["relations"])
    assert not any(row["target"]["ref"] == superseded.partition("@")[0] and row["target"]["version"] == 1
                   for row in graph["relations"])
    [audited] = recovered["current_epistemic"]["verification_reports"]
    assert audited["delivered"] and audited["applicable"] and audited["status"] == status
    assert len(tuple(sdk_role(directory, "# Hypothesis Verification Agent"))) == 7
    assert not (directory / "paid.jsonl").exists()


async def test_s5_t4_atomic_verification_accepts_direct_evidence(s5, tmp_path):
    def hva(turn, payload, _):
        assert turn == 1
        [window] = working_windows(payload, s5.INITIAL_COMMAND)
        assert "state Init" in window["text"]
        return [("report", {"status": "SUPPORTED", "basis_refs": [window["evidence_ref"]],
                            "rationale": "The named local peer is recorded in Init."})]

    result, store = await s5.run(s5.synthetic_fixture("atomic"), tmp_path / "atomic", offline_hva=hva)
    [report] = events(result, "verification_report")
    assert report["coverage"] == "FULL_MECHANISM" and report["conclusion"] == "SUPPORTED"
    assert report["rounds"] == 1 and not report.get("claims")
    assert not events(result, "verification_read")
    [audit] = result.context_pack.prior_verification_reports
    assert audit["eligible_for_rca"] and audit["delivered"]


async def test_s5_q1_prompt_arms_have_the_same_assignment_and_menu(s5, tmp_path):
    if os.getenv("ANTHILL_STABILIZATION_Q1_REPLAY") != "1":
        archive = s5.Q1
        if not (archive / "state.sqlite3").is_file():
            pytest.skip("Local manual Q1 archive required")
    fixture = s5.q1_fixture()
    arms = []
    for arm in ("baseline", "proposition"):
        directory = tmp_path / arm
        result, _ = await s5.run(fixture, directory, arm=arm)
        [(wire, user)] = list(sdk_role(directory, "# Hypothesis Verification Agent"))
        system = wire["messages"][0]["content"]
        instructions = s5.prompt(arm).rstrip()
        assert system.startswith(instructions)
        assert wire["model"] == s5.MODEL and wire["temperature"] == 0
        assert wire["thinking"] == {"type": "disabled"}
        actual_goal = user["goal"]
        assert actual_goal["question"] == fixture.goal["question"]
        assert actual_goal["verification_scope"] == "FULL_MECHANISM"
        assert actual_goal["reference_cues"] == [] and not claim_rows(user)
        menu = {row["function"]["name"]: row["function"]["parameters"] for row in wire["tools"]}
        assert {"claim", "relate", "look", "observe", "report"} <= menu.keys()
        assert not {"revise", "hypothesize"} & menu.keys()
        assert menu["claim"]["properties"]["claims"]["maxItems"] == 8
        assert menu["relate"]["properties"]["relations"]["maxItems"] == 16
        assert result.status == CaseStatus.ABSTAINED
        request_options = {key: value for key, value in wire.items() if key != "messages"}
        comparable_goal = {key: actual_goal[key] for key in
                           ("question", "verification_scope", "reference_cues")}
        arms.append((request_options, comparable_goal, system[len(instructions):]))
    assert arms[0] == arms[1]
    assert s5.prompt("baseline") != s5.prompt("proposition")


async def test_s5_gda_window_requires_independent_hva_delivery(s5, tmp_path):
    if not (s5.Q1 / "state.sqlite3").is_file() and os.getenv("ANTHILL_STABILIZATION_Q1_REPLAY") != "1":
        pytest.skip("Local manual Q1 archive required")
    directory = tmp_path / "hva-delivery"
    command = s5.SCOPED_CONFIG
    statement = "The interface block contains its configured address."
    gda_window = None

    def hva(turn, payload, _):
        nonlocal gda_window
        if turn == 1:
            gda_request = list(sdk_role(directory, "# General Diagnosis Agent"))[-1][1]
            gda_window = working_windows(gda_request, command)[0]
            assert all(row["evidence_ref"] != gda_window["evidence_ref"]
                       for row in working_windows(payload, command))
            return [("claim", {"claims": [
                claim(statement, basis=[gda_window["evidence_ref"]],
                      verdict="SUPPORTED", rationale="The line shows the address."),
            ]})]
        if turn == 2:
            assert statement not in claim_rows(payload)
            [capture] = [row for row in payload["context"]["materials"]
                         if row["command"] == command and row["device"] == gda_window["device"]]
            return restore([capture])
        [window] = working_windows(payload, command)
        assert window["evidence_ref"] == gda_window["evidence_ref"]
        assert window["source_ref"].removeprefix("receipt:") != gda_window["source_ref"].removeprefix("receipt:")
        return [("report", {"status": "PROVISIONAL", "basis_refs": [window["evidence_ref"]],
                            "rationale": "The interface block confirms only a local fact."})]

    result, store = await s5.run(s5.q1_fixture(), directory, offline_hva=hva)
    [rejected] = [row for row in events(result, "verification_action_result")
                  if row["outcome"] == "REJECTED"]
    assert any("NOT_DELIVERED" in code for code in rejected["reason_codes"])
    [report] = events(result, "verification_report")
    assert report["material"][0]["ref"] == stored_material(store, result.case_id)[gda_window["evidence_ref"]]


async def test_s5_t1_t3_q1_investigation_and_missing_causal_link(s5, tmp_path):
    if not (s5.Q1 / "state.sqlite3").is_file() and os.getenv("ANTHILL_STABILIZATION_Q1_REPLAY") != "1":
        pytest.skip("Local manual Q1 archive required")
    fixture = s5.q1_fixture()
    premises = {
        "state": "Both observed peers report Master for the relevant group.",
        "configuration": "Both relevant interfaces configure the same real address.",
        "causal": "The configured duplicate address prevented reception or processing of peer advertisements.",
    }

    def select(payload, command):
        rows = [row for row in payload["context"]["materials"] if row["command"] == command]
        assert len(rows) == 2
        return rows

    def hva(turn, payload, _):
        if turn == 1:
            assert payload["goal"]["verification_scope"] == "FULL_MECHANISM"
            return restore(select(payload, "display vrrp verbose"))
        if turn == 2:
            status = working_windows(payload, "display vrrp verbose")
            assert len(status) == 2 and all("Vlanif120" in row["text"] and "Master" in row["text"] for row in status)
            return [
                ("claim", {"claims": [
                    claim(premises["state"], basis=[row["evidence_ref"] for row in status],
                          verdict="SUPPORTED", rationale="Both relevant groups are in Master state."),
                    claim(premises["causal"]),
                ]}),
                *restore(select(payload, s5.SCOPED_CONFIG)),
            ]
        claims = claim_rows(payload)
        assert claims[premises["causal"]]["status"] == "UNASSESSED"
        assert not any(row["target"]["ref"] == claims[premises["causal"]]["ref"]
                       for row in payload["context"]["cognition_graph"]["relations"])
        if turn == 3:
            config = working_windows(payload, s5.SCOPED_CONFIG)
            assert len(config) == 2 and all("ip address 10.1.120.253 " in row["text"] for row in config)
            return [("claim", {"claims": [
                claim(premises["configuration"], basis=[row["evidence_ref"] for row in config],
                      verdict="SUPPORTED", rationale="Both interface blocks contain the same real IP."),
            ]})]
        if turn == 4:
            hypothesis = next(row for row in payload["context"]["cognition_graph"]["nodes"]
                              if row["kind"] == "hypothesis")
            return [
                ("relate", {"relations": [{
                    "source_ref": claims[premises[key]]["version_ref"], "target_ref": hypothesis["version_ref"],
                    "relation": "GROUNDS", "reason": "This premise has direct support in the restored capture.",
                } for key in ("state", "configuration")]}),
                *restore(select(payload, "display ip interface brief")),
            ]
        assert turn == 5
        brief = working_windows(payload, "display ip interface brief")
        assert len(brief) == 2 and all("Vlanif120" in row["text"] for row in brief)
        return [("report", {
            "status": "PROVISIONAL",
            "rationale": "The matching configured address and dual-Master state are supported by separate captures. "
                         "The interface summaries provide local state but cannot discriminate between a delivery "
                         "problem and a rejected advertisement.",
            "basis_refs": [claims[premises[key]]["version_ref"] for key in ("state", "configuration")]
                          + [row["evidence_ref"] for row in brief],
            "unresolved": ["Actual arrival and processing of peer advertisements remain undetermined."],
        })]

    directory = tmp_path / "q1-compound"
    result, store = await s5.run(fixture, directory, calls=6, offline_hva=hva)
    assert result.status == CaseStatus.ABSTAINED
    [assignment] = events(result, "verification_assignment")
    [report] = events(result, "verification_report")
    assert report["conclusion"] == "PROVISIONAL" and report["execution_outcome"] == "COMPLETED"
    assert report["rounds"] == 5 and len(report["claims"]) == 2
    assert len(report["material"]) == 6
    assert not events(result, "verification_read")
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        assert len(tx.observations(result.case_id)) == 8
    cognition = [row["payload"] for row in journal if row["kind"] == "cognition_committed"
                 and row["payload"]["producer"]["assignment_ref"] == assignment["assignment_ref"]]
    assert len(cognition) == 3 and len(cognition[-1]["relations"]) == 2
    first_claim, _ = cognition[0]["claims"]
    assert first_claim["statement"] == premises["state"]
    actual = list(sdk_role(directory, "# General Diagnosis Agent"))
    received = actual[-1][1]
    assert set(claim_rows(received, key="context_pack")) == set(premises.values())
    assert received["feedback"]["report_ref"] == report["report_ref"]
    assert received["feedback"]["status"] == "PROVISIONAL"
    [audited] = (await recover(s5, fixture, result, store))["current_epistemic"]["verification_reports"]
    assert audited["applicable"] and audited["delivered"] and not audited["eligible_for_rca"]


async def test_s5_report_closure_uses_latest_evaluation_for_same_statement(s5, tmp_path):
    fixture = s5.synthetic_fixture("support")
    initial, latest = None, None

    def hva(turn, payload, _):
        nonlocal initial, latest
        if turn == 1:
            [window] = working_windows(payload, s5.INITIAL_COMMAND)
            initial = window["evidence_ref"]
            return [("claim", {"claims": [
                claim(s5.CONDITION, basis=[initial], verdict="UNDETERMINED", rationale="Only Init is known."),
            ]})]
        if turn == 2:
            return [("observe", {"device": s5.DEVICE, "command": s5.FOLLOWUP_COMMAND,
                                 "purpose": "Check what happened to the received Hello."})]
        current = claim_rows(payload)[s5.CONDITION]
        if turn == 3:
            [window] = working_windows(payload, s5.FOLLOWUP_COMMAND)
            assert "discarded the peer hello" in window["text"]
            latest = window["evidence_ref"]
            return [("claim", {"claims": [{
                "ref": current["version_ref"], "status": "SUPPORTED",
                "rationale": "The record gives the interval mismatch and discard.", "basis_refs": [latest],
            }]})]
        assert turn == 4
        return [("report", {"status": "SUPPORTED", "basis_refs": [current["version_ref"]],
                            "rationale": "The current Claim cites the receive-handler decision."})]

    result, store = await s5.run(fixture, tmp_path / "current-basis", offline_hva=hva)
    [report] = events(result, "verification_report")
    latest_ref = stored_material(store, result.case_id)[latest]
    assert report["material"] == [{"ref": latest_ref, "version": latest_ref}]
    assert report["claims"][0]["version"] == 1
    assert initial is not None and initial != latest
