"""Correctable Host responses on the offline model wire."""

import json

from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import GDA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.errors import CliCommandDenied
from anthill.network.tools import cli_rejection


def test_command_choices_follow_replay_availability():
    def denied(commands):
        error = CliCommandDenied(code="COMMAND_FAMILY_DENIED", device="R",
                                 reason="Unsupported read.", allowed_commands=commands)
        return cli_rejection(error, {"command": "show ip route detail"})["detail"][0]

    commands = ("show arp", "show bgp", "show clock", "show interfaces", "show ip route")
    issue = denied(commands)
    assert issue["allowed_commands"][0] == "show ip route"
    assert set(issue["allowed_commands"]) <= set(commands)
    assert "replay" in issue["guidance"]
    assert "list_commands" not in denied(())["guidance"]


async def test_request_feedback_tracks_failed_field_and_report_state(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "request.db")
    wires = []
    request = {"receiver": "Scoping", "targets": ["unknown"], "instruction": "Check link."}

    def respond(ctx):
        if ctx["capability"] != GDA:
            return [WAIT]
        n = len(wires)
        if n == 1:
            return [("request", request)]
        if n > 5:
            return [WAIT]
        [event] = ctx["projection"]["feedback"]
        [issue] = event["detail"]
        if n == 2:
            assert issue["field_path"] == "targets[0]" and issue["reference"] == "unknown"
            assert "topology" in issue["message"]
            return [("request", {**request, "references": ["E7"]})]
        if n == 3:
            repeated = ctx["repetition_feedback"]
            assert repeated["field_path"] == "targets[0]" and repeated["count"] == 2
            assert repeated["repair"] == "targets[0]"
            return [("request", {**request, "targets": [], "references": ["bad"]})]
        if n == 4:
            assert issue["field_path"] == "references[0]" and "Evidence" in issue["message"]
            assert not ctx.get("repetition_feedback")
            return [("report", {"reason": "Additional finding."})]
        assert issue["open_requests"] == [] and "wait" in issue["next_step"]
        assert "Supply missing" not in str(issue)
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(wires) >= 5


async def test_capture_boundaries_and_recovery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "bounds.db")
    wires = []
    raw = "α\r\nsecond\n"
    size = len(raw.encode())

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1], [2, 3]]}),
                    ("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [3, 6]}),
                    ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [size, size + 1]}),
                    ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [size, size]}),
                    ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [1, 1]}),
                    ("read_observation", {"purpose": "Verify output.", "observation": "O99", "byte_range": [size, size]})]
        if n == 3:
            events = ctx["projection"]["feedback"]
            issue = events[0]["detail"][0]
            assert issue["field_path"] == "line_ranges[1]" and issue["line_count"] == 2
            assert not issue["committed"]
            assert events[1]["result"]["errors"][0]["line_count"] == 2
            assert events[2]["result"]["errors"][0]["code"] == "END_OF_OBSERVATION"
            assert events[3]["detail"][0]["code"] == "END_OF_OBSERVATION"
            assert "end of" in events[3]["detail"][0]["message"]
            for event in events[4:]:
                assert "captured_bytes" not in event["detail"][0]
                assert "END_OF_OBSERVATION" not in str(event)
            assert "END_OF_OBSERVATION" in json.dumps(wires[-1]["messages"])
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 2]]})]
        if n == 4:
            assert len(ctx["projection"]["feedback"][0]["result"]["evidence_refs"]) == 1
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}}, submitted=wires)
    assert len(wires) >= 4


async def test_dynamic_cli_can_reformulate_without_catalog(tmp_path, monkeypatch):
    from test_p4_a_2_vertical_slices import RecordEnvironment

    from anthill.host.policy import HostPolicy
    from anthill.network.reads import READ_CLI

    store = SQLiteDomainStore(tmp_path / "dynamic.db")
    env = RecordEnvironment()
    wires = []

    def respond(ctx):
        assert "list_commands" not in {item["function"]["name"] for item in wires[-1]["tools"]}
        if len(wires) == 1:
            return [read("show unsupported-query")]
        if len(wires) == 2:
            [event] = ctx["projection"]["feedback"]
            assert event["reason_code"] == "COMMAND_FAMILY_DENIED"
            assert "list_commands" not in str(event) and "replay" not in str(event)
            assert "closest_authorized_commands" not in event["result"]
            return [read("show version")]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, environment=env, submitted=wires,
                   host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                                          allowed_operations=frozenset({READ_CLI})))
    assert [call.command for call in env.adapter.calls] == ["show version"]


async def test_report_repair_tracks_only_delivered_open_requests(tmp_path, monkeypatch):
    from test_structural_assertions_k4 import SCOPING

    store = SQLiteDomainStore(tmp_path / "report.db")
    turns = 0
    missing = ("report", {"reason": "No link established."})

    def respond(ctx):
        nonlocal turns
        if ctx["capability"] == GDA:
            if not turns:
                return [("request", {"receiver": "Scoping", "instruction": "Check link."}), WAIT]
            return [WAIT]
        assert ctx["capability"] == SCOPING
        turns += 1
        if turns == 1:
            return [missing]
        [event] = ctx["projection"]["feedback"]
        if turns == 2:
            assert event["detail"][0]["open_requests"] == ctx["inbound"] == ["Q1"]
            return [("report", {**missing[1], "request_id": "Q1"})]
        if turns == 3:
            assert event["outcome"] == "ACCEPTED"
            return [missing]
        assert event["detail"][0]["open_requests"] == []
        assert "inform" in event["detail"][0]["next_step"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert turns == 4


async def test_replay_suggestions_are_device_local_and_advisory(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "replay.db")
    wires = []
    captures = {
        "EXAMPLE": {cmd: "fixture" for cmd in (
            "show arp", "show bgp", "show clock", "show interfaces", "show ip route",
        )},
        "OTHER": {"show ip route detail": "another device"},
    }

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("show ip route detail")]
        if n in (2, 3):
            [event] = ctx["projection"]["feedback"]
            choices = event["detail"][0]["allowed_commands"]
            assert choices[0] == "show ip route" and set(choices) <= captures["EXAMPLE"].keys()
            result = event["result"]
            assert result["code"] == "COMMAND_NOT_SUPPORTED"
            assert result["requested_command"] == "show ip route detail"
            assert result["closest_authorized_commands"] == ["show ip route"]
            assert "suffix 'detail'" in result["guidance"]
            if n == 2:
                return [read("show ip route detail")]
            assert ctx["repetition_feedback"]["repair"] == "command"
            return [read("show interfaces")]
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert reads == [("EXAMPLE", "show interfaces")]


def test_replay_suffix_is_only_inferred_from_complete_tokens():
    error = CliCommandDenied(code="COMMAND_FAMILY_DENIED", device="R", reason="Unavailable.",
                             allowed_commands=("display ip", "display ip routing-table"))
    result = cli_rejection(error, {"command": "DISPLAY ip routing-table vpn all"})["result"]
    assert result["closest_authorized_commands"] == ["display ip routing-table"]
    assert "suffix 'vpn all'" in result["guidance"]
    result = cli_rejection(error, {"command": "display ipv6 route"})["result"]
    assert "suffix" not in result["guidance"]
