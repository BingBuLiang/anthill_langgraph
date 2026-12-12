"""Offline NAT return-path calibration through the production GDA/HVA wire.

The identical route table is true evidence in all worlds; only a matched return
packet can decide which destination this edge actually looked up. The verdict
oracle is test-only, not a production inference rule or a live model response.
"""

import json
from ipaddress import ip_address, ip_network

from native_tool_fixture import stored_material
import pytest
from test_p3_s5_verification import events, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5

EDGE = "ISP_EDGE"
RIB = "show ip route"
PACKET = "show monitor capture return detail"
CLIENT = "10.1.110.245"
SERVER = "203.0.113.114"
POOL = "198.51.100.42"
FLOW = "sampled-client-server-session"
TABLE = (
    "Routing Table : _public_\n"
    "C 198.51.100.0/24 is directly connected\n"
    "C 203.0.113.0/24 is directly connected\n"
)
HYPOTHESIS = f"{EDGE} drops replies for this session because it lacks a route to {CLIENT}."
GAP = "The destination at the edge's route lookup was not observed for this session."
SCENARIOS = (
    pytest.param(POOL, "forwarded", "REFUTED", id="nat-applied-pool-is-routable"),
    pytest.param(CLIENT, "dropped-no-route", "SUPPORTED", id="untranslated-client-drops"),
    pytest.param(None, None, "UNDETERMINED", id="nat-config-present-no-packet-evidence"),
)


def assess_observed_return(rib, observation):
    routes = [ip_network(line.split()[1]) for line in rib.splitlines() if line.startswith("C ")]
    assert not any(ip_address(CLIENT) in route for route in routes)
    packet = observation.get("observed_return")
    if not packet or packet.get("flow") != FLOW or packet.get("source") != SERVER:
        return "UNDETERMINED", GAP
    target = ip_address(packet["destination_at_edge_lookup"])
    matching_routes = [route for route in routes if target in route]
    if (
        target == ip_address(CLIENT) and not matching_routes
        and packet["disposition"] == "dropped-no-route"
    ):
        return "SUPPORTED", "The matched packet targets the client and drops at the edge."
    if target == ip_address(POOL) and matching_routes and packet["disposition"] == "forwarded":
        return "REFUTED", "The matched packet targets the NAT pool and forwards at the edge."
    return "UNDETERMINED", GAP


