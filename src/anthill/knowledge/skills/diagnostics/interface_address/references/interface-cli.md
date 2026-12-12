---
skill_id: diagnostic.interface_address.interface-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Interface observation command examples and interpretation.
---

# Interface: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Interface summary | `display interface brief` | `show ip int brief` | `display interface brief` |
| Interface description | `display interface description` | `show interface description` | `display interface description` |

An interface description is operator-supplied, not neighbor verification. Cisco IP interface brief is an L3 summary, not the exact equivalent of all Huawei or H3C interface fields; use the output legend and scope.

Source: repository `skills/l2_link/SKILL.md`, original command mapping; execution examples intentionally excluded.
