---
skill_id: diagnostic.nat
version: 1.0.0
kind: diagnostic
summary: NAT bindings, NAPT resources, translated tuples and reverse-path state.
aliases:
  - NAT
  - SNAT
  - DNAT
  - NAPT
  - PAT
  - Easy-IP
  - 地址转换
  - 网络地址转换
topics:
  - nat server
  - source NAT
  - destination NAT
  - port allocation
  - address pool
  - 映射
  - 地址池
references: []
---

# Network Address Translation

## What changes at the boundary

For traditional IPv4 NAT, an address binding relates two address realms. NAPT
also distinguishes transport identifiers, so several clients can share a
public address. A source translation changes the initiating source and the
corresponding return destination. A published service can instead map an
incoming destination and port to an internal service. A static mapping can
exist in the absence of a live flow. UDP mapping reuse and acceptance of
return traffic are separate properties.

An eligible policy needs the actual routing instance, direction, selected
interface or zones, effective precedence and matching original fields.
Pool selection, interface-address translation and explicit exclusions yield
different expected tuples. In implementations with mandatory interface roles,
a missing outside role could exclude that path. This explanation requires
the platform contract, complete active scope, traffic on that interface and
evidence that translation was required and skipped. See
`diagnostic.configuration_observation` for limits on absence.

## Distinguishing failures

- Correlate protocol, both endpoints, ports, instance and time across a
  binding, inside arrival and external egress. A rule hit supports selection.
  The changed tuple on egress supports actual translation. Neither establishes
  that `diagnostic.firewall_security_policy` admitted the return flow.
- Exhausted address or port capacity can prevent new allocations while older
  mappings keep working. Rising allocation failures for the selected pool
  alongside eligible arrivals and scarce free bindings distinguish this from
  a selector miss. Total session count alone lacks allocation granularity.
- Replies may reach a different state owner or arrive after expiry. A reply
  seen at the translated destination, the contemporaneous reverse lookup
  and the inside return observation distinguish lost state from upstream
  silence. A missing entry sampled later cannot establish its earlier absence.
  Routing coverage is described by `diagnostic.l3_reachability`.
