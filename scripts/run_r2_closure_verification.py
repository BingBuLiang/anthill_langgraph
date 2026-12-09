"""Prepare or run one HVA-only calibration fixture on the existing S5 transport."""

import argparse
import asyncio
import json
from pathlib import Path

from run_p3_s5_verification import DEVICE, Fixture, run

from anthill.ctbench import CTBenchCase

CONFIG = "show running-config"
NEIGHBORS = "show ip ospf neighbor"
INTERFACE = "show ip ospf interface Ethernet1"
ENTRY = " passive-interface Ethernet1"
MECHANISM = "Passive OSPF configuration on Ethernet1 prevents the required adjacency."
CANDIDATE_CONFIG = f"router ospf 10\n{ENTRY}\n network 192.0.2.0 0.0.0.255 area 0\n"
ACTIVE_CONFIG = "router ospf 10\n passive-interface default\n no passive-interface Ethernet1\n"
NO_NEIGHBOR = "OSPF 10 area 0, Ethernet1, 0 neighbors.\n"
PASSIVE = (
    "Ethernet1 is up, line protocol is up. Process 10, area 0, 192.0.2.1/24.\n"
    "No Hellos (Passive interface). Neighbor Count is 0.\n"
    "Adjacent comparison: Ethernet2, process 10 area 0, one Full neighbor.\n"
)
UNKNOWN = "Ethernet1 is up, line protocol is up. OSPF process and area unavailable in this view.\n"
ACTIVE = (
    "Ethernet1 is up, line protocol is up. Process 10, area 0, 192.0.2.1/24.\n"
    "Active interface, Hello interval 10, Hello due in 7 seconds.\n"
    "Peer 192.0.2.2 in Init. Its Hello did not list the local router ID.\n"
)
CASES = {
    "v1": (CANDIDATE_CONFIG, NO_NEIGHBOR, PASSIVE),
    "v2": (
        f"router ospf 20\n{ENTRY}\n network 198.51.100.0 0.0.0.255 area 1\n",
        "OSPF 10, peer 192.0.2.2 in Init. The neighbor table omits the local interface.\n",
        UNKNOWN,
    ),
    "v3": (
        ACTIVE_CONFIG,
        "OSPF 10 area 0, Ethernet1, peer 192.0.2.2 INIT.\n",
        ACTIVE,
    ),
}


def calibration_fixture(scenario: str, *, coverage: str = "full_mechanism") -> Fixture:
    captures = dict(zip((CONFIG, NEIGHBORS, INTERFACE), CASES[scenario], strict=True))
    return Fixture(
        case=CTBenchCase(
            1,
            f"scenario:verification-calibration-{scenario}",
            f"The OSPF adjacency to 192.0.2.2 on {DEVICE} is down "
            "and the local peer never reaches Full.\n"
            "Route fault output format: fault node;destination IP;fault root cause. "
            "Fault root causes include: (1) routing process error. "
            "If multiple faults exist, report each one.\n"
            "Port fault output format: fault node;fault port;fault root cause. "
            "Fault root causes include: (1) interface protocol parameter error. "
            "If multiple faults exist, report each one.",
        ),
        actions=tuple(
            {
                "device": DEVICE,
                "command": command,
                "purpose": "Collect local configuration and peer state.",
            }
            for command in (CONFIG, NEIGHBORS)
        ),
        replies={
            (DEVICE, command): json.dumps(
                {
                    "status": "success",
                    "device_name": DEVICE,
                    "command_executed": command,
                    "result": content,
                }
            ).encode()
            for command, content in captures.items()
        },
        catalog={DEVICE: tuple(captures)},
        candidate={
            "hypotheses": [
                {
                    "mechanism": MECHANISM,
                    "rationale": "Passive OSPF on a required interface can suppress Hellos.",
                    "fault_targets": [DEVICE],
                }
            ]
        },
        goal={
            "coverage": coverage,
            "purpose": "challenge",
            "focus_devices": [DEVICE],
            "question": (
                "Is passive-interface Ethernet1 present in any OSPF process configuration?"
                if coverage == "premise"
                else MECHANISM
            ),
            "rationale": "Determine which conditions the evidence establishes for this candidate.",
        },
        handoff={
            "sufficiency": "PARTIAL",
            "summary": "Local configuration and neighbor state were collected.",
            "unresolved": ["Which local configuration is effective for the reported adjacency."],
        },
        label=f"OSPF verification calibration {scenario} (synthetic)",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=tuple(CASES))
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--hva-calls", type=int, choices=range(1, 7), default=5)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--expected-runtime-sha256")
    args = parser.parse_args()
    asyncio.run(
        run(
            calibration_fixture(args.scenario),
            args.run_dir,
            calls=args.hva_calls,
            live=args.live,
            expected_runtime=args.expected_runtime_sha256,
        )
    )


if __name__ == "__main__":
    main()
