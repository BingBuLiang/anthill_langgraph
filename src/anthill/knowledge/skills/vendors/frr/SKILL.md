---
skill_id: vendor.frr
version: 1.2.0
kind: vendor
summary: FRRouting vtysh observation conventions, daemon views, and command meaning.
applicability:
  vendor: frrouting
  os_family: frr
  os_versions:
    - 8.4
    - 8.4_git
topics:
  - frr
  - vtysh
  - ospf
  - bgp
  - routing
  - interface
related_capabilities: []
references:
  - ospf
---

# FRRouting Observation Semantics

Use `read_cli` with a permitted FRRouting command. Use `list_commands` when available.

Most `show ... json` commands return JSON. Empty output or a `% ...` banner is
an execution or parser result, not proof that an object is absent. When
`platform_version` is unknown, treat version-specific keys as unverified until
they appear in actual output.

Daemon configuration slices (`show running-config ospfd`, `bgpd`, `zebra`) are
narrower than a full running-config.

Load the `ospf` reference for FRR OSPF command and field meanings. Skill text
never grants extra CLI permission.

Check the requested VRF and address family in the raw output. FRR 8.4's bounded prefix query can also collect more-specific
routes, which do not establish exact entry presence. Covering routes and
longest-prefix matches answer other questions. Loc-RIB absence alone gives
no verdict about the IP RIB, forwarding, reachability, or policy causation.
