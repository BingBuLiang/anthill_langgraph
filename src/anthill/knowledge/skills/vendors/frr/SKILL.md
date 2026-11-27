---
skill_id: vendor.frr
version: 1.0.0
kind: vendor
summary: FRRouting (FRR) vtysh read-only CLI conventions, daemon views, and available protocol references.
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

# FRRouting (FRR) Vendor Observation Guide

## Platform Scope and Boundaries

- **Target OS**: FRRouting (`frr`), typically executed via `vtysh -c "<command>"` inside Containerlab.
- **Version Note**: When `platform_version` is unknown (`None`), treat version-specific JSON keys as unverified until observed in actual `read_cli` output.
- **Structured Shortcuts**: For BGP and IP RIB verification, prefer `read_network` with registered capabilities (`READ_BGP_PEER_STATUS`, `READ_BGP_ROUTE`, `READ_IP_ROUTE`) when deterministic verification is needed.
- **Unregistered Protocols**: For OSPF and other protocols without registered business capabilities, use `read_cli` within the reviewed `CommandSafetyPolicy` grammar.

## General Output Conventions

- Most FRR `show ... json` commands return structured JSON, but empty output or `% ...` error banners are **not** negative existence proofs.
- Daemon-specific config slices (`show running-config ospfd`, `show running-config bgpd`, `show running-config zebra`) are permitted; full `show running-config` is restricted.
- Load the `ospf` reference (`load_skill(skill_id="vendor.frr", section="ospf")`) for FRR OSPF commands and field meanings.
