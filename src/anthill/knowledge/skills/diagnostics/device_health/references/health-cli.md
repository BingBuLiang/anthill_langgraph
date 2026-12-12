---
skill_id: diagnostic.device_health.health-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Health observation command examples and interpretation.
---

# Health: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Log buffer | `display logbuffer` | `show logging` | `display logbuffer` |
| Alarms | `display alarm active` | `show facility-alarm status` | `display alarm active` |
| Memory | `display memory-usage` | `show processes memory` | `display memory` |

Logs, current alarms, and instantaneous resource measurements are distinct; correlate time and object before linking them to an incident.

Source: repository `skills/infra_maintenance/SKILL.md`, original command mapping; execution examples intentionally excluded.
