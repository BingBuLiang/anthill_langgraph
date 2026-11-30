---
skill_id: diagnostic.vrrp
version: 1.1.0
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
transitions. Local interface state or VLAN membership shows only that a device
could participate; it does not establish that advertisements were delivered to
the peer.

Two Masters for the same VRID means each participant currently believes it is
Master. That observation does not, by itself, identify the defective object.
Possible contributing conditions include mismatched group parameters, duplicate
or incorrect real addresses, advertisement loss, and independent local faults.

Compare the relevant property on each involved participant before judging
equality or conflict. Skill knowledge explains the protocol; it does not
substitute for current-case evidence.
