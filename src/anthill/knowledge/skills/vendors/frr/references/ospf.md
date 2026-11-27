---
skill_id: vendor.frr.ospf.ref
version: 1.0.0
kind: vendor
summary: FRRouting OSPF CLI commands and JSON/text output field reference.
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

# FRRouting OSPF Command Reference

## Reviewed Read-Only OSPF Commands

1. **OSPF Neighbor Table**:
   - `show ip ospf neighbor json`
   - `show ip ospf neighbor detail json`
   - `show ip ospf neighbor <neighbor-id-or-ip> json`
   - **Key JSON fields**: `neighbors.<peer_id>[].nbrState` (e.g. `Full/DR`, `ExStart/-`, `Init/DROther`, `2-Way/DROther`), `ifaceName`, `deadTimeMsecs`, `stateChangeCounter`.

2. **OSPF Interface State**:
   - `show ip ospf interface json`
   - `show ip ospf interface <ifname> json`
   - **Key JSON fields**: `interfaces.<ifname>.ospfEnabled`, `state` (`DR`, `Backup`, `DROther`, `PointToPoint`), `area`, `networkType`, `helloInterval`, `deadInterval`, `ipAddress`, `mtuMismatchDetection` / interface MTU.

3. **OSPF Process Summary & LSDB**:
   - `show ip ospf json` (router ID, areas, ABR/ASBR flags)
   - `show ip ospf database [router|network|summary|asbr-summary|external] json`
   - `show ip ospf route json`

## Platform Caveats

- If `ospfd` is not running, `vtysh` returns `ospfd is not running` or `% OSPF instance not found`; this is a daemon/execution state, not proof that OSPF is misconfigured on the peer.
- Raw CLI outputs from `read_cli` are unparsed (`RAW_CLI_UNPARSED`) and must be inspected via `inspect_evidence` before citing `EvidenceSpan`.
