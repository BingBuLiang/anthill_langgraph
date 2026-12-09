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

Identify the source interface, its address context and the reported gateway.
Existing topology can provide local interface addresses and route or neighbor
clues. An exact address lookup can return several candidate interfaces. Check
their routing contexts and source observations before associating a next hop.
A structural path can expose an unresolved interface or relationship.
Forwarding still requires evidence about the packet's route and processing.

When a raw response is only partly represented, Scoping can use delivered
text to add a relevant interface, attribute or reported relationship through
`structure_update`. For an unresolved next hop, investigate a missing mapping,
routing context or neighbor observation that could distinguish the candidates.

A management address is not, by itself, the flow gateway. An L2 device on the
path does not perform the L3 lookup; the lookup continues at the actual gateway.
VLAN, trunk, policy, NAT, and return-path conditions matter only when they can
affect the flow under investigation.

A local drop can hide an independent downstream or failover blocker. An unexamined
branch is a coverage gap, not proof that the branch is healthy. Skill knowledge
explains possible mechanisms; it does not replace current-case observations.
