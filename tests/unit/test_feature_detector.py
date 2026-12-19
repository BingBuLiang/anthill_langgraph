"""Positive command prefixes, independent of configuration completeness."""

import pytest

from anthill.network.feature_detector import detect_features


@pytest.mark.parametrize(("fragment", "features"), [
    (" interface Vlanif20\r\n vlan batch 20 30\n stp enable\ninterface Eth-Trunk1",
     "INTERFACE VLAN VLANIF STP ETH_TRUNK"),
    ("interface Port-channel2\nswitchport access vlan 30\nspanning-tree mode rapid-pvst",
     "INTERFACE ETH_TRUNK VLAN STP"),
    ("ip route-static 10.0.0.0 8 1.1.1.1\nospf 1\nbgp 65001\nisis 1\nrip 1",
     "STATIC_ROUTE OSPF BGP ISIS RIP"),
    ("ip route 0.0.0.0 0.0.0.0 192.0.2.1\nrouter OSPF 3\n"
     "router bgp 1.2\nrouter isis WAN\nrouter rip",
     "STATIC_ROUTE OSPF BGP ISIS RIP"),
    ("acl number 2000\nnat outbound 2000\nsecurity-policy\nfirewall zone trust",
     "ACL NAT SECURITY_POLICY SECURITY_ZONE"),
    ("ip access-list extended WAN\nip nat inside\nzone security LAN\nzone-pair security OUT",
     "ACL NAT SECURITY_ZONE SECURITY_POLICY"),
    ("route-policy A permit node 10\nip ip-prefix A index 5 permit 10.0.0.0 8\n"
     "policy-based-route P",
     "ROUTE_POLICY IP_PREFIX PBR"),
    ("route-map X permit 10\nip prefix-list L permit 0.0.0.0/0\nip policy route-map X",
     "ROUTE_POLICY IP_PREFIX PBR"),
    ("vrrp vrid 2 virtual-ip 1.1.1.1\nhrp enable\n"
     "tunnel-protocol gre\nipsec policy P\nmpls\nip vpn-instance V",
     "VRRP HRP GRE IPSEC MPLS VRF"),
    ("traffic-policy WAN inbound\ndhcp enable\ndns resolve\nipv6 enable\nospfv3 1",
     "QOS DHCP DNS IPV6 OSPFV3"),
    ("service-policy input WAN\nip dhcp pool LAN\nip name-server 1.1.1.1\nipv6 router ospf 1",
     "QOS DHCP DNS IPV6 OSPFV3"),
    (" NAT\tOUTBOUND 2000\nnat server global 1.1.1.1", "NAT"),
    (" IPv6\r\n#", "IPV6"),
    ("dot1q termination vid 100", "VLAN"),
    ("vlan-type dot1q 20", "VLAN"),
    ("vrf context management", "VRF"),
    (" vrf\tmember management", "VRF"),
    ("vxlan vni 10010 split-group sg1", "VXLAN"),
    ("vxlan anycast-gateway enable", "VXLAN"),
    ("evpn", "EVPN"),
    ("evpn-overlay enable", "EVPN"),
    ("l2vpn-family evpn", "EVPN"),
    ("advertise l2vpn evpn", "EVPN"),
    ("bridge-domain 10\n vxlan vni 10010\n evpn\n VXLAN\tVNI 10010", "VXLAN EVPN"),
    ("undo ipv6\nno vrf member management\nundo dot1q termination vid 10\n"
     "no vxlan vni 10\nundo evpn-overlay enable\n# evpn\n! ipv6\n"
     "description vxlan vni 10\n// vlan-type dot1q 10\nvrf-name evpn", ""),
    ("ipv6-prefix\nvrf member\nvrf context\nvlan-type dot1q\ndot1q termination vid 10x\n"
     "vxlan vni\nvxlan vni 10x\nvxlan anycast-gateway disable\nevpn-overlay disable\n"
     "evpn-test\nevpn example\nl2vpn-family evpn-test\nadvertise l2vpn", ""),
    ("", ""),
    ("! ospf 1\n# acl 2000\n// nat outbound 1\n"
     " description router bgp 1\nundo ospf 1\nNO ip nat inside", ""),
    ("unknown\n<R>display current-configuration\n"
     "Error: ospf 1\nospf\n1\nip route-map A\n[truncated]", ""),
])
def test_commands(fragment, features):
    result = detect_features(fragment)
    assert isinstance(result, frozenset)
    assert result == frozenset(features.split())
