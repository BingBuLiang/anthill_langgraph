---
skill_id: diagnostic.routing.routing-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Routing observation command examples and interpretation.
---

# Routing: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| IPv4 RIB | `display ip routing-table` | `show ip route` | `display ip routing-table` |
| VRF inventory | `display ip vpn-instance` | `show ip vrf` | `display ip vpn-instance` |
| Per-VRF RIB | `display ip routing-table vpn-instance <vpn_name>` | `show ip route vrf <vpn_name>` | `display ip routing-table vpn-instance <vpn_name>` |
| IPv6 RIB | `display ipv6 routing-table` | `show ipv6 route` | `display ipv6 routing-table` |

Match AF, VRF, destination and covering prefix. A default route can cover a destination with no more-specific entry. An RIB entry does not prove a FIB hit or packet delivery.

Source: repository `skills/l3_route/SKILL.md`, original command mapping; execution examples intentionally excluded.
