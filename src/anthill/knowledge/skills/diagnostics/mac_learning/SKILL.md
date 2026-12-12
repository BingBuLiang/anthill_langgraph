---
skill_id: diagnostic.mac_learning
version: 1.0.0
kind: diagnostic
summary: A MAC table entry records a source frame seen on a VLAN and port.
aliases:
  - mac table
  - mac address table
  - fdb
keywords:
  - mac
  - fdb
  - learning
  - flapping
topics:
  - mac
  - switching
  - vlan
related_capabilities: []
references:
  - mac-cli
---

# MAC Learning Semantics

A dynamic MAC entry records that a frame with that source address was seen in
a VLAN on a port or aggregate, within the table's aging window. It does not
establish the sender's device identity, that the VLAN path to a named peer is
complete, or that subsequent unicast to that MAC will use the same port.

Static, blackhole, and multicast entries are different kinds of records from
dynamic learning. Presence of a MAC on one device does not establish presence
on the peer. Absence from a sampled table does not prove the host is down.

MAC move or flap shows the same address was learned on more than one port over
time. That observation is a conflict candidate. It does not by itself identify
the defective object, a loop, or a mis-attached VLAN.

Do not treat a learned MAC as LLDP identity or as ARP ownership. Load
`diagnostic.l2_adjacency` for neighbor advertisements and
`diagnostic.arp_nd` for IP-to-MAC bindings.
