"""Material and independent REPORT contracts at the final SDK and SQLite boundaries."""

import json
from hashlib import sha256

import pytest
from httpx import Response
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import sdk_feedback

from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.case.orchestration.report_admission import project_report_audit_events
from anthill.contracts.goals import VerificationReport
from anthill.contracts.network import READ_CLI
from anthill.network.containerlab import Capture, DockerExecTransport

OSPF = "show ip ospf neighbor json"
INTERFACES = "show interface brief"
GDA_HYPOTHESES = {
    "hypotheses": [
        {"mechanism": "An adjacency transition interrupts route exchange.",
         "rationale": "A transient neighbor state would affect the route.", "fault_targets": ["CE"]},
        {"mechanism": "An import policy rejects the route despite the adjacency.",
         "rationale": "The neighbor state alone does not establish import policy.", "fault_targets": ["CE"]},
    ],
}


def cli(command):
    return {"device": "CE", "command": command, "purpose": "Inspect the local network state."}


def install_captures(monkeypatch, samples):
    async def execute(_self, _container_id, argv, **_kwargs):
        return Capture(samples[argv[-1]], b"", 0, "SUCCESS")

    monkeypatch.setattr(DockerExecTransport, "exec_read_only", execute)


def wire_input(request):
    wire = json.loads(request.content)
    messages = wire["messages"]
    return wire, json.loads(messages[-1]["content"])


def restore(ref, **selectors):
    return {"request": {"operation": "restore", "observation_ids": [ref],
                        "stream": "stdout", **selectors}}


def assert_confirmed_wire(result, store, wire_windows, actor):
    assert wire_windows
    by_id = {window["receipt_id"]: window for window in wire_windows}
    with store.transaction(write=False) as tx:
        rows = tx.diagnosis_events(result.case_id)
    dispatches = {row["payload"]["invocation"]: row["payload"] for row in rows
                  if row["kind"] == "evidence_working_set_dispatched"
                  and row["payload"]["actor"].startswith(actor)}
    confirmed = next(
        row["payload"] for row in rows
        if row["kind"] == "evidence_working_set_confirmed"
        and row["payload"]["actor"].startswith(actor)
        and set(row["payload"]["receipt_ids"]) == by_id.keys()
    )
    dispatch = dispatches[confirmed["invocation"]]
    assert dispatch["raw_bytes"] == sum(len(window["text"].encode()) for window in wire_windows)
    for sent in dispatch["windows"]:
        wire = by_id[sent["receipt_id"]]
        assert sent["slice_digest"] == sha256(wire["text"].encode()).hexdigest()
        assert all(wire[key] == sent[key] for key in (
            "observation_id", "stream", "start_byte", "end_byte", "blob_digest",
        ))


async def test_scoping_pins_all_eight_captures_on_real_sdk_wire(tmp_path, monkeypatch):
    commands = (
        OSPF, "show ip ospf interface json", "show route-map", "show ip prefix-list",
        "show ip route json", "show ip ospf database", INTERFACES, "show interface eth0",
    )
    sizes = (2832, 2830, 217, 181, 3668, 3668, 4785, 4785)
    samples = {command: (command + "\n").encode().ljust(size, b"x")
               for command, size in zip(commands, sizes, strict=True)}
    install_captures(monkeypatch, samples)
    inputs = []

    def provider(request):
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not wire["messages"][0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "Scoping captured the state."})
        inputs.append(payload)
        if len(inputs) <= 2:
            batch = commands[(len(inputs) - 1) * 4: len(inputs) * 4]
            return tools_reply("observe", cli(batch[0]), *(("observe", cli(cmd)) for cmd in batch[1:]))
        return tools_reply("handoff", {"summary": "Observed eight local captures.",
                                        "unresolved": ["The upstream state is still unknown."]})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        quotas={BudgetResource.NETWORK_READ: 8, BudgetResource.EVIDENCE_ACCESS: 32,
                BudgetResource.ARCHIVE_SCAN_BYTES: 2 << 20},
        scoping_limits=ScopingLimits(max_calls=4, max_reads=8, case_reserve=()),
    )
    windows = inputs[-1]["evidence_working_set"]
    actual = {}
    for window in windows:
        actual.setdefault(window["command"], bytearray()).extend(window["text"].encode())
    assert actual == samples
    assert len(windows) == 10 and sum(len(row["text"].encode()) for row in windows) == 22966
    assert_confirmed_wire(result, store, windows, "diagnosis.scoping:")
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        assert len(observations) == 8
        assert all(row.initiator == "diagnosis.scoping" for row in observations)


