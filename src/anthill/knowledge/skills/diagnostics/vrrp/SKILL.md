---
skill_id: diagnostic.vrrp
version: 1.2.0
kind: diagnostic
summary: VRRP roles, address ownership, and advertisement semantics.
applicability:
  protocols:
    - vrrp
topics:
  - vrrp
  - dual-master
references: []
---

# VRRP Mechanism Semantics

VRRP elects a Master for a VRID on a shared L2 segment. The Master owns the
virtual IP and answers for it. Each participant also has its own real interface
address. Those three identities are distinct: real interface address, virtual IP,
and the Master IP reported in advertisements.

Priority, preemption, authentication, and advertisement reception determine role
transitions. Establish VLAN membership and tagging, operational path state, and
advertisement arrival and handling as separate conditions. Local membership or
an Up VLAN interface only supports local preconditions. When testing delivery
as an explanation, identify the relevant forwarding path and seek observations
that distinguish an advertisement failing to arrive from a received
advertisement being rejected. If the available evidence establishes only local
conditions, report the remaining delivery or handling uncertainty.

Two Masters for the same VRID means each participant currently believes it is
Master. That observation does not, by itself, identify the defective object.
Role decisions depend on each participant's local state and the advertisements
it receives.

Compare the relevant property on each involved participant before judging
equality or conflict. Skill knowledge explains the protocol; it does not
substitute for current-case evidence.
