---
skill_id: diagnostic.bfd.bfd-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Bfd observation command examples and interpretation.
---

# Bfd: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| BFD sessions | `display bfd session all` | `show bfd neighbors` | `display bfd session all` |

Reported session liveness is scoped by peer, session type and observation time.

Source: repository `skills/adv_tunnel/SKILL.md`, original command mapping; execution examples intentionally excluded.
