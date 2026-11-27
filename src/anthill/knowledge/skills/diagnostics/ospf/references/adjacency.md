---
skill_id: diagnostic.ospf.adjacency.ref
version: 1.1.0
kind: diagnostic
summary: OSPF neighbor state machine troubleshooting leads (Down, Init, 2-Way, ExStart/Exchange).
applicability:
  protocols:
    - ospf
topics:
  - ospf
  - adjacency
  - exstart
  - init
  - mtu
---

# OSPF Adjacency State Troubleshooting Reference

## State-by-State Candidate Mechanisms

- **Down / No Neighbors**:
  - OSPF not enabled on interface, `passive-interface` configured, subnet mismatch, or L2/L3 reachability failure.
- **Init**:
  - One-way Hello reception: return path blocked, ACL/firewall filtering OSPF (IP protocol 89), or asymmetric multicast/unicast reachability.
- **2-Way**:
  - Normal between `DROther` peers on broadcast segments; abnormal if both sides have priority `0` (no DR/BDR election) or if stuck on a point-to-point link.
- **ExStart / Exchange**:
  - **MTU mismatch** between peers (most common when `mtu-ignore` is absent).
  - Duplicate Router IDs or DBD sequence/master-slave negotiation failure.
- **Loading / Full**:
  - If `Full` is reached but routes are missing from the RIB, check LSA type, Area type (Stub/NSSA), route filtering (`distribute-list`), or administrative distance.

## Required Evidence Discipline

- Always corroborate candidate causes with actual observations from both sides when authorized.
- Distinguish configuration mismatch (e.g. MTU or timer difference) from transport/daemon failure.

## Causal Assessment Checklist

- Map the reported adjacency to its interfaces, router IDs, area, and OSPF instance on both peers.
- Identify what each MTU field measures. Compare the relevant DBD advertisement and the receiving interface's applicable limit when those values are observable.
- For the relevant packet direction, determine whether the receiving side checks the advertised MTU and whether any exception applies on that side.
- Record the time and scope of neighbor-state observations. A single ExStart snapshot establishes a sampled state.
- Look for a contemporaneous DBD rejection or a discriminating combination of runtime observations that shows the proposed mechanism affected this adjacency.
- Consider plausible rivals such as duplicate router IDs or link loss. Record which challenge the proposed contribution and which may coexist with it.
- For a business-impact assertion, trace whether the affected adjacency participates in the relevant route propagation or service path.
