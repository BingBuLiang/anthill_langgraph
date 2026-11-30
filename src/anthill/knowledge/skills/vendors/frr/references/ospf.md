---
skill_id: vendor.frr.ospf.ref
version: 1.1.0
kind: vendor
summary: FRRouting OSPF command and JSON field meanings.
applicability:
  vendor: frrouting
  os_family: frr
  os_versions:
    - 8.4
    - 8.4_git
topics:
  - frr
  - ospf
  - neighbor
  - interface
---

# FRRouting OSPF Observation Fields

Neighbor table (`show ip ospf neighbor json`, `detail`, or a specific neighbor):
`neighbors.<peer_id>[].nbrState` records the sampled adjacency role
(`Full/DR`, `ExStart/-`, `Init/DROther`, `2-Way/DROther`). `ifaceName`,
`deadTimeMsecs`, and `stateChangeCounter` describe that neighbor view.

Interface view (`show ip ospf interface json`): `ospfEnabled`, `state`, `area`,
`networkType`, `helloInterval`, `deadInterval`, `ipAddress`, and MTU-related
fields describe the local OSPF interface. They do not by themselves describe
the peer.

Process and LSDB views (`show ip ospf json`, `show ip ospf database ... json`,
`show ip ospf route json`) describe router ID, areas, LSAs, and OSPF routes.

If `ospfd` is not running, vtysh may return `ospfd is not running` or
`% OSPF instance not found`. That is daemon or execution state, not proof of a
peer configuration defect. Raw `read_cli` output is unparsed until inspected.
