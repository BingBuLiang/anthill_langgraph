"""Material and independent REPORT contracts at the final SDK and SQLite boundaries."""

import json
from hashlib import sha256

import pytest
from httpx import Response
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource, CaseStatus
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
        assert feedback["projected_receipt_refs"] == [
            "receipt:" + windows[1]["receipt_id"],
        ]
        assert [row["receipt_id"] for row in windows] == [
            row["receipt_id"] for row in gda[1]["evidence_working_set"]
        ]
        return tools_reply("respond", {"decision": "abstain", "reason": "No causal comparison."})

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
        return tools_reply("respond", {"decision": "abstain", "reason": "The mechanism remains open."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
        quotas={BudgetResource.NETWORK_READ: 2},
    )
    assert result.status is CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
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


async def test_unconfirmed_search_stall_keeps_its_stop_reason(tmp_path, monkeypatch):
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
            return tools_reply("respond", {"decision": "abstain", "reason": "No new evidence."})
        return tools_reply("look", visible_slice)

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, first_action_batch=True,
    )
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "diagnosis_correction")
    [stop] = events(result, "diagnosis_stopped")
    assert stop["stop_code"] == "NO_PROGRESS"
    assert any(
        row["status"] == "SKIPPED" and row["code"] == "NO_PROGRESS"
        for event in events(result, "native_tool_batch") for row in event.get("results", [])
    )
