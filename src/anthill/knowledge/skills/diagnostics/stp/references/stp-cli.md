---
skill_id: diagnostic.stp.stp-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Stp observation command examples and interpretation.
---

# Stp: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| STP summary | `display stp brief` | `show spanning-tree brief` | `display stp brief` |
| STP interface | `display stp interface brief` | `show spanning-tree interface <interface_id>` | `display stp interface brief` |

Interpret forwarding and discarding within the relevant STP instance and port; local state does not prove the remote state.

Source: repository `skills/l2_link/SKILL.md`, original command mapping; execution examples intentionally excluded.
