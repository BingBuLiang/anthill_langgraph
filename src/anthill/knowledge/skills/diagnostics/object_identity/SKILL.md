---
skill_id: diagnostic.object_identity
version: 1.0.0
kind: diagnostic
summary: VLAN, SVI, port, aggregate, VRID, VRF, and STP instance are distinct identities.
aliases:
  - object identity
  - vlanif
  - vrid
  - vrf
keywords:
  - vlan
  - vlanif
  - svi
  - eth-trunk
  - vrid
  - vrf
  - instance
topics:
  - identity
  - vlan
  - vrf
related_capabilities: []
references: []
---

# Object Identity

A VLAN identifier, a routed VLAN interface (Vlanif/SVI), a physical port, an
aggregate, a VRRP VRID, a VRF or VPN-instance, an STP instance, and a
management address occupy different namespaces. The same number in two
namespaces is not a binding.

A VLAN ID is a broadcast domain identifier on a device. A VLAN interface is a Layer-3
interface that may be associated with that VLAN by configuration, not by
numeric resemblance. A VRID identifies a redundancy group on a shared segment. An
MSTP instance is a spanning-tree forwarding context. A VRF is a routing
table. A management IP is an address used to reach the device, not the flow
gateway unless evidence shows that role.

Compare the relevant property on each involved object before judging equality
or conflict. Do not treat a hostname, interface short name, or display column
as another object's identity without a stated relation. Load
`diagnostic.interface_address` for address roles and `diagnostic.stp` for
VLAN-to-instance mapping.
