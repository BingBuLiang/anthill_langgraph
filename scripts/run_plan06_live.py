"""Run a Plan 06 live case only after two successful independent lab checks."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from dotenv import dotenv_values


def preflight(case: str, lab: str) -> bool:
    settings = {**dotenv_values(".env"), **os.environ}
    docker = [settings.get("ANTHILL_DOCKER_CLI") or "docker"]
    if endpoint := settings.get("ANTHILL_DOCKER_ENDPOINT"):
        docker.extend(("--host", endpoint))

    def exec_node(node: str, *args: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [*docker, "exec", f"clab-{lab}-{node}", *args],
            capture_output=True, text=True, timeout=15, check=False,
        )
        print(f"{node} {list(args)} => {result.returncode}")
        print(result.stdout + result.stderr, end="", flush=True)
        return result

    def vty(node: str, command: str) -> str:
        result = exec_node(node, "vtysh", "-c", command)
        return result.stdout if result.returncode == 0 else ""

    def ping(node: str, address: str, *, reachable: bool) -> bool:
        result = exec_node(node, "ping", "-c", "2", "-W", "1", address)
        if reachable:
            return result.returncode == 0 and "2 packets received" in result.stdout
        # Installation may fail immediately when the kernel selects a blackhole.
        return result.returncode != 0 and (
            "0 packets received" in result.stdout or
            (case == "installation" and "sendto: Invalid argument" in result.stderr)
        )

    devices = (
        ("ce", "isp", "origin", "client", "server")
        if case.startswith("f1")
        else ("r1", "r2", "r3")
    )
    if not all(exec_node(node, "ip", "link", "show", "eth0").returncode == 0 for node in devices):
        return False
    if case.startswith("f1"):
        alternate = case == "f1-alternate"
        ce_config = vty("ce", "show running-config")
        isp_config = vty("isp", "show running-config")
        advertised = vty("isp", "show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes")
        return all((
            "BGP state = Established" in vty("ce", "show bgp neighbors 192.0.2.6"),
            "BGP state = Established" in vty("isp", "show bgp neighbors 192.0.2.10"),
            f"route-map FROM-ISP {'permit' if alternate else 'deny'} 5" in ce_config,
            f"route-map TO-CE {'deny' if alternate else 'permit'} 10" in isp_config,
            "10.20.20.0/24" in advertised,
            ("10.10.10.0/24" in advertised) is not alternate,
            ping("client", "10.20.20.10", reachable=True),
            ping("client", "10.10.10.10", reachable=False),
        ))
    if case == "installation":
        route = vty("r3", "show ip route 10.10.1.0/24")
        return all((
            "BGP state = Established" in vty("r3", "show bgp neighbors 192.0.2.5"),
            "BGP state = Established" in vty("r2", "show bgp neighbors 192.0.2.1"),
            "best" in vty("r3", "show bgp ipv4 unicast 10.10.1.0/24"),
            'Known via "static", distance 1' in route and "unreachable (blackhole)" in route,
            'Known via "bgp"' in route,
            ping("r3", "192.0.2.5", reachable=True),
            ping("r3", "10.10.1.1", reachable=False),
        ))
    neighbors = vty("r1", "show ip ospf neighbor")
    return all((
        any("3.3.3.3" in row and "Full/" in row for row in neighbors.splitlines()),
        "2.2.2.2" not in neighbors,
        "Area 0.0.0.0" in vty("r1", "show ip ospf interface eth1"),
        "Area 0.0.0.1" in vty("r2", "show ip ospf interface eth1"),
        ping("r1", "192.0.2.2", reachable=True),
        ping("r1", "10.10.3.1", reachable=True),
        ping("r1", "10.10.2.1", reachable=False),
    ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("f1", "installation", "ospf"))
    parser.add_argument("--lab", required=True)
    parser.add_argument("--scenario", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--llm-call-limit", type=int, choices=(28, 36))
    parser.add_argument("--strict-single-action", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    state = args.output / "sample_status.json"
    try:
        for _ in range(2):
            if not preflight(args.case, args.lab):
                state.write_text(json.dumps({"status": "INVALID_EXPERIMENTAL_ENVIRONMENT"}))
                return 2
            time.sleep(2)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        state.write_text(json.dumps({"status": "INVALID_EXPERIMENTAL_ENVIRONMENT"}))
        return 2

    scope = ("CE", "ISP", "ORIGIN") if args.case == "f1" else ("R1", "R2", "R3")
    command = [
        sys.executable, "-m", "anthill.entrypoints.cli", "diagnose", "--execute", "--live-agents",
        "--input", str(args.scenario),
        "--state-db", str(args.output / "state.sqlite3"),
    ]
    for device in scope:
        command.extend(("--request-device", device))
    if args.llm_call_limit is not None:
        command.extend(("--llm-call-limit", str(args.llm_call_limit)))
    if args.strict_single_action:
        command.append("--strict-single-action")
    environment = {
        **os.environ, "ANTHILL_CONTAINERLAB_NAME": args.lab, "ANTHILL_DIAGNOSE": "1",
        "ANTHILL_REPAIR": "0", "ANTHILL_DEEPSEEK_THINKING": "0",
    }
    state.write_text(json.dumps({"status": "PREFLIGHT_PASSED"}))
    with (args.output / "run.json").open("w") as out, (args.output / "run.stderr").open("w") as err:
        result = subprocess.run(command, env=environment, stdout=out, stderr=err, check=False)
        code = result.returncode
    try:
        stable = preflight(args.case, args.lab)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        stable = False
    state.write_text(json.dumps({
        "status": "FINISHED" if stable else "INVALID_EXPERIMENTAL_ENVIRONMENT",
        "exit_code": code,
    }))
    return code if stable else 2


if __name__ == "__main__":
    raise SystemExit(main())
