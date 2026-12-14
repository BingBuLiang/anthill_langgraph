---
skill_id: vendor.huawei.ar-acl.ref
version: 1.0.0
kind: vendor
summary: AR rule matches and CPU counters in a statistics-enabled inbound policy.
applicability:
  vendor: huawei
  os_family: huawei-vrp-ctbench
  os_versions:
    - V200R007C00SPC900
---

# AR ACL counters

The Huawei AR [ICMP observation example, steps 1–3](https://info.support.huawei.com/network/ptmngsys/Web/tsrev_ar/cn/content/ar/29_edesk_user_cannot_ping_gateway/edesk_user_cannot_ping_gateway_edesk006.html)
shows V200R007C00SPC900. An inbound traffic policy references an ACL through
a classifier and enables statistics in the associated behavior.

- `display acl <number>` shows rule definitions and, in this example, a
  match count next to the entry. The number is a placeholder. A delta
  includes all traffic covered by that counter. The rule view alone
  cannot locate its attachment or establish a later action.
- `display cpu-defend statistics packet-type icmp` separates pass and
  drop counts for ICMP traffic directed to the CPU. This population can
  differ from the interface classifier's. Subtracting the two counts
  cannot recover transit packet loss.

The source documents an example build. Exact AR model, counter reset
behavior, offload coverage and command availability on other builds remain
knowledge gaps. Command examples confer no access.
