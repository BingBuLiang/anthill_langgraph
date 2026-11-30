---
skill_id: diagnostic.ospf.adjacency.ref
version: 1.2.0
kind: diagnostic
summary: OSPF neighbor state meanings and what each state can and cannot establish.
applicability:
  protocols:
    - ospf
topics:
  - ospf
  - adjacency
  - exstart
  - init
  - mtu
---

# OSPF Neighbor-State Semantics

- **Down / no neighbors**: OSPF may be disabled, the interface may be passive,
  parameters may not match, or Hello may not be exchanged. The empty table
  records local visibility, not remote daemon health.
- **Init**: Hello has been received in one direction. Return-path, ACL, or
  multicast/unicast asymmetry can leave the neighbor here.
- **2-Way**: Bidirectional Hello exists. On broadcast segments this is normal
  between DROthers. On a point-to-point link it is incomplete adjacency.
- **ExStart / Exchange**: Neighbors are negotiating database description. MTU
  mismatch, duplicate router IDs, or DBD sequence failure can stall here.
  Interface MTU, advertised DBD MTU, and whether the receiver checks MTU are
  different measurements.
- **Loading / Full**: Database exchange completed. Missing RIB entries after
  `Full` point to LSA contents, area type, filtering, or preference, not to
  adjacency formation.

A sampled neighbor state is valid for its time and scope. Distinguish
configuration mismatch from transport or daemon failure. A local condition does
not establish the peer's corresponding condition.
