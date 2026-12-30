"""Only request exact catalog entries consumed by the expansion parsers."""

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


def missing_commands(catalog, attempted):
    return [cmd for cmd in COMMANDS if cmd in catalog and cmd not in attempted]
