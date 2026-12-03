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
related_capabilities:
  - READ_BGP_PEER_STATUS
  - READ_BGP_PEER
  - READ_BGP_ROUTE
  - READ_IP_ROUTE
  - READ_DEVICE_CONFIG
references:
  - ospf
---

# FRRouting Observation Semantics

FRRouting is typically observed through `vtysh -c "<command>"`. Structured
capabilities (`READ_BGP_PEER_STATUS`, `READ_BGP_ROUTE`, `READ_IP_ROUTE`, and
related reads) return normalized views when they apply. Protocols without a
registered capability are observed through authorized `read_cli`.

Most `show ... json` commands return JSON. Empty output or a `% ...` banner is
an execution or parser result, not proof that an object is absent. When
`platform_version` is unknown, treat version-specific keys as unverified until
they appear in actual output.

Daemon configuration slices (`show running-config ospfd`, `bgpd`, `zebra`) are
narrower than a full running-config. A capability result and a raw CLI dump of
the same object are not automatically equivalent.

Load the `ospf` reference for FRR OSPF command and field meanings. Skill text
never grants extra CLI permission.

Use structured `READ_BGP_ROUTE` for an exact BGP prefix when available. Its
Loc-RIB projection describes exact entry presence in the named VRF and
address family. FRR 8.4's bounded prefix query can also collect more-specific
routes, which do not establish exact entry presence. Covering routes and
longest-prefix matches answer other questions. Loc-RIB absence alone gives
no verdict about the IP RIB, forwarding, reachability, or policy causation.
