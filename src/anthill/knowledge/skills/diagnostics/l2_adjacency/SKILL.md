---
skill_id: diagnostic.l2_adjacency
version: 1.1.0
kind: diagnostic
summary: LLDP, VLAN, and L2 adjacency semantics and their evidentiary limits.
topics:
  - lldp
  - vlan
  - adjacency
  - switching
references: []
---

# Layer-2 Relationship Semantics

LLDP reports a discovered neighbor advertisement on an interface. That
observation establishes that an LLDP frame was received and parsed. It does not
establish a forwarding path, VLAN membership, STP state, or that user traffic
traverses the same link.

VLAN membership, tagging, and access/trunk mode describe local membership and
encapsulation. Huawei VRP `display vlan` can show which interfaces carry a VLAN
and may report local port status. A logical interface marked Up is evidence of
its local operational state. End-to-end forwarding also depends on the path
actually connecting the peers, compatible VLAN handling along it, and whether
the relevant links and forwarding instances are usable.

Read PHY and Protocol as separate fields in `display interface brief` and
interpret modifiers using that output's legend or the platform's command
reference. For example, where the legend identifies `(sd)` as STP instance
discarding, `up(sd)` reports an up link with a discarding instance. Identify
the instance carrying the VLAN before using that flag to reason about it.
`down` and administrative or other down modifiers report distinct local
conditions. Check Eth-Trunk state, its selected members, and the STP forwarding
state for the relevant VLAN or instance as applicable. A blocked or down member
can coexist with an available aggregate or another eligible path.

When protocol delivery is at issue, select authorized observations that
distinguish membership, aggregate or link state, path identity, forwarding
state, and actual peer reception. Peer-specific packet, counter, log, or
equivalent behavioral evidence can narrow the remaining uncertainty when
available and applicable. Keep unobserved path segments or protocol behavior
explicit in the judgment.
