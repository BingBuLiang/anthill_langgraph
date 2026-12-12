---
skill_id: diagnostic.routing
version: 1.1.0
kind: diagnostic
summary: Prefix containment, RIB views, and routing-policy evaluation semantics.
topics:
  - routing
  - prefix
  - rib
  - policy
  - bgp
related_capabilities: []
references:
  - routing-cli
---

# Routing Observation Semantics

An IP prefix contains an address when the address belongs to that prefix. A
covering-prefix query can return any installed prefix that contains the target.
An exact-prefix query answers whether that specific NLRI is present. Longest
prefix match selects one of the covering routes for forwarding. These are
different questions.

Loc-RIB, Adj-RIB-In, Adj-RIB-Out, and the IP forwarding table are different
views. Presence in one view does not establish presence in another. An
Established BGP session indicates session state, not that a particular prefix
was advertised, accepted, selected, or installed.

A routing policy matches an input and yields an action such as permit, deny, or
implicit deny at the end of the statement list. Binding a policy to a peer,
address-family, or direction is a separate relation from evaluating that policy
on a particular input. Configured policy is not observed forwarding.

Do not infer a selected NLRI from a covering set when more than one covering
prefix exists. Observe the relevant route before attributing policy or
forwarding behavior to it. Load `diagnostic.observation_planes` when session
state, RIB presence, and forwarding could be collapsed, and
`diagnostic.l3_reachability` for hop lookup and covering versus exact match.
