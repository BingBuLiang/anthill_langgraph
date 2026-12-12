---
skill_id: diagnostic.l2_adjacency.vlan-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Vlan observation command examples and interpretation.
---

# Vlan: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| VLANs | `display vlan` | `show vlan brief` | `display vlan` |

Read the VLAN identity and tagging or member scope; VLAN existence does not establish per-link forwarding.

Source: repository `skills/l2_link/SKILL.md`, original command mapping; execution examples intentionally excluded.
