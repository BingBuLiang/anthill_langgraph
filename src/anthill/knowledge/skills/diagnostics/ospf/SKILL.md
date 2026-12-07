---
skill_id: diagnostic.ospf
version: 1.2.0
kind: diagnostic
summary: OSPF adjacency, LSDB, and route-installation mechanism knowledge.
applicability:
  protocols:
    - ospf
topics:
  - ospf
  - adjacency
  - mtu
  - area
  - authentication
  - timers
related_capabilities: []
references:
  - adjacency
---

# OSPF Mechanism Knowledge

OSPF neighbors progress through discovery (`Init`), bidirectional Hello (`2-Way`),
database negotiation (`ExStart`/`Exchange`), and synchronization (`Full`). Each
state records a different condition. An empty neighbor table or a failed command
does not prove that the remote peer is down.

Adjacency formation depends on matching area, network type, Hello/Dead timers,
authentication, and compatible MTU, plus a working control-plane path for OSPF
packets. `Broadcast` and `Point-to-Point` network types have different DR/BDR
expectations. `passive-interface` prevents neighbor formation on that interface.

A `Full` adjacency means the LSDB conversation completed. It does not mean a
particular prefix is installed in the RIB. Route installation still depends on
LSA type, area type, filtering, and administrative distance.

Raw observations support candidate interpretations. Without a matching
registered analysis tool, retain uncertainty rather than treating modeled OSPF
behavior as proven operation. Load section `adjacency` for neighbor-state
meanings.