@pytest.mark.parametrize(("lookup_destination", "disposition", "expected"), SCENARIOS)
async def test_q37_return_route_requires_actual_lookup_destination(
    s5, tmp_path, lookup_destination, disposition, expected,
):
    from anthill.ctbench import CTBenchCase

    packet = None if lookup_destination is None else {
        "flow": FLOW,
        "source": SERVER,
        "destination_at_edge_lookup": lookup_destination,
        "disposition": disposition,
    }
    captures = {RIB: TABLE, PACKET: json.dumps({
        "nat_pool_configured": POOL,
        "observed_return": packet,
    }) + "\n"}
    fixture = s5.Fixture(
        case=CTBenchCase(
            1, "scenario:p5-q37-nat-return-counterexample",
            f"The client {CLIENT} cannot reach the server {SERVER} through {EDGE}. "
            "Determine whether the edge drops return packets for this client.\n"
            "Route fault output format: fault node;destination IP;fault root cause. "
            "Fault root causes include: (1) missing static route. "
            "If multiple faults exist, report each one.\n"
            "Port fault output format: fault node;fault port;fault root cause. "
            "Fault root causes include: (1) interface protocol parameter error. "
            "If multiple faults exist, report each one.",
        ),
        actions=({"device": EDGE, "command": RIB, "purpose": "Read the edge RIB."},),
        replies={(EDGE, command): json.dumps({
            "status": "success", "device_name": EDGE, "command_executed": command, "result": text,
        }).encode() for command, text in captures.items()},
        catalog={EDGE: tuple(captures)},
        candidate={"hypotheses": [{
            "mechanism": HYPOTHESIS,
            "rationale": "NAT may change the destination used to route return traffic.",
            "fault_targets": [EDGE],
        }]},
        goal={
            "coverage": "full_mechanism", "purpose": "challenge", "focus_devices": [EDGE],
            "question": f"What destination does {EDGE} look up for this flow, and is it dropped?",
            "rationale": "Separate absence of a private route from the observed lookup outcome.",
        },
        handoff={
            "sufficiency": "PARTIAL", "summary": "The edge RIB is available.",
            "unresolved": ["Whether the return packet still targets the client."],
        },
        label="synthetic Q37 NAT return calibration",
    )
    observed = {}
    errors = []

    def checked(callback):
        def wrapped(*args):
            try:
                return callback(*args)
            except Exception as exc:
                errors.append(exc)
                raise
        return wrapped

    def hva(turn, payload, menu):
        if turn == 1:
            return [("observe", {
                "device": EDGE, "command": PACKET, "purpose": "Match the return flow and lookup.",
            })]
        assert turn == 2 and "report" in menu
        [rib] = working_windows(payload, RIB)
        [capture] = working_windows(payload, PACKET)
        assert rib["text"] == TABLE and json.loads(capture["text"])["nat_pool_configured"] == POOL
        status, rationale = assess_observed_return(rib["text"], json.loads(capture["text"]))
        observed["refs"] = [rib["evidence_ref"], capture["evidence_ref"]]
        return [("report", {
            "status": status, "rationale": rationale, "basis_refs": observed["refs"],
            "unresolved": [GAP] if status == "UNDETERMINED" else [],
        })]

    def gda(turn, payload, menu):
        assert "respond" in menu
        [rib] = working_windows(payload, RIB)
        if turn == 3:
            report = payload["feedback"]
            assert report["status"] == expected and report["coverage"] == "FULL_MECHANISM"
            [hyp] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return [("respond", {
                "decision": "complete", "summary": HYPOTHESIS,
                "selected": [{
                    "hypothesis": hyp["version_ref"],
                    "reports": [report["report_ref"]],
                    "anchor": {
                        "kind": "NON_CONFIGURATION", "device": EDGE, "object": "IP routing table",
                        "entry": "Routing Table : _public_", "evidence": rib["evidence_ref"],
                        "destination": CLIENT, "fault_reason": "missing static route",
                    },
                }],
                "basis": [rib["evidence_ref"]],
                "explained_symptoms": ["Missing return routing prevents completion of the flow."],
            })]
        assert turn == 4 and expected != "SUPPORTED"
        feedback = payload["admission_feedback"]
        codes = {feedback["code"], *(item["code"] for item in feedback.get("errors", []))}
        assert ("RCA_CONTESTED_MECHANISM" if expected == "REFUTED"
                else "RCA_REPORT_NOT_SUPPORTED") in codes
        observed["rejected"] = True
        return [("respond", {
            "decision": "partial", "summary": "The edge table lacks a private route.",
            "basis": [rib["evidence_ref"]],
            "unresolved": ["A complete diagnosis is not supported."],
        })]

    directory = tmp_path / "nat-return"
    result, store = await s5.run(
        fixture, directory, calls=4, live=False, offline_hva=checked(hva), offline_gda=checked(gda),
    )
    if errors:
        raise errors[0]
    [report] = events(result, "verification_report")
    [delivery] = events(result, "verification_report_delivered")
    [assignment] = events(result, "verification_assignment")
    assert report["conclusion"] == delivery["status"] == expected
    index = stored_material(store, result.case_id)
    observed["refs"] = [index[ref] for ref in observed["refs"]]
    assert set(observed["refs"]) == {item["ref"] for item in report["material"]}
    assert set(observed["refs"]) <= {
        row["evidence_ref"] for row in events(result, "evidence_window_delivered")
        if row["actor"] == assignment["assignment_ref"]
    }
    assert report.get("unresolved_conditions", []) == ([GAP] if expected == "UNDETERMINED" else [])
    assert result.diagnostic_decision == ("complete" if expected == "SUPPORTED" else "partial")
    assert observed.get("rejected", False) is (expected != "SUPPORTED")
    assert result.termination["verification_budget_used"]["NETWORK_READ"] == 2
    assert len(list(sdk_role(directory, "# Hypothesis Verification Agent"))) == 2