async def test_full_restore_distinguishes_folded_and_visible_on_wire(tmp_path, monkeypatch):
    monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "general", 5000)
    # The two-byte character crosses the internal 4096-byte split point.
    ospf = b"A" * 4095 + "é".encode() + b"B" * 688
    install_captures(monkeypatch, {OSPF: ospf, INTERFACES: b"Interfaces".ljust(4785, b"I")})
    gda = []
    first_id = None

    def provider(request):
        nonlocal first_id
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        gda.append(payload)
        turn = len(gda)
        if turn == 1:
            return tools_reply("observe", cli(OSPF))
        windows = payload.get("evidence_working_set", [])
        if turn == 2:
            first_id = windows[0]["observation_id"]
            assert b"".join(row["text"].encode() for row in windows) == ospf
            return tools_reply("observe", cli(INTERFACES))
        if turn == 3:
            assert {row["command"] for row in windows} == {INTERFACES}
            row = next(row for row in payload["context_pack"]["observation_summary"]
                       if row["observation_id"] == first_id)
            stdout = next(raw for raw in row["raw_output_refs"] if raw["stream"] == "stdout")
            assert stdout["seen"] == "FULL" and stdout["visibility"] == "FOLDED"
            assert stdout["confirmed_ranges"] == [[0, 4785]] and stdout["present_ranges"] == []
            return tools_reply("look", restore(first_id))
        feedback = payload["context_pack"]["evidence_access_feedback"]
        assert {row["command"] for row in windows} == {OSPF}
        assert b"".join(row["text"].encode() for row in windows) == ospf
        expected_range = [[0, 4785]] if turn == 4 else [[4097, 4300]]
        assert feedback["ranges_in_this_request"] == expected_range
        if turn == 4:
            assert feedback["status"] == "OK"
            assert not feedback.get("undelivered_ranges")
            return tools_reply("look", restore(first_id, byte_range=[4097, 4300]))
        assert feedback["status"] == "ALREADY_IN_CONTEXT"
        assert feedback["new_knowledge"] is False
        assert "Use the displayed text and its evidence_ref." in feedback["meaning"]
        assert feedback["projected_receipt_refs"] == [
            "receipt:" + windows[1]["receipt_id"],
        ]
        assert [row["receipt_id"] for row in windows] == [
            row["receipt_id"] for row in gda[1]["evidence_working_set"]
        ]
        return tools_reply("respond", {"decision": "abstain", "summary": "No causal comparison."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
        quotas={BudgetResource.ARCHIVE_SCAN_BYTES: 2 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert_confirmed_wire(result, store, gda[3]["evidence_working_set"], "diagnosis.general:")
    restores = [row for row in events(result, "evidence_access") if row["operation"] == "restore"]
    assert [row["status"] for row in restores] == ["OK", "ALREADY_IN_CONTEXT"]
    assert len([row for row in events(result, "evidence_window_delivered")
                if row["observation_id"] == first_id]) == 2
    dispatches = events(result, "evidence_working_set_dispatched")
    assert [row["charged_bytes"] for row in dispatches if row["raw_bytes"]] == [4785, 4785, 0, 0]
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2


async def test_hva_discovers_and_restores_a_capture_outside_the_goal_cues(tmp_path, monkeypatch):
    install_captures(monkeypatch, {OSPF: b"Neighbor state Init\n", INTERFACES: b"eth0 is up\n"})
    gda_windows = {}
    verifier = []
    errors = []

    def handle(request):
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier.append(payload)
            context = payload["context"]
            locator = gda_windows[INTERFACES]["capture_ref"]
            [row] = [row for row in context["observation_summary"] if row["capture_ref"] == locator]
            [stream] = [raw for raw in row["raw_output_refs"] if raw["stream"] == "stdout"]
            assert stream["seen"] == "UNSEEN" and stream["confirmed_ranges"] == []
            assert row["command"] == INTERFACES
            if len(verifier) == 1:
                assert stream["visibility"] == "FOLDED" and stream["present_ranges"] == []
                assert locator not in payload["goal"]["reference_cues"]
                return tools_reply("look", restore(locator))
            assert stream["visibility"] == "PRESENT" and stream["present_ranges"] == [[0, 11]]
            window = next(item for item in payload["evidence_working_set"] if item["capture_ref"] == locator)
            assert window["receipt_id"] != gda_windows[INTERFACES]["receipt_id"]
            return tools_reply("report", {
                "status": "UNDETERMINED", "basis_refs": [window["evidence_ref"]],
                "rationale": "The local port is up, but the capture does not explain the adjacency state.",
            })
        context = payload["context_pack"]
        if not payload.get("evidence_working_set") and not gda_windows:
            return tools_reply("observe", cli(OSPF), ("observe", cli(INTERFACES)))
        if not gda_windows:
            gda_windows.update({row["command"]: row for row in payload["evidence_working_set"]})
            return tools_reply("hypothesize", GDA_HYPOTHESES)
        if not verifier:
            node = context["epistemic_state"]["hypotheses"][0]
            return tools_reply("verify", {
                "question": "Does the port state explain the adjacency?",
                "rationale": "Compare already collected interface and adjacency captures.",
                "coverage": "full_mechanism", "target_hypotheses": [node["version_ref"]],
                "reference_cues": [gda_windows[OSPF]["capture_ref"]],
            })
        return tools_reply("respond", {"decision": "abstain", "summary": "The incident is unresolved."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
        quotas={BudgetResource.NETWORK_READ: 2},
    )
    if errors:
        raise errors[0]
    assert len(verifier) == 2 and events(result, "verification_report_delivered")
    window = next(row for row in verifier[-1]["evidence_working_set"] if row["command"] == INTERFACES)
    assert_confirmed_wire(result, store, verifier[-1]["evidence_working_set"], "assignment:")
    assert any(row["receipt_id"] == window["receipt_id"] and row["actor"].startswith("assignment:")
               for row in events(result, "evidence_window_delivered"))


@pytest.mark.parametrize("judgment", [None, "PROVISIONAL", "UNDETERMINED", "PROVIDER_FAILURE"])
async def test_gda_optionally_delegates_and_hva_returns_bounded_report(tmp_path, monkeypatch, judgment):
    install_captures(monkeypatch, {OSPF: b'{"neighbor": "Init"}\n',
                                   "show ip ospf neighbor detail": b"Neighbor state Init\n"})
    general, verifier = [], []
    general_receipt = None

    def provider(request):
        nonlocal general_receipt
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        tools = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier.append(payload)
            assert "report" in tools
            if len(verifier) == 1:
                assert "observe" in tools
                [window] = payload["evidence_working_set"]
                assert window["receipt_id"] != general_receipt
                assert window["command"] == OSPF
                assert payload["cli_read_examples"]
                if judgment == "PROVIDER_FAILURE":
                    return Response(400, json={"error": {"message": "fixture provider rejected request"}})
                return tools_reply("observe", cli("show ip ospf neighbor detail"))
            assert "observe" not in tools
            window = next(row for row in payload["evidence_working_set"]
                          if row["command"] == "show ip ospf neighbor detail")
            return tools_reply("report", {
                "status": judgment, "basis_refs": [window["evidence_ref"]],
                "rationale": "The local neighbor was in Init. The remote state and symptom timing remain unknown.",
                "unresolved": ["The cause and duration of the adjacency state are unknown."],
            })
        general.append(payload)
        if len(general) == 1:
            assert "verify" not in tools and "observe" in tools
            return tools_reply("observe", cli(OSPF))
        if len(general) == 2:
            [window] = payload["evidence_working_set"]
            general_receipt = window["receipt_id"]
            return tools_reply("hypothesize", GDA_HYPOTHESES)
        pack = payload["context_pack"]
        assert "verify" in tools
        hypotheses = pack["epistemic_state"]["hypotheses"]
        assert len(hypotheses) == 2
        if len(general) == 3:
            assert "version_ref" in tools["verify"]["parameters"]["properties"]["target_hypotheses"]["description"]
            assert pack["action_availability"]["verify"]["potential_observation_operations"] == [READ_CLI]
            assert all(pack["conclusion_readiness"][item["ref"]]["independent_full_mechanism"]
                       == "NO_APPLICABLE_REPORT_DELIVERED" for item in hypotheses)
            if judgment is not None:
                return tools_reply("verify", {
                    "target_hypotheses": [hypotheses[0]["version_ref"]], "coverage": "full_mechanism",
                    "question": "Did a neighbor transition interrupt route exchange?",
                    "rationale": "Separate transient adjacency changes from policy filtering.",
                    "reference_cues": [payload["evidence_working_set"][0]["capture_ref"]],
                })
        return tools_reply("respond", {"decision": "abstain", "summary": "The mechanism remains open."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
        quotas={BudgetResource.NETWORK_READ: 2},
    )
    assert result.status is CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        persisted = project_report_audit_events(tx, result.case_id, journal)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert not budget.reservations and all(budget.used.get(resource, 0) <= limit
                                           for resource, limit in budget.limits.items())
    reports = [row["payload"] for row in persisted if row["kind"] == "verification_report"
               and row["payload"].get("report_ref")]
    if judgment is None:
        assert not reports and not verifier and not events(result, "verification_assignment")
        return
    if judgment == "PROVIDER_FAILURE":
        [status] = events(result, "verification_report")
        assert status["execution_outcome"] == "FAILED" and not status["agent_reported"]
        assert general[-1]["feedback"]["execution_outcome"] == "FAILED"
        assert not reports and not events(result, "verification_report_delivered")
        return
    [assignment] = events(result, "verification_assignment")
    [report] = reports
    [delivered] = events(result, "verification_report_delivered")
    assert report["assignment_ref"] == assignment["assignment_ref"]
    assert report["execution_outcome"] == "COMPLETED" and report["conclusion"] == judgment
    assert report["unresolved_conditions"] == ["The cause and duration of the adjacency state are unknown."]
    assert general[-1]["feedback"]["report_ref"] == delivered["report_ref"] == report["report_ref"]
    assert_confirmed_wire(result, store, verifier[0]["evidence_working_set"], "assignment:")


async def test_confirmed_search_coverage_resets_stall_only_once(tmp_path, monkeypatch):
    monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "general", 128)
    install_captures(monkeypatch, {OSPF: b"present " * 16 + b"\nUnseen line\n"})
    calls = []
    capture = None

    def provider(request):
        nonlocal capture
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls.append(payload)
        turn = len(calls)
        if turn == 1:
            return tools_reply("observe", cli(OSPF))
        if turn == 2:
            [window] = payload["evidence_working_set"]
            capture = window["observation_id"]
        visible_slice = restore(capture, byte_range=[0, 8])
        if turn in {2, 3}:
            return tools_reply("look", visible_slice)
        if turn == 4:
            return tools_reply("look", {"request": {"operation": "search", "query": "Unseen",
                                                    "observation_ids": [capture]}})
        if payload["final_turn"]:
            assert payload["required_stop"] == "NO_PROGRESS"
            return tools_reply("respond", {"decision": "abstain", "summary": "No new evidence."})
        return tools_reply("look", visible_slice)

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
    )
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnostic_decision == "abstain"
    assert not events(result, "diagnosis_correction")
    [stop] = events(result, "diagnosis_stopped")
    assert stop["trigger"] == "NO_PROGRESS"
    assert stop["stop_code"] == "ABSTAIN"
    [fresh] = [row for row in events(result, "diagnosis_progress")
               if row["new_confirmed_coverage_bytes"]]
    assert fresh["invocation"] == "diagnosis:3"
    assert fresh["changes"] == ["NEW_EVIDENCE_ACCESS"]
    assert fresh["new_confirmed_coverage_bytes"] == len(b"Unseen line\n")
    assert sum(row["new_coverage_bytes"] for row in events(result, "evidence_window_delivered")) == 140
    assert len(events(result, "diagnosis_read")) == 1



@pytest.mark.parametrize(("closing_reason", "incomplete", "rationale_case", "length", "judgment"), [
    ("INVESTIGATION_NO_PROGRESS", False, "valid", 1200, "UNDETERMINED"),
    ("BUDGET_EXCEEDED", False, "valid", 1205, "UNDETERMINED"),
    ("BUDGET_EXCEEDED", False, "valid", 1226, "PROVISIONAL"),
    ("BUDGET_EXCEEDED", False, "valid", 1393, "PROVISIONAL"),
    ("BUDGET_EXCEEDED", False, "valid", 4096, "UNDETERMINED"),
    ("BUDGET_EXCEEDED", True, "valid", 1200, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "corrected", 1393, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "still-invalid", 4097, "UNDETERMINED"),
    ("BUDGET_EXCEEDED", False, "exhausted", 4097, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "raw-locator", 1734, "UNDETERMINED"),
    ("BUDGET_EXCEEDED", False, "raw-locator-exhausted", 1734, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "reviewed-report", 1734, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "target-argument", 1734, "UNDETERMINED"),
    ("INVESTIGATION_NO_PROGRESS", False, "undelivered-version", 1734, "UNDETERMINED"),
])
async def test_hva_closing_delivers_formal_report(
    tmp_path, monkeypatch, closing_reason, incomplete, rationale_case, length, judgment,
):
    install_captures(monkeypatch, {OSPF: b'{"neighbor": "Init"}\n'})
    stalled = closing_reason == "INVESTIGATION_NO_PROGRESS"
    version_case = rationale_case == "undelivered-version"
    first_closing_turn = 5 if version_case else (3 if stalled else 2)
    admission_cases = {"raw-locator", "reviewed-report", "undelivered-version"}
    corrects = rationale_case in admission_cases | {"corrected", "target-argument"}
    expected_turns = first_closing_turn + int(corrects or rationale_case == "still-invalid")
    should_deliver = rationale_case == "valid" or corrects
    expected_outcome = "PARTIAL" if incomplete else "COMPLETED"
    gda_turns = 0
    hva_turns = 0
    received = None
    basis = None
    capture = None
    used_claim = None
    unresolved = "The capture does not show the remote state."
    sentence = "本地邻居处于 Init，单次观测缺少对端状态和持续时间。"
    rationale = (sentence * ((length + len(sentence) - 1) // len(sentence)))[:length]

    def handle_report_case(request):
        nonlocal gda_turns, hva_turns, received, basis, capture, used_claim
        nonlocal first_closing_turn, expected_turns
        wire, payload = wire_input(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva_turns += 1
            if hva_turns == 1:
                [window] = payload["evidence_working_set"]
                basis = window["evidence_ref"]
                capture = window["capture_ref"]
                if version_case:
                    return tools_reply("submit_claims", {"claims": [{
                        "ref": "local:peer", "statement": "The local peer is shown in Init.",
                        "rationale": "The local capture records that state.", "basis_refs": [basis],
                    }]})
            if version_case and payload["execution_phase"] == "INVESTIGATION":
                # Continue with an actually exposed tool under SCP. Repeated
                # recovery of now-visible material was the old route to Closing.
                if "look" in payload["available_tools"]:
                    return tools_reply("look", restore(capture, byte_range=[0, 3]),
                                       ("look", restore(capture, byte_range=[3, 6])))
                assert "learn" in payload["available_tools"]
                return tools_reply("learn", {"skill_id": "diagnostic.routing", "purpose": "Check routing prerequisites."})
            if version_case:
                if used_claim is None:
                    first_closing_turn = hva_turns
                    expected_turns = hva_turns + 1
            elif hva_turns < first_closing_turn:
                return tools_reply("look", restore(capture, byte_range=[0, 3]),
                                   ("look", restore(capture, byte_range=[3, 6])))
            assert hva_turns <= expected_turns
            assert payload["execution_phase"] == "CLOSING"
            assert payload["closing_reason"] == closing_reason
            [function] = [tool["function"] for tool in wire["tools"]]
            assert function["name"] == "report"
            properties = function["parameters"]["properties"]
            assert properties["rationale"]["maxLength"] == 4096
            assert properties["unresolved"]["items"]["maxLength"] == 1200
            assert "4096" in properties["rationale"]["description"]
            assert "4096" in payload["action_contract"]
            access = payload["context"]["evidence_access_options"]
            [window_ref] = [window for window in access["delivered_windows"]
                            if window["evidence_ref"] == basis]
            [locator] = [row["evidence_id"] for row in payload["context"]["evidence_catalog"]
                         if row["content_kind"] == "RAW_CAPTURE"]
            assert locator not in access["delivered_evidence_refs"]
            assert window_ref["evidence_ref"] == basis
            assert window_ref["device"] == "CE" and window_ref["command"] == OSPF
            assert (window_ref["start_byte"], window_ref["end_byte"]) == (0, 21)
            assert window_ref["receipt_ref"] == f"receipt:{window_ref['receipt_id']}"
            [retained] = payload["evidence_working_set"]
            assert retained["evidence_ref"] == basis
            assert retained["receipt_id"] == window_ref["receipt_id"]
            assert window_ref["in_context"] is True
            budget = payload["progress"]["remaining_budget"]["LLM_CALL"]
            if hva_turns > first_closing_turn:
                [(call_id, rejection)] = sdk_feedback(wire["messages"]).items()
                assert call_id == "call-0" and rejection["tool"] == "report"
                assert rejection["status"] == "REJECTED"
                [issue] = rejection["detail"]
                if rationale_case == "raw-locator":
                    assert issue["field_path"] == "basis_refs[0]"
                    assert issue["error_type"] == "EVIDENCE_QUOTE_REQUIRED"
                    assert issue["invalid_refs"] == [locator]
                    assert issue["usable_receipts"][0]["ref"] == window_ref["receipt_ref"]
                    assert budget == 2
                elif rationale_case == "reviewed-report":
                    assert issue["field_path"] == "reviewed_report_refs[0]"
                    assert issue["error_type"] == "REPORT_NOT_DELIVERED"
                elif rationale_case == "target-argument":
                    assert issue["error_type"] == "extra_forbidden"
                elif version_case:
                    assert issue["field_path"] == "basis_refs[0]"
                    assert issue["error_type"] == "CLAIM_NOT_DELIVERED"
                else:
                    assert issue["field_path"] == "rationale"
                    assert issue["error_type"] == "string_too_long"
                    assert "4096" in issue["message"]
                assert "Resubmit report once" in payload["schema_feedback"]
                if rationale_case == "corrected":
                    assert budget == 1
            elif stalled:
                feedback = sdk_feedback(wire["messages"])
                if not version_case:
                    assert feedback["call-0"]["status"] == "REUSED"
                    assert feedback["call-1"] == {
                        "status": "SKIPPED", "executed": False, "code": closing_reason,
                    }
                if rationale_case == "corrected":
                    assert budget == 2
                if rationale_case == "raw-locator":
                    assert budget == 3
            else:
                assert budget == 1
            submitted_rationale = rationale
            if rationale_case == "corrected" and hva_turns == first_closing_turn:
                submitted_rationale = "x" * 4097
            report = {
                "status": judgment, "basis_refs": [basis],
                "rationale": submitted_rationale,
                "unresolved": [unresolved],
                **({"incomplete": True} if incomplete else {}),
            }
            if version_case:
                [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                           if row["kind"] == "claim"]
                used_claim = claim["version_ref"]
                report["basis_refs"] = [used_claim]
            if hva_turns == first_closing_turn:
                if rationale_case.startswith("raw-locator"):
                    report["basis_refs"] = [locator]
                elif rationale_case == "reviewed-report":
                    report["reviewed_report_refs"] = ["REPORT:not-delivered"]
                elif rationale_case == "target-argument":
                    report["target_ref"] = "hyp:other"
                elif version_case:
                    report["basis_refs"] = [f"{claim['ref']}@{claim['version'] + 1}"]
            return tools_reply("report", report)

        gda_turns += 1
        if gda_turns == 1:
            return tools_reply("observe", cli(OSPF))
        if gda_turns == 2:
            return tools_reply("hypothesize", GDA_HYPOTHESES)
        if gda_turns == 3:
            hypothesis = payload["context_pack"]["epistemic_state"]["hypotheses"][0]
            return tools_reply("verify", {
                "target_hypotheses": [hypothesis["version_ref"]], "coverage": "premise",
                "question": "Did the peer reach an established adjacency?",
                "rationale": "Check whether local and remote adjacency states agree.",
                "reference_cues": [payload["evidence_working_set"][0]["capture_ref"]],
            })
        received = payload["feedback"]
        return tools_reply("respond", {"decision": "abstain", "summary": "The premise remains open."})

    quotas = {BudgetResource.NETWORK_READ: 1}
    if not stalled:
        quotas[BudgetResource.LLM_CALL] = 8
    elif rationale_case == "corrected":
        quotas[BudgetResource.LLM_CALL] = 11
    elif rationale_case == "raw-locator":
        quotas[BudgetResource.LLM_CALL] = 12
    provider_errors = []

    def provider(request):
        try:
            return handle_report_case(request)
        except Exception as error:
            provider_errors.append(error)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, quotas=quotas,
        verification_research=False,
    )
    if provider_errors:
        raise provider_errors[0]
    assert result.status is CaseStatus.ABSTAINED
    assert hva_turns == expected_turns
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        persisted = project_report_audit_events(tx, result.case_id, journal)
        assert len(tx.observations(result.case_id)) == 1
    assert sum(row["kind"] == "verification_assignment" for row in persisted) == 1
    [report] = [row["payload"] for row in persisted if row["kind"] == "verification_report"]
    deliveries = [row["payload"] for row in persisted if row["kind"] == "verification_report_delivered"]
    failures = events(result, "verification_model_failure")
    if rationale_case.endswith("exhausted"):
        [failure] = failures
        assert failure["decision"] == "NO_REMAINING_CALLS"
    elif rationale_case != "valid":
        decision = "CORRECT_ADMISSION" if rationale_case in admission_cases else "CORRECT_SCHEMA"
        assert failures[0]["decision"] == decision
        assert failures[0]["remaining_assignment_resources"]["LLM_CALL"] >= 1
        if rationale_case == "still-invalid":
            assert len(failures) == 2 and failures[1]["decision"] == "REPEATED_SCHEMA_ERROR"
            assert failures[1]["remaining_assignment_resources"]["LLM_CALL"] >= 1
        else:
            assert len(failures) == 1
    if not should_deliver:
        assert not deliveries and report.get("report_ref") is None
        assert received.get("report_ref") is None and received.get("status") is None
        return
    [delivered] = deliveries
    assert report["report_ref"] == received["report_ref"] == delivered["report_ref"]
    assert report["closing_reason"] == closing_reason
    assert report["execution_outcome"] == received["execution_outcome"] == expected_outcome
    assert report["conclusion"] == received["status"] == judgment
    assert VerificationReport.model_validate(report).rationale == rationale
    assert report["rationale"] == report["answer"] == received["rationale"] == delivered["rationale"] == rationale
    assert report["basis_refs"] == received["basis_refs"] == [used_claim if version_case else basis]
    assert report["unresolved_conditions"] == received["unresolved"] == [unresolved]
    if stalled and not version_case:
        accesses = [row for row in events(result, "verification_action_result")
                    if row["action_kind"] == "INSPECT_EVIDENCE"]
        assert [row["access_stalls"] for row in accesses] == (
            [0, 0, 1, 2, 3] if version_case else [1, 2, 3]
        )
