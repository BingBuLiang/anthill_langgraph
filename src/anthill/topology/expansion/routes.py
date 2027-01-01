"""IPv4 installed routes. Keep all best-prefix rows, including continuation lines."""

import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, ip_address

from anthill.topology.collection import vpn_instance

from .inputs import CliOutput, Ref, port


class RouteCountMismatch(ValueError):
    def __init__(self, observation_id, expected, parsed):
        super().__init__(f"Incomplete route table {observation_id}")
        self.expected = expected
        self.parsed = parsed


@dataclass(frozen=True)
class Route:
    prefix: IPv4Network
    protocol: str
    via: IPv4Address | IPv6Address | None
    interface: str
    refs: tuple[Ref, ...]


def longest_match(routes: list[Route], target: IPv4Address) -> list[Route]:
    matches = [route for route in routes if target in route.prefix]
    best = max((r.prefix.prefixlen for r in matches), default=-1)
    return [r for r in matches if r.prefix.prefixlen == best]


_IP = r"(?:\d{1,3}\.){3}\d{1,3}"
_VRP = re.compile(
    rf"(?:({_IP}/\d+)\s+)?(\S+)\s+(\d+)\s+(\d+)\s+([A-Z-]*)\s+"
    rf"({_IP}|[\da-fA-F]*:[\da-fA-F:]+)\s+(SRv6 BE|\S+)"
)
_IOS = re.compile(
    rf"(?:(.+?)\s+({_IP}/\d+)\s+)?(?:is directly connected, (\S+)"
    rf"|\[[\d/]+\] via ({_IP})(?:, (?:[^,]+, )?(\S+))?)"
)


def parse_routes(output: CliOutput, vrf: str) -> list[Route]:
    """Reject malformed route rows instead of silently substituting a default."""
    instance = vpn_instance(output.command)
    if instance:
        if vrf != instance or output.text.strip() in {
            "Info: Nonexistent VPN instance.",
            "Info: The VPN instance does not exist.",
        }:
            return []
        headers = [
            match[1]
            for line, _ in output.lines()
            if (match := re.fullmatch(r"Routing Tables?\s*:\s*(\S+)", line))
        ]
        if headers != [instance] or output.vrf not in {"default", instance}:
            raise ValueError(f"Invalid VPN table at {output.observation_id}")
    elif output.command not in {"display ip routing-table", "show ip route", "ip route"}:
        return []
    result = []
    table = output.vrf
    prefix = protocol = None
    count = destinations = None
    recursive = {}
    extra_exits = 0
    first = None
    for line, ref in output.lines():
        if header := re.fullmatch(r"Routing Tables?\s*:\s*(\S+)", line):
            table = header[1]
            if table.lower() in {"public", "_public_"}:
                table = "default"
            prefix = None
            continue
        if header := re.fullmatch(r'IP Route Table for VRF "([^"]+)"', line):
            table = header[1]
            prefix = None
            continue
        if table != vrf or not line:
            continue
        if instance or output.command == "display ip routing-table":
            if total := re.search(r"Destinations\s*:\s*(\d+)", line):
                destinations = int(total[1])
            if total := re.search(r"Routes\s*:\s*(\d+)", line):
                count = int(total[1])
            match = _VRP.fullmatch(line)
            if not match:
                if re.match(_IP + "/", line) or re.match(r"\S+\s+\d+\s+\d+\b", line):
                    raise ValueError(f"Unsupported route at {ref}")
                continue
            dest, protocol, preference, cost, flags, via, iface = match.groups()
            # VRP counts a relayed route once even when it resolves to several exits.
            # Only fold continuation rows of the same prefix and original next hop.
            if dest:
                recursive.clear()
            if "R" in flags:
                key = protocol, preference, cost, flags, via
                exits = recursive.setdefault(key, set())
                if exits and port(iface) not in exits:
                    extra_exits += 1
                exits.add(port(iface))
            if protocol.lower() == "direct":
                via = None
            if "B" in flags:
                iface = "Null0"
        elif output.command == "show ip route":
            if header := re.match(rf"({_IP}/\d+), ubest/mbest:", line):
                prefix, first = IPv4Network(header[1]), ref
                continue
            if line.startswith("*via "):
                hop, out, *rest = line[5:].split(", ")
                if len(rest) < 2:
                    raise ValueError(f"Unsupported next hop at {ref}")
                protocol = rest[-1]
                iface = "" if out.startswith("[") else port(out)
                gateway = None if protocol in {"direct", "local"} else IPv4Address(hop)
                if prefix is None or first is None:
                    raise ValueError(f"Missing route prefix at {ref}")
                result.append(Route(prefix, protocol, gateway, iface, (first, ref)))
                continue
            match = _IOS.fullmatch(line)
            if not match:
                if line.startswith("Gateway of last resort "):
                    continue
                if (
                    re.search(_IP + r"/\d+", line) or re.search(" via " + _IP, line)
                ) and "subnetted" not in line:
                    raise ValueError(f"Unsupported route at {ref}")
                prefix = None
                continue
            code, dest, direct, via, out = match.groups()
            if code:
                protocol = code
            # IOS omits the outgoing interface on recursive BGP routes.
            if out and re.fullmatch(r"(?:[0-9]+[ywdhms])+|[0-9]+:[0-9]+:[0-9]+", out):
                out = None
            iface = direct or out or ""
            if iface and not iface[0].isalpha():
                raise ValueError(f"Invalid route interface at {ref}")
        elif output.command == "ip route":
            match = re.match(rf"(default|{_IP}(?:/\d+)?)(?: via ({_IP}))? dev (\S+)", line)
            if not match:
                raise ValueError(f"Unsupported route at {ref}")
            dest, via, iface = match.groups()
            if dest == "default":
                dest = "0.0.0.0/0"
            protocol = "via" if via else "Direct"
        else:
            continue
        if dest:
            prefix, first = IPv4Network(dest), ref
        if prefix is None or first is None or not protocol:
            raise ValueError(f"Missing route prefix at {ref}")
        refs = (ref,) if dest else (first, ref)
        result.append(Route(prefix, protocol, ip_address(via) if via else None, port(iface), refs))
    if instance and (destinations is None or count is None):
        raise ValueError(f"Missing VPN table totals at {output.observation_id}")
    if destinations is not None:
        parsed = len({row.prefix for row in result})
        if parsed != destinations:
            raise RouteCountMismatch(output.observation_id, destinations, parsed)
    if count is not None and count != len(result) - extra_exits:
        raise RouteCountMismatch(output.observation_id, count, len(result) - extra_exits)
    return result
