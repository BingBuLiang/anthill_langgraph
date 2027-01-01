"""IPv4 neighbor and VLAN forwarding observations. Never infer absence from a missing row."""

import re
from dataclasses import dataclass
from ipaddress import IPv4Address

from .inputs import CliOutput, Ref, port
from .templates import records


@dataclass(frozen=True)
class Neighbor:
    device: str
    vrf: str
    ip: str
    interface: str
    mac: str | None
    state: str
    ref: Ref
    access_port: str | None = None


@dataclass(frozen=True)
class Learning:
    device: str
    vlan: int
    mac: str
    interface: str
    ref: Ref


def mac_address(value: str) -> str:
    raw = re.sub("[-:.]", "", value).lower()
    if not re.fullmatch("[0-9a-f]{12}", raw):
        raise ValueError(f"Invalid MAC address {value}")
    return ":".join(re.findall("..", raw))


def arp_scope(output: CliOutput) -> str:
    if output.command == "show ip arp":
        contexts = re.findall(r"IP ARP Table for context (\S+)", output.text)
        if len(contexts) > 1:
            raise ValueError(f"Select one ARP context for {output.observation_id}")
        if contexts:
            return contexts[0]
    return output.vrf


def neighbors(output: CliOutput):
    device, scope = output.device, arp_scope(output)
    if output.command == "show ip arp":
        platform = "nxos" if "IP ARP Table for context " in output.text else "ios"
        count = 0
        for row, ref in records(output, f"cisco_{platform}_show_ip_arp"):
            count += 1
            if platform == "ios" and row["AGE"] == "-":
                continue  # local or static, not a learned adjacency
            value = row["MAC_ADDRESS"]
            mac = None if value.lower() == "incomplete" else mac_address(value)
            yield Neighbor(
                device,
                scope,
                str(IPv4Address(row["IP_ADDRESS"])),
                port(row["INTERFACE"]),
                mac,
                "arp" if mac else "incomplete",
                ref,
            )
        total = re.search(r"Total number of entries:\s*(\d+)", output.text)
        if total and count != int(total[1]):
            raise ValueError(f"Incomplete ARP table {output.observation_id}")
        return

    if output.command.startswith("ip neigh"):
        dev = re.search(r"\bdev (\S+)", output.command)
        for line, ref in output.lines():
            if not re.match(r"^\d+\.", line):
                continue
            fields = line.split()
            if fields[-1] in {"dev", "lladdr"}:
                raise ValueError(f"Incomplete neighbor at {ref}")
            interface = dev[1] if dev else ""
            if "dev" in fields:
                interface = fields[fields.index("dev") + 1]
            value = mac_address(fields[fields.index("lladdr") + 1]) if "lladdr" in fields else None
            yield Neighbor(
                device,
                scope,
                str(IPv4Address(fields[0])),
                port(interface),
                value,
                fields[-1].lower(),
                ref,
            )
        return

    if output.command not in {"display arp", "display arp all"}:
        return
    count = 0
    for line, ref in output.lines():
        if not re.match(r"^\d+\.", line):
            continue
        fields = line.split()
        count += 1
        if len(fields) >= 3 and fields[2] == "I":
            continue
        if len(fields) not in (5, 6) or not fields[3].startswith(("D", "S")):
            raise ValueError(f"Unsupported ARP entry at {ref}")
        ip, value, _, kind, interface, *vpn = fields
        if match := re.fullmatch(r"[DS]/(\d+)", kind):
            interface = "Vlanif" + match[1]
        else:
            interface = re.sub(r"^Eth(?=\d)", "Ethernet", interface)
        yield Neighbor(
            device,
            vpn[0] if vpn else scope,
            str(IPv4Address(ip)),
            port(interface),
            None if value.lower() == "incomplete" else mac_address(value),
            "incomplete" if value.lower() == "incomplete" else "arp",
            ref,
            port(fields[4]),
        )
    total = re.search(r"Total:\s*(\d+)", output.text)
    if total and count != int(total[1]):
        raise ValueError(f"Incomplete ARP table {output.observation_id}")


FDB_COMMANDS = {"display mac-address", "show mac address-table", "show mac-address-table"}


def learnings(output: CliOutput):
    if output.command == "display mac-address" and "Port/Nickname" in output.text:
        for row, ref in records(output, "hp_comware_display_mac-address"):
            if row["STATE"].lower() == "learned":
                yield Learning(
                    output.device,
                    int(row["VLAN_ID"]),
                    mac_address(row["MAC_ADDRESS"]),
                    port(row["INTERFACE"]),
                    ref,
                )
    elif output.command in FDB_COMMANDS:
        count = 0
        firewall = False
        for line, ref in output.lines():
            if line.split() == "MAC Address VLAN ID Left Time(s) Port Type".split():
                firewall = True
                continue
            fields = line.removeprefix("*").split()
            if len(fields) < 4:
                continue
            if firewall and len(fields) == 5 and fields[4].lower() in {"static", "dynamic"}:
                count += 1
                if fields[4].lower() == "static":
                    continue
                value, vid, _, interface, _ = fields
            elif fields[3].lower() in {"static", "dynamic", "learned"}:
                count += 1
                if fields[3].lower() == "static":
                    continue
                value, vid, interface = fields[:3]
                vid = vid.split("/")[0]
            elif fields[2].lower() == "dynamic":
                vid, value, interface = fields[0], fields[1], fields[-1]
            else:
                continue
            if vid.isdecimal() and 1 <= int(vid) <= 4094:
                yield Learning(output.device, int(vid), mac_address(value), port(interface), ref)
        total = re.search(r"Total items(?: displayed)?\s*[:=]\s*(\d+)", output.text)
        if output.command == "display mac-address" and total and count != int(total[1]):
            raise ValueError(f"Incomplete MAC table {output.observation_id}")
