---
skill_id: diagnostic.stp
version: 1.0.0
kind: diagnostic
summary: STP/RSTP/MSTP port roles and forwarding states are per-instance local conditions.
aliases:
  - spanning tree
  - mstp
  - rstp
keywords:
  - stp
  - mstp
  - rstp
  - discarding
  - blocked
  - root
topics:
  - stp
  - mstp
  - switching
related_capabilities: []
references:
  - stp-cli
---

# Spanning-Tree State Semantics

A spanning-tree port role and forwarding state belong to one instance on one
port. Root, designated, alternate, and backup describe that instance's role.
Forwarding, learning, and discarding or blocking describe whether that
instance may forward on that port.

Blocking or discarding is a loop-protection outcome, not evidence that the
link is down. Forwarding on a port is not end-to-end Layer-2 delivery and does
not identify the VLAN path to a peer.

RSTP uses one instance. MSTP maps VLANs onto instances. That mapping is a
separate relation. A discarding flag on a port cannot be applied to a VLAN
until the instance that carries the VLAN is identified. PHY Up with a
discarding modifier reports an up link whose relevant instance is not
forwarding; confirm the modifier against that output's legend.

A root-bridge or regional-root claim is local to the reporting instance.
Conflicting roots are a candidate inconsistency, not by themselves the
defective object. Load `diagnostic.l2_adjacency` for VLAN membership and
`diagnostic.link_aggregation` when the port is an aggregate member.
