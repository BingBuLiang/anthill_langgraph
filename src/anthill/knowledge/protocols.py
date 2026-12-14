"""Task vocabulary shared by interpretation and capability declaration checks."""

import re
from collections.abc import Iterable

_KEYWORDS = {
    "bgp": (
        "bgp",
        "ebgp",
        "ibgp",
        "route-advertisement",
        "export-policy",
        "import-policy",
        "route-selection",
        "loc-rib",
        "adj-rib",
    ),
    "ospf": ("ospf",),
    "vrrp": ("vrrp", "dual-master", "dual master", "virtual router", "双主"),
    "vlan": ("vlan", "vlanif", "trunk"),
    "l2": ("stp", "lacp", "eth-trunk", "port-channel", "链路聚合"),
    "mpls": ("mpls", "ldp", "vpnv4"),
    "nat": ("nat", "地址转换"),
    "acl": ("acl", "访问控制"),
    "routing-policy": ("route-policy", "route-map", "路由策略"),
    "forwarding": ("forwarding", "fib", "转发表"),
    "tcp-ip": (),
}
_ACRONYMS = frozenset(
    [
        "ACL",
        "ARP",
        "AS",
        "BFD",
        "BGP",
        "DHCP",
        "DNS",
        "HTTP",
        "HTTPS",
        "IP",
        "IPV4",
        "IPV6",
        "ISIS",
        "LACP",
        "LAN",
        "LLDP",
        "MPLS",
        "NAT",
        "OS",
        "OSPF",
        "QOS",
        "RSTP",
        "SNMP",
        "SSH",
        "STP",
        "TCP",
        "UDP",
        "VLAN",
        "VM",
        "VRRP",
        "VXLAN",
        "WAN",
    ]
)


def protocol_knowledge_for_text(text: str) -> frozenset[str]:
    """Match independent tokens, allowing digits in e.g. Vlanif120."""
    folded = text.casefold()
    return frozenset(
        domain
        for domain, words in _KEYWORDS.items()
        if any(re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", folded) for word in words)
    )


def protocol_acronyms() -> frozenset[str]:
    return _ACRONYMS


def validate_protocol_vocabulary(domains: Iterable[str]) -> tuple[str, ...]:
    normalized = {domain.strip().casefold() for domain in domains if domain.strip()}
    return tuple(sorted(normalized.difference(_KEYWORDS)))
