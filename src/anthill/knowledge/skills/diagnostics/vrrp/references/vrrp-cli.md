---
skill_id: diagnostic.vrrp.vrrp-cli.ref
version: 1.0.0
kind: diagnostic
summary: Cross-vendor Vrrp observation command examples and interpretation.
---

# Vrrp: Cross-Vendor Read-Only Examples

These examples are not a device capability or a grant. Platform, release and command scope can differ. In static replay, use the exact authorized command returned for the device by `explore` / `LIST_COMMANDS`; a plausible alternative or filter is not a replay capture. Brackets denote optional parameters; angle-bracketed names are placeholders, not literal arguments.

| Observation | Huawei (VRP examples) | Cisco (platform-dependent examples) | H3C (Comware examples) |
| --- | --- | --- | --- |
| VRRP state | `display vrrp verbose` | `show vrrp detail` | `display vrrp verbose` |

Look at VRID, interface, address family, role and virtual IP where present. A local instance or state does not establish the peer's state or separate HA configuration.

Source: repository `skills/adv_tunnel/SKILL.md`, original command mapping; execution examples intentionally excluded.
