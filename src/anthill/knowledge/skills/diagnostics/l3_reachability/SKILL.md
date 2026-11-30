---
skill_id: diagnostic.l3_reachability
version: 1.0.0
kind: diagnostic
summary: Follow an affected flow through routed hops and applicable egress or HA branches.
topics:
  - reachability
  - routing
  - forwarding
  - nat
references: []
---

# L3 Reachability Checklist

1. Identify the source, destination, and routing instance. At each L3 hop, inspect
   the installed longest-prefix match, its next hop, and the outbound interface.
   An installed, usable `0.0.0.0/0` can forward an off-subnet or public destination.
   The absence of a more-specific static route alone does not establish a missing
   static route. Follow the resolved next hop and look for an observed drop, invalid
   next hop, blackhole, incorrect routing instance, or policy violation.
2. If evidence identifies a switch as purely L2 for this flow, continue the L3
   lookup at the actual gateway. Keep VLAN or trunk checks only if the observed
   failure can involve that segment. A management address is not the flow gateway.
3. Keep an open path-coverage question until the relevant forward path has been
   checked through the destination or egress. At a firewall or NAT boundary check
   routing, applicable policy, translation if required, and the return path when
   relevant. Check an authorized HA peer if it can carry or preserve the flow.
   A local blocker can hide independent downstream or failover blockers. Use
   configuration and archived observations to investigate those devices even when
   traffic cannot traverse the first blocker. Track each supported cause separately.
4. Record an evidence-backed unexamined downstream or HA branch in
   `critical_unknowns`. Put the exact device IDs in `target_objects` and link
   the question to the relevant hypotheses. Before CONCLUDE,
   account for every such branch material to the reported symptom.
   If a relevant branch cannot be assessed
   within authorization or budget, report the supported partial localization and
   the remaining gap with ABSTAIN. Do not invent a next hop, HA peer, NAT requirement,
   or end-to-end verification. Use this checklist as investigation guidance only.
