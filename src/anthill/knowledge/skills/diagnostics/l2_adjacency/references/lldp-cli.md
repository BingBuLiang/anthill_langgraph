---
skill_id: diagnostic.l2_adjacency.lldp-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Lldp observation command examples and interpretation.
---

# Lldp: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Neighbor summary | `display lldp neighbor brief` | `show lldp neighbors` | `display lldp neighbor-list` |

Compare local port, chassis identity and advertised remote port. A one-sided neighbor report is not proof of flow traversal.

Source: repository `skills/infra_maintenance/SKILL.md`, original command mapping; execution examples intentionally excluded.
