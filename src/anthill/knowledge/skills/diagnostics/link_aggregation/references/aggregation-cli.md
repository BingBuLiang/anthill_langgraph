---
skill_id: diagnostic.link_aggregation.aggregation-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Aggregation observation command examples and interpretation.
---

# Aggregation: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Aggregation | `display eth-trunk` | `show etherchannel summary` | `display link-aggregation summary` |

Identify the logical bundle, selected members and reported state independently. Membership is not delivery for a particular flow.

Source: repository `skills/l2_link/SKILL.md`, original command mapping; execution examples intentionally excluded.
