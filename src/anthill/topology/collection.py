"""Only request exact catalog entries consumed by the expansion parsers."""

import re

BASIS = (
    "display lldp neighbor brief",
    "show lldp neighbors",
    "display current-configuration",
    "show running-config",
    "ip addr",
    "display ip interface brief",
    "show ip interface brief",
    "display ip routing-table",
    "show ip route",
    "ip route",
)
STATE = (
    "display stp brief",
    "display arp",
    "display arp all",
    "show ip arp",
    "ip neigh show dev eth0",
    "display mac-address",
    "show mac address-table",
    "display vrrp verbose",
    "display ospf peer",
    "show ip ospf neighbor",
    "show ip ospf neighbors",
)
COMMANDS = BASIS + STATE


def vpn_instance(command):
    match = re.fullmatch(r"display ip routing-table vpn-instance ([A-Za-z0-9_-]+)", command)
    if match and match[1].lower() not in {"default", "_public_", "all"}:
        return match[1]
    return None


def topology_command(command):
    return command in COMMANDS or vpn_instance(command) is not None


def missing_commands(catalog, attempted):
    commands = [cmd for cmd in COMMANDS if cmd in catalog and cmd not in attempted]
    return commands + sorted(cmd for cmd in catalog if vpn_instance(cmd) and cmd not in attempted)
