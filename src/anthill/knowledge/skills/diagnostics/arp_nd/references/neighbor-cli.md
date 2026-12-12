---
skill_id: diagnostic.arp_nd.neighbor-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Neighbor observation command examples and interpretation.
---

# Neighbor: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| IPv4 ARP | `display arp` | `show ip arp` | `display arp all` |
| IPv6 neighbor cache | `display ipv6 neighbors` | `show ipv6 neighbors` | `display ipv6 neighbor` |

A cache entry identifies the local reported address-to-link-layer mapping in a scope and time, not the remote owner's identity or a complete forwarding path.

Source: repository `skills/l3_route/SKILL.md`, original command mapping; execution examples intentionally excluded.
