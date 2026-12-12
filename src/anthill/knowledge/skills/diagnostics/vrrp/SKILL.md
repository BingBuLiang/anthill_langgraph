---
skill_id: diagnostic.vrrp
version: 1.3.0
kind: diagnostic
summary: VRRP roles, address ownership, and advertisement semantics.
applicability:
  protocols:
    - vrrp
topics:
  - vrrp
  - dual-master
related_capabilities: []
references:
  - vrrp-cli
---

# VRRP Mechanism Semantics

VRRP elects a Master for a VRID on a shared L2 segment. The Master owns the
virtual IP and answers for it. Each participant also has its own real interface
address. Those three identities are distinct: real interface address, virtual IP,
and the Master IP reported in advertisements.

Priority, preemption, authentication, and advertisement reception determine role
transitions. Two Masters for the same VRID means each participant currently
believes it is Master. That observation does not, by itself, identify the
defective object. Role decisions depend on each participant's local state and
the advertisements it receives.

Local VLAN membership or an Up VLAN interface only supports local preconditions
for advertisement exchange. When testing delivery as an explanation, identify
the relevant forwarding path and seek observations that distinguish an
advertisement failing to arrive from a received advertisement being rejected.

Compare the relevant property on each involved participant before judging
equality or conflict. Load `diagnostic.object_identity` for VRID versus VLAN
versus Vlanif, `diagnostic.interface_address` for duplicate real addresses,
`diagnostic.arp_nd` for who answers the VIP, and `diagnostic.scope_and_time`
when the two Masters were sampled separately.
