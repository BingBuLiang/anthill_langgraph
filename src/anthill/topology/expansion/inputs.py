"""One caller-selected snapshot. Refs are (observation ID, 1-based line)."""

import re
from dataclasses import dataclass
from ipaddress import IPv4Interface

from anthill.topology.collection import vpn_instance

type Ref = tuple[str, int]


@dataclass(frozen=True)
class CliOutput:
    device: str
    command: str
    text: str
    observation_id: str
    vrf: str = "default"

    def lines(self):
        for number, line in enumerate(self.text.splitlines(), 1):
            yield line.strip(), (self.observation_id, number)


def port(name: str) -> str:
    return re.sub(r"^(GigabitEthernet|Gi)(?=\d)", "GE", name.replace("HundredGigE", "HGE"))


CONFIGS = {"display current-configuration", "show running-config"}


def interfaces(output: CliOutput):
    """Split interface blocks once per projection. VRF applies to the whole block."""
    name = None
    scope = output.vrf
    body = []
    start = None
    refs = ()
    for line, ref in output.lines():
        if line in {"#", "!"} or line.startswith("interface "):
            if name:
                yield name, scope, refs, body
            name = port(line[10:]) if line.startswith("interface ") else None
            start = ref
            scope, refs, body = output.vrf, (ref,), []
        elif name:
            if line.startswith(
                (
                    "ip binding vpn-instance ",
                    "ip vrf forwarding ",
                    "vrf forwarding ",
                    "vrf member ",
                    "ip vpn-instance ",
                )
            ):
                scope = line.split()[-1]
                refs = (start, ref)
            body.append((line, ref))
    if name:
        yield name, scope, refs, body


def parse_gap(output, component, reason):
    return dict(
        status="UNRESOLVED",
        device=output.device,
        observation_id=output.observation_id,
        command=output.command,
        component=component,
        reason=reason,
    )


def snapshot(outputs, *, gaps=None):
    """Coalesce replayed observations. Never resolve conflicting versions by arrival order."""
    groups = {}
    for output in outputs:
        key = output.device, output.command, output.vrf
        groups.setdefault(key, set()).add(output)
    selected = []
    for key, rows in sorted(groups.items()):
        if len(rows) == 1:
            selected.extend(rows)
        elif gaps is None:
            raise ValueError(f"Select one observation for {key}")
        else:
            command = key[1]
            component = "snapshot"
            if vpn_instance(command) or command in {
                "display ip routing-table",
                "show ip route",
                "ip route",
            }:
                component = "route"
            elif command in CONFIGS or command in {
                "ip addr",
                "display ip interface brief",
                "show ip interface brief",
                "display vrrp verbose",
            }:
                component = "address"
            gaps.extend(
                parse_gap(o, component, "conflicting_versions")
                for o in sorted(rows, key=lambda o: o.observation_id)
            )
    return iter(selected)


def configured_ipv4(line: str):
    """Explicit address only, ignoring negotiated and unnumbered interfaces."""
    match = re.fullmatch(r"ip address ([\d.]+)(?:/| )([\d.]+)(?: .*)?", line)
    if match:
        return IPv4Interface(f"{match[1]}/{match[2]}").ip
