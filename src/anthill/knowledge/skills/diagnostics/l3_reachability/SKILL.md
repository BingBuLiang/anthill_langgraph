---
skill_id: diagnostic.l3_reachability
version: 1.2.0
kind: diagnostic
summary: Layer-3 forwarding semantics for hop lookup, covering routes, and path coverage.
topics:
  - reachability
  - routing
  - forwarding
  - nat
related_capabilities: []
references: []
---

# Layer-3 Reachability Semantics

A routed hop forwards a packet by looking up the destination in a routing instance
and selecting an installed, usable route. The selected route is typically the
longest-prefix match. A less-specific or default route, including `0.0.0.0/0` or
`::/0`, can still forward an off-subnet destination when it is installed and usable.

Absence of a more-specific static route does not establish that forwarding is
missing. The relevant question is which route, if any, is selected, and whether
its next hop, outbound interface, and routing instance are valid for the flow.

A covering-prefix observation can return routes that contain an address without
being an exact prefix match. An exact-prefix observation answers a different
question. Do not treat one as the other.

A management address is not, by itself, the flow gateway. An L2 device on the
path does not perform the L3 lookup; the lookup continues at the actual gateway.
VLAN, trunk, policy, NAT, and return-path conditions matter only when they can
affect the flow under investigation.

An installed route is not a data-plane success. Load
`diagnostic.observation_planes` for config versus forwarding,
`diagnostic.interface_address` for connected prefixes and address roles,
`diagnostic.arp_nd` for next-hop resolution, and `diagnostic.scope_and_time`
when a hop, backup, or return path is unexamined.
