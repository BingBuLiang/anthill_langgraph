---
skill_id: diagnostic.l2_adjacency
version: 1.0.0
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

VLAN membership, trunk encapsulation, and access/trunk mode describe which
broadcast domains an interface belongs to. Two devices can be LLDP neighbors
and still fail to forward in the relevant VLAN. Conversely, forwarding can exist
without an LLDP adjacency.

An observed relationship does not by itself establish another relationship,
operational behavior, or causal contribution. Use L2 observations for the
question they answer, and obtain L3 or service-path evidence when the fault is
about forwarding or reachability.
