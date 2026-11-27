---
skill_id: diagnostic.ospf
version: 1.0.0
kind: diagnostic
summary: Vendor-agnostic OSPF adjacency, LSDB, and route-installation diagnostic guide.
applicability:
  protocols:
    - ospf
topics:
  - ospf
  - adjacency
  - mtu
  - area
  - authentication
  - timers
related_capabilities: []
references:
  - adjacency
---

# OSPF Diagnostic Skill (Vendor-Agnostic)

## Purpose

Guide systematic OSPF fault localization from observed symptoms to candidate mechanisms and configuration causes without assuming a specific vendor CLI.

## Core Diagnostic Dimensions

1. **Adjacency Formation**: Check whether neighbors are discovered (`Init`), bidirectional (`2-Way`), negotiating MTU/DBD (`ExStart`/`Exchange`), or synchronized (`Full`).
2. **Interface & Link Parameters**: Verify area ID, subnet mask, Hello/Dead timers, network type (`Broadcast` vs `Point-to-Point`), passive-interface, and MTU.
3. **Authentication & Security**: Check area/interface authentication type and key mismatch.
4. **Epistemic Discipline**:
   - An empty neighbor table or command failure does **not** prove the remote peer is down without checking interface state and daemon status.
   - Raw CLI observations support **candidate hypotheses** and `EvidenceSpan` citations; without a registered deterministic OSPF Checker, retain `UNKNOWN` / `ABSTAIN` rather than fabricating `TRUE`/`FALSE`.

Load section `adjacency` (`load_skill(skill_id="diagnostic.ospf", section="adjacency")`) for state-by-state troubleshooting leads.
