"""Offline checks through production SDK requests, SQLite, and the CTBench gateway."""

import json
from dataclasses import replace

import pytest

from test_p3_s5_verification import claim, claim_rows, events, s5, sdk_role, working_windows  # noqa: F401

from anthill.contracts.enums import CaseStatus
from anthill.ctbench import CTBenchCase


@pytest.mark.parametrize(("phy", "assessment"), [("up(sd)", "UNDETERMINED"), ("up", "PROVISIONAL")])
async def test_l2_skill_preserves_local_facts_and_delivery_uncertainty(s5, tmp_path, phy, assessment):
    vlan = "display vlan"
    interfaces = "display interface brief"
    device = s5.DEVICE
    local_fact = "The local trunk carries tagged VLAN 30."
    unresolved = "Peer path identity and VRRP advertisement arrival and handling remain unobserved."
    initial = s5.synthetic_fixture("atomic")
    captures = {
        vlan: "VID  Type     Ports\n30   common   TG:Eth-Trunk1(U)\n",
        interfaces: (
            "PHY: Physical; (sd): STP instance discarding\n"
            "Interface                PHY       Protocol\n"
            f"Eth-Trunk1               {phy:<9} up\n"
            "GigabitEthernet0/0/1     down      down\n"
            "GigabitEthernet0/0/2     up        up\n"
        ),
    }
    fixture = replace(
        initial, label="synthetic L2 evidence limits",
        case=CTBenchCase(1, "scenario:s6-l2-synthetic",
                         f"The default gateway 192.0.2.254 is unreachable near {device}. "
                         "Both VRRP peers report Master.\n"
                         + "Route fault" + initial.case.question.partition("Route fault")[2]),
        replies={
            (device, command): json.dumps({
                "status": "success", "device_name": device, "command_executed": command, "result": data,
            }).encode()
            for command, data in captures.items()
        },
        catalog={device: tuple(captures)},
        actions=({"device": device, "command": vlan, "purpose": "Establish local VLAN membership."},),
        candidate={"hypotheses": [{
            "mechanism": "An interruption of advertisement delivery may explain the two local roles.",
            "rationale": "Investigate whether the forwarding path allowed the peers to communicate.",
            "fault_targets": [device],
        }]},
        goal={**initial.goal, "question": "Did these peers receive each other's VRRP advertisements?"},
        handoff={"sufficiency": "PARTIAL", "summary": "The local trunk lists tagged VLAN 30.",
                 "unresolved": [unresolved]},
    )

    def hva(turn, payload, _):
        if turn == 1:
            return [("learn", {"skill_id": "diagnostic.l2_adjacency"})]
        if turn == 2:
            return [("learn", {"skill_id": "diagnostic.vrrp"}),
                    ("observe", {"device": device, "command": interfaces, "purpose": "Check local link states."})]
        if turn == 3:
            [member] = working_windows(payload, vlan)
            [status] = working_windows(payload, interfaces)
            assert "TG:Eth-Trunk1(U)" in member["text"] and phy in status["text"]
            return [("claim", {"claims": [
                claim(local_fact, basis=[member["evidence_ref"]], verdict="SUPPORTED",
                      rationale="The local port is listed as tagged."),
                claim("Both peers received the advertisements over this trunk.",
                      basis=[status["evidence_ref"]], verdict=assessment, rationale=unresolved),
            ]})]
        if turn == 4:
            return [("observe", {"device": device, "command": "system-view", "purpose": "Authorization negative."})]
        assert turn == 5
        claims = claim_rows(payload)
        assert claims[local_fact]["evaluations"][0]["status"] == "SUPPORTED"
        return [("report", {"status": assessment, "rationale": unresolved, "unresolved": [unresolved],
                            "basis_refs": [row["version_ref"] for row in claims.values()]})]

    result, _ = await s5.run(fixture, tmp_path / "l2", offline_hva=hva)
    assert result.status == CaseStatus.ABSTAINED
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "COMPLETED"
    assert report["conclusion"] == assessment and report["unresolved_conditions"] == [unresolved]
    [delivered] = events(result, "verification_report_delivered")
    assert delivered["unresolved"] == [unresolved]
    assert not result.context_pack.prior_verification_reports[0]["eligible_for_rca"]
    assert len(events(result, "verification_read")) == 1
    assert any(row["outcome"] in {"BLOCKED", "REJECTED"} for row in events(result, "verification_action_result"))
    wire = [json.dumps(request) for request, _ in sdk_role(tmp_path / "l2", "# Hypothesis Verification Agent")]
    assert any("discarding instance" in request for request in wire)
    assert any("advertisement failing to arrive" in request for request in wire)
