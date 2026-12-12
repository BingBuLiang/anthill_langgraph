---
skill_id: diagnostic.srv6.srv6-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Srv6 observation command examples and interpretation.
---

# Srv6: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| Policy status | `display srv6-te policy status` | `show segment-routing srv6 policy` | `display segment-routing ipv6 te policy` |
| Policy detail | `display srv6-te policy` | `show segment-routing srv6 policy` | `display segment-routing ipv6 te policy` |
| Local End SID | `display segment-routing ipv6 local-sid end forwarding` | `show segment-routing srv6 sid` | `display segment-routing ipv6 local-sid` |
| Local End.X SID | `display segment-routing ipv6 local-sid end-x forwarding` | `show segment-routing srv6 sid` | `display segment-routing ipv6 local-sid` |

Vendor outputs differ: policy views and local SID forwarding views are not interchangeable. Identical commands listed for multiple intents do not imply they expose distinct fields.

Source: repository `skills/adv_tunnel/SKILL.md`, original command mapping; execution examples intentionally excluded.
