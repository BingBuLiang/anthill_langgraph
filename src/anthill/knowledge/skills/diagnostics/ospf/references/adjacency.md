---
skill_id: diagnostic.ospf.adjacency.ref
version: 1.0.0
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
