---
skill_id: vendor.huawei
version: 1.0.0
kind: vendor
summary: Huawei VRP product and release limits for firewall, HRP and AR observations.
applicability:
  vendor: huawei
  os_family: huawei-vrp-ctbench
topics:
  - huawei
  - vrp
  - usg
  - ar
  - 华为
references:
  - usg-edge
  - hrp-state
  - ar-acl
---

# Huawei observation scope

The platform key identifies the repository's Huawei VRP adapter. It does
not identify the hardware, feature set or image on an individual system.
The documented version list contains exact documented examples or a selected
baseline. A version match is insufficient without the product and scenario.
Unknown versions leave applicability open. A missing command, truncated
capture or unsupported statistic cannot establish absence of an object.

Read-only examples describe existing observations. Placeholders denote
parameters. Only authorized, available reads apply. In a replay, the
available command list governs the exact captured forms. No guidance
text confers execution rights or supplies evidence about a particular network.

## Included release scope

- `usg-edge` covers USG6000E Easy-IP, security policy deployment and a
  routed active/standby design.
- `hrp-state` covers an FW heartbeat alarm and role indicators on a
  separate release.
- `ar-acl` separates ACL rule matches from CPU-bound counters on AR.
