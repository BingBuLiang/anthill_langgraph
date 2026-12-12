---
skill_id: diagnostic.ospf.ospf-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Ospf observation command examples and interpretation.
---

# Ospf: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Neighbors | `display ospf peer` | `show ip ospf neighbor` | `display ospf peer` |
| OSPF-related routes | `display ospf routing` | `show ip route ospf` | `display ospf routing` |
| Link-state database | `display ospf lsdb` | `show ip ospf database` | `display ospf lsdb` |

Neighbor view, LSDB and OSPF routes answer different questions. Cisco's OSPF route filter displays selected RIB entries, not necessarily an OSPF process's full internal calculation.

Source: repository `skills/l3_route/SKILL.md`, original command mapping; execution examples intentionally excluded.
