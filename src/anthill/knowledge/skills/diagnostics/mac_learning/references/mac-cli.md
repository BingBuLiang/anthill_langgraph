---
skill_id: diagnostic.mac_learning.mac-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Mac observation command examples and interpretation.
---

# Mac: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| MAC table | `display mac-address` | `show mac address-table` | `display mac-address` |

Match the forwarding instance, VLAN and port. A dynamic entry reflects a learning event, not authenticated device ownership or a complete path.

Source: repository `skills/l2_link/SKILL.md`, original command mapping; execution examples intentionally excluded.
