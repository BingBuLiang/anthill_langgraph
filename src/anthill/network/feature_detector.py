"""Positive configuration hints only. A miss says nothing about absence."""

import re

_PATTERNS = {
    "INTERFACE": r"interface +\S+",
    "VLAN": r"vlan +(?:batch +)?\d+|"
            r"(?:dot1q +termination +vid|vlan-type +dot1q) +\d+|"
            r"(?:port +(?:default|trunk +allow-pass)|"
            r"switchport +(?:access|trunk +allowed)) +vlan +\S+",
    "VLANIF": r"interface +vlan(?:if)? *\d+",
    "STP": r"(?:stp|spanning-tree) +\S+",
    "ETH_TRUNK": r"interface +(?:eth-trunk|port-channel) *\d+|(?:eth-trunk|channel-group) +\d+",
    "STATIC_ROUTE": r"(?:ip|ipv6) +(?:route-static|route) +\S+",
    "OSPF": r"(?:router +)?ospf +(?:\d+|enable)|ip +ospf +\S+",
    "BGP": r"(?:router +)?bgp +\d+(?:\.\d+)?",
    "ISIS": r"(?:router +)?isis(?: +(?:\d+|enable)|$)|router +isis +\S+|ip +router +isis",
    "RIP": r"(?:router +)?rip(?: +\d+|$)",
    "ACL": r"(?:acl|(?:(?:ip|ipv6) +)?access-list|ip +access-group) +\S+",
    "NAT": r"nat +(?:outbound|server|address-group|static)|ip +nat +(?:inside|outside|pool)",
    "SECURITY_POLICY": r"security-policy|zone-pair +security +\S+",
    "SECURITY_ZONE": r"firewall +zone +\S+|zone +security +\S+|security-zone +\S+",
    "ROUTE_POLICY": r"(?:route-policy|route-map) +\S+",
    "IP_PREFIX": r"(?:ip|ipv6) +(?:ip-prefix|ipv6-prefix|prefix-list) +\S+",
    "PBR": r"(?:policy-based-route|ip +policy +route-map|ip +policy-based-route) +\S+",
    "VRRP": r"vrrp +(?:vrid +)?\d+",
    "HRP": r"hrp +\S+",
    "GRE": r"tunnel(?:-protocol| +mode) +gre|gre +key +\S+",
    "IPSEC": r"(?:crypto +)?ipsec +\S+|tunnel +protection +ipsec +profile +\S+",
    "MPLS": r"mpls(?: +\S+)?",
    "VRF": r"ip +(?:vpn-instance|binding +vpn-instance|vrf(?: +forwarding)?) +\S+|"
           r"vrf +(?:definition|forwarding|context|member) +\S+",
    "VXLAN": r"vxlan +(?:vni +\d+|anycast-gateway +enable)",
    "EVPN": r"evpn$|evpn-overlay +enable|(?:l2vpn-family|advertise +l2vpn) +evpn",
    "QOS": r"(?:qos|traffic-policy|traffic +(?:classifier|behavior|policy)|"
           r"class-map|policy-map|service-policy) +\S+",
    "DHCP": r"(?:ip +)?dhcp +\S+|ip +address +dhcp",
    "DNS": r"dns +\S+|ip +(?:dns|name-server|domain-lookup)",
    "IPV6": r"ipv6",
    "OSPFV3": r"(?:router +)?(?:ospfv3|ospf6) +\S+|router +ospf6|ipv6 +(?:router +)?ospf +\S+",
}
_COMMANDS = {
    name: re.compile(rf"(?:{pattern})(?= |$)", re.I) for name, pattern in _PATTERNS.items()
}


def detect_features(configuration: str) -> frozenset[str]:
    """Match command starts, ignoring descriptions, comments and negated commands."""
    found = set()
    for raw in configuration.splitlines():
        line = raw.strip().replace("\t", " ")
        if not line or line.startswith(("#", "!", "//")):
            continue
        for name, command in _COMMANDS.items():
            if name not in found and command.match(line):
                found.add(name)
    return frozenset(found)
