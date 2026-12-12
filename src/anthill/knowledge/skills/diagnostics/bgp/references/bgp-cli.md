---
skill_id: diagnostic.bgp.bgp-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Bgp observation command examples and interpretation.
---

# Bgp: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| EVPN | `display bgp evpn all routing-table` | `show bgp l2vpn evpn` | `display bgp l2vpn evpn` |
| VPNv4 | `display bgp vpnv4 all routing-table` | `show bgp vpnv4 unicast all` | `display bgp vpnv4 all routing-table` |

A BGP table is scoped by address family and instance. It does not show VRF import, FIB installation or forwarding unless those are separately observed.

Source: repository `skills/l3_route/SKILL.md`, original command mapping; execution examples intentionally excluded.
