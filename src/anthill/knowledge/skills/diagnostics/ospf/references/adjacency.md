---
skill_id: diagnostic.ospf.adjacency.ref
version: 1.3.0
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

- **Down / no neighbors**: The empty table records local visibility, not remote
  daemon health.
- **Init**: A Hello has been received, but bidirectional communication has not
  yet been established.
- **2-Way**: Bidirectional Hello exists. On broadcast segments this is normal
  between DROthers. On a point-to-point link it is incomplete adjacency.
- **ExStart / Exchange**: Neighbors are negotiating or exchanging database
  descriptions. Interface MTU, advertised DBD MTU, and whether the receiver
  checks MTU are different measurements.
- **Loading / Full**: In Loading, requested database information is still being
  received; Full indicates synchronization completed. A Full adjacency does
  not establish that a particular route is installed.

A sampled neighbor state is valid for its time and scope. Distinguish
configuration mismatch from transport or daemon failure. A local condition does
not establish the peer's corresponding condition. Load
`diagnostic.scope_and_time` when only one side is visible.
