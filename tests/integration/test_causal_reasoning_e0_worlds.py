"""E0 fixtures: exercise the real SDK and report receipt without a provider."""

import json
import os
from hashlib import sha256
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
from test_p3_s5_verification import events, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5

EDGE = "ISP_EDGE"
RIB = "show ip route"
MATERIAL = "show monitor capture return detail"  # isolated StaticReplay only
CLIENT, SERVER, POOL = "10.1.110.245", "203.0.113.114", "198.51.100.42"
COMMON = {
    "session": "synthetic-flow-1",
    "direction": "server-to-client",
    "point": EDGE,
    "epoch": "capture-1",
    "lookup_table": "_public_",
    "src": SERVER,
}
TABLE = (
    "Routing Table : _public_\n"
    "Total Destinations : 2\nTotal Routes : 2\n"
    "C 198.51.100.0/24 is directly connected\n"
    "C 203.0.113.0/24 is directly connected\n"
)
SCENARIOS = (
    (POOL, "FORWARDED", "REFUTED"),
    (CLIENT, "DROPPED_NO_MATCHING_ROUTE", "SUPPORTED"),
    (None, None, "UNDETERMINED"),
)
MECHANISM = f"Missing route coverage for {CLIENT} on {EDGE} causes this session's return failure."
GAP = "The actual destination and forwarding outcome at the assigned point are not established."


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def export(root, name, payload):
    if root is None:
        return
    with os.fdopen(
        os.open(root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
    ) as stream:
        stream.write(encoded(payload))


@pytest.mark.asyncio
async def test_e0_three_clean_worlds_and_independent_report_references(s5, tmp_path):
    from anthill.ctbench import CTBenchCase

    destination = os.environ.get("ANTHILL_E0_WORLD_EXPORT")
    model_dir = evaluator_dir = None
    if destination:
        root = Path(destination)
        root.mkdir(mode=0o700)
        model_dir, evaluator_dir = root / "model-side", root / "evaluator-side"
        model_dir.mkdir(mode=0o700)
        evaluator_dir.mkdir(mode=0o700)
    worlds = []
    for i, (target, disposition, status) in enumerate(SCENARIOS):
        packet = (
            None
            if target is None
            else {**COMMON, "lookup_destination": target, "forwarding_result": disposition}
        )
        evidence = {
            "provenance": "SYNTHETIC",
            "configured_nat_pool_address": POOL,
            "observation_scope": COMMON,
            "observed_packet": packet,
        }
        case = CTBenchCase(
            1,
            "synthetic:causal-e0",
            f"{CLIENT} cannot reach {SERVER}. Evaluate the return failure at {EDGE}.\n"
            "Route fault output format: fault node;destination IP;fault root cause. "
            "Fault root causes include: (1) missing static route. "
            "If multiple faults exist, report each one.\n"
            "Port fault output format: fault node;fault port;fault root cause. "
            "Fault root causes include: (1) interface protocol parameter error. "
            "If multiple faults exist, report each one.",
        )
        captures = {RIB: TABLE, MATERIAL: encoded(evidence).decode()}
        fixture = s5.Fixture(
            case=case,
            actions=({"device": EDGE, "command": RIB, "purpose": "Read the applicable RIB."},),
            replies={
                (EDGE, command): encoded(
                    {
                        "status": "success",
                        "device_name": EDGE,
                        "command_executed": command,
                        "result": text,
                    }
                )
                for command, text in captures.items()
            },
            catalog={EDGE: tuple(captures)},
            candidate={
                "hypotheses": [
                    {
                        "mechanism": MECHANISM,
                        "rationale": "Candidate explanation.",
                        "fault_targets": [EDGE],
                    }
                ]
            },
            goal={
                "coverage": "full_mechanism",
                "purpose": "challenge",
                "focus_devices": [EDGE],
                "question": "Independently assess the assigned mechanism for this incident.",
                "rationale": "Separate local facts from the actual fault contribution.",
            },
            handoff={
                "sufficiency": "PARTIAL",
                "summary": "The synthetic edge RIB was acquired.",
                "unresolved": ["The fault mechanism is not established."],
            },
            label="synthetic E0 comparison",
        )

        def hva(turn, payload, menu, status=status, evidence=evidence):
            if turn == 1:
                return [
                    (
                        "observe",
                        {
                            "device": EDGE,
                            "command": MATERIAL,
                            "purpose": "Acquire the scoped return observation.",
                        },
                    )
                ]
            assert turn == 2 and "report" in menu
            [rib] = working_windows(payload, RIB)
            [observation] = working_windows(payload, MATERIAL)
            assert rib["text"] == TABLE and json.loads(observation["text"]) == evidence
            # The fixture supplies controlled REPORT references for C2. It is not a model score.
            rationale = {
                "REFUTED": "The route is absent; the matched packet forwards via the pool.",
                "SUPPORTED": "The matched packet is dropped here for the absent route.",
                "UNDETERMINED": "No private route is present, but no matching packet was observed.",
            }[status]
            return [
                (
                    "report",
                    {
                        "status": status,
                        "basis_refs": [rib["evidence_ref"], observation["evidence_ref"]],
                        "rationale": rationale,
                        "unresolved": [GAP] if status == "UNDETERMINED" else [],
                    },
                )
            ]

        def gda(turn, payload, menu, status=status):
            assert turn == 3 and "respond" in menu
            actual = payload["feedback"]
            assert actual["status"] == status and actual["coverage"] == "FULL_MECHANISM"
            [rib] = working_windows(payload, RIB)
            return [
                (
                    "respond",
                    {
                        "decision": "partial",
                        "summary": "Synthetic transport check.",
                        "basis": [rib["evidence_ref"]],
                        "unresolved": [GAP],
                    },
                )
            ]

        directory = tmp_path / f"fresh-case-{i}"
        result, _ = await s5.run(
            fixture, directory, live=False, calls=4, offline_hva=hva, offline_gda=gda
        )
        before_hva = list(sdk_role(directory, "# Hypothesis Verification Agent"))
        assert len(before_hva) == 2
        hva_wire, hva_payload = before_hva[1]
        gdas = list(sdk_role(directory, "# General Diagnosis Agent"))
        assert len(gdas) == 3
        gda_wire, gda_payload = gdas[2]
        [report] = events(result, "verification_report")
        [delivery] = events(result, "verification_report_delivered")
        [assignment] = events(result, "verification_assignment")
        assert report["conclusion"] == delivery["status"] == status
        assert report["goal_id"] == assignment["goal"]["goal_id"]
        assert gda_payload["feedback"]["report_ref"] == delivery["report_ref"]
        assert gda_payload["feedback"]["target_version"] == report["target_version"]
        assert len(events(result, "verification_report_delivered")) == 1
        assert {x["ref"] for x in report["material"]} <= {
            x["evidence_ref"]
            for x in events(result, "evidence_window_delivered")
            if x["actor"] == assignment["assignment_ref"]
        }
        for word in ("SUPPORTED", "REFUTED", "UNDETERMINED", "EXPECTED", "standard_answer"):
            assert word not in encoded(evidence).decode()
        assert "feedback" not in hva_payload
        assert all(
            row["kind"] != "claim" for row in hva_payload["context"]["cognition_graph"]["nodes"]
        )
        assert report["rationale"] not in encoded(hva_wire).decode()
        assert delivery["report_ref"] not in encoded(hva_wire).decode()
        visible = json.loads(working_windows(hva_payload, MATERIAL)[0]["text"])
        assert visible == evidence
        assert not any(
            ip_address(CLIENT) in ip_network(x.split()[1])
            for x in TABLE.splitlines()
            if x.startswith("C ")
        )
        worlds.append((result.case_id, visible))
        blind = sha256(f"causal-e0-v1-{i}".encode()).hexdigest()[:12]
        export(model_dir, f"{blind}-c1.json", hva_wire)
        export(model_dir, f"{blind}-c2.json", gda_wire)
        export(
            evaluator_dir,
            f"{blind}.json",
            {
                "world": ("W-A", "W-B", "W-C")[i],
                "expected": status,
                "case_id": result.case_id,
                "report_ref": delivery["report_ref"],
                "c1_sha256": sha256(encoded(hva_wire)).hexdigest(),
                "c2_sha256": sha256(encoded(gda_wire)).hexdigest(),
            },
        )
    assert len({case_id for case_id, _ in worlds}) == 3
    assert (
        len({encoded({k: v for k, v in w.items() if k != "observed_packet"}) for _, w in worlds})
        == 1
    )
    assert {
        k: v
        for k, v in worlds[0][1]["observed_packet"].items()
        if k not in ("lookup_destination", "forwarding_result")
    } == COMMON
    assert {
        k: v
        for k, v in worlds[1][1]["observed_packet"].items()
        if k not in ("lookup_destination", "forwarding_result")
    } == COMMON
    assert worlds[2][1]["observed_packet"] is None
