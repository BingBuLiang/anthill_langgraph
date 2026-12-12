---
skill_id: diagnostic.l2_adjacency
version: 1.2.0
kind: diagnostic
summary: LLDP, VLAN membership, and local L2 encapsulation semantics and their evidentiary limits.
topics:
  - lldp
  - vlan
  - adjacency
  - switching
related_capabilities: []
references:
  - lldp-cli
  - vlan-cli
---

# Layer-2 Relationship Semantics

LLDP reports a discovered neighbor advertisement on an interface. That
observation establishes that an LLDP frame was received and parsed. It does not
establish a forwarding path, VLAN membership, STP state, or that user traffic
traverses the same link.

VLAN membership, tagging, and access/trunk mode describe local membership and
encapsulation. A logical interface marked Up is evidence of its local
operational state. End-to-end forwarding also depends on the path actually
connecting the peers, compatible VLAN handling along it, and whether the
relevant links and forwarding instances are usable.

Read PHY and Protocol as separate fields in interface summaries and interpret
modifiers using that output's legend or the platform's command reference.
`down` and administrative or other down modifiers report distinct local
conditions.

Do not treat VLAN membership as aggregate member selection or as spanning-tree
forwarding. Load `diagnostic.link_aggregation` for bundle versus member state,
`diagnostic.stp` for instance forwarding or discarding, and
`diagnostic.mac_learning` for source-MAC table entries. Load
`diagnostic.object_identity` when VLAN, Vlanif, and port identifiers could be
confused, and `diagnostic.scope_and_time` when only one side is observed.
