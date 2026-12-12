---
skill_id: diagnostic.interface_address.ip-interface-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Ip Interface observation command examples and interpretation.
---

# Ip Interface: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| IPv4 interface view | `display ip interface brief` | `show ip interface brief` | `display ip interface brief` |
| IPv6 interface view | `display ipv6 interface [<interface_id>]` | `show ipv6 interface [<interface_id>]` | `display ipv6 interface [<interface_id>]` |

Match interface, address family and routing instance. An address and operational Up state are separate from end-to-end reachability.

Source: repository `skills/l3_route/SKILL.md`, original command mapping; execution examples intentionally excluded.
