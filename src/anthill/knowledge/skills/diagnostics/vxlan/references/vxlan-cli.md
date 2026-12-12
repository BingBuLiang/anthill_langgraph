---
skill_id: diagnostic.vxlan.vxlan-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Vxlan observation command examples and interpretation.
---

# Vxlan: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Tunnel or VNI view | `display vxlan tunnel` | `show nve vni` | `display vxlan tunnel` |
| Additional VXLAN view | `display vxlan troubleshooting` | `show nve` | `display vxlan troubleshooting` |

Local VNIs, tunnel summaries and detailed views are not interchangeable and do not prove traffic delivery.

Source: repository `skills/adv_tunnel/SKILL.md`, original command mapping; execution examples intentionally excluded.
