---
skill_id: diagnostic.interface_address
version: 1.0.0
kind: diagnostic
summary: Real address, mask, connected route, VIP, and management address are distinct roles.
aliases:
  - interface ip
  - duplicate ip
  - connected prefix
keywords:
  - address
  - mask
  - connected
  - vip
  - duplicate
topics:
  - addressing
  - connected
  - vrrp
related_capabilities: []
references:
  - interface-cli
  - ip-interface-cli
---

# Interface Address Semantics

A real interface address, its mask, the resulting connected prefix, a virtual
IP, and a management address are different roles. An address observed in one
role does not establish the others.

The mask determines which destinations are treated as on-link. Two interfaces
that share a network number with different masks do not share the same
connected set. That difference can change expected neighbors, directed
broadcasts, and whether a peer is considered local.

Duplicate real addresses on a shared segment are a conflict candidate. The
observation does not by itself prove that the duplicate caused the current
symptom, nor which participant is defective. A VIP may be configured on
several participants; that is not a duplicate real address.

A routed VLAN interface that is Up reports local Layer-3 operational state.
It does not establish that the VLAN broadcast domain is complete or that
peers received traffic. A management address is not the flow gateway unless
evidence assigns it that role. Load `diagnostic.object_identity` for naming
and `diagnostic.vrrp` for virtual-IP ownership.
