---
skill_id: diagnostic.firewall_security_policy
version: 1.0.0
kind: diagnostic
summary: Firewall security policy selection, session state, inspection and rule attribution.
aliases:
  - firewall security policy
  - security policy
  - stateful firewall
  - 安全策略
  - 防火墙
  - 防火墙安全策略
topics:
  - zones
  - policy hit
  - sessions
  - stateful inspection
  - rule order
  - 会话
  - 安全域
references: []
---

# Firewall Security Policy

## Decision context

A packet filter evaluates traffic attributes. A proxy may terminate a
connection and originate another. In a stateful policy engine, distinguish
the decision for a new flow from continuation against existing state. A
policy edit can affect them differently. Session re-evaluation, local traffic
handling and the action for unmatched traffic require platform evidence.

The effective rule depends on the active policy scope, interface-to-zone
membership, initiator direction, service, resolved address objects and any
applicable time, identity or application conditions. Routing can change the
destination zone. With `diagnostic.nat`, the address and port visible to a
given check depend on the translation stage. A transit rule says little
about traffic terminating on the firewall itself.

## What differentiates possible causes

- In first-match engines an earlier overlapping predicate may select a
  different action. Effective order, overlap on **all** relevant fields and
  a decision record tied to the flow distinguish this from a disabled rule,
  missing binding or a packet that never arrived. A broad rule higher on a
  configuration page alone cannot establish shadowing.
- A time-bounded deny record with the matching tuple, policy identity and
  ingress supports a local policy drop. An aggregated hit delta can include
  unrelated sessions. Silence also fits disabled or filtered logging.
- A permitted session with increasing forward bytes and no reverse bytes
  leaves server silence, asymmetric routing and missing reverse state open.
  Independent egress and return observations discriminate these possibilities.
  A separate inspection event for the same session can explain a later drop
  after admission. Merely referencing a profile cannot establish that action.


