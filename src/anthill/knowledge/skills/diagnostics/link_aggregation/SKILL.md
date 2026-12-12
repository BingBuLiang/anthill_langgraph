---
skill_id: diagnostic.link_aggregation
version: 1.0.0
kind: diagnostic
summary: Aggregate operational state, member selection, and peer selection are distinct.
aliases:
  - eth-trunk
  - lacp
  - port-channel
keywords:
  - eth-trunk
  - lacp
  - aggregation
  - member
  - selected
topics:
  - aggregation
  - lacp
  - switching
related_capabilities: []
references:
  - aggregation-cli
---

# Link Aggregation Semantics

An aggregate (Eth-Trunk, port-channel, bond) is a distinct object from each
member. Aggregate Up reports the bundle's local operational state. It does not
establish that a particular member is selected, that the peer selected the
same member, or that a given VLAN forwards on that member.

LACP actor and partner state, selected versus unselected, and individual
fallback are different measurements. Local selected does not establish partner
selected. A down or blocked member can coexist with a usable aggregate or
with another eligible path.

Load-share or hash behavior can send a flow onto one member. A member-specific
drop is not proof that the aggregate is down, and aggregate Up is not proof
that every member carries the flow.

VLAN membership may be configured on the aggregate, on members, or on both.
Treat those as separate attachments. Load `diagnostic.l2_adjacency` for VLAN
encapsulation and `diagnostic.stp` for the instance state of the aggregate or
member under investigation.
