---
skill_id: diagnostic.configuration_observation.config-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Config observation command examples and interpretation.
---

# Config: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Running configuration | `display current-configuration` | `show running-config` | `display current-configuration` |

Running configuration captures active declared settings as presented by the device. A full or specifically bounded capture is needed for claims about absent declarations.

Source: repository `skills/infra_maintenance/SKILL.md`, original command mapping; execution examples intentionally excluded.
