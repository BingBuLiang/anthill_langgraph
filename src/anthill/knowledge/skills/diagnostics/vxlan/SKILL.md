---
skill_id: diagnostic.vxlan
version: 1.0.0
kind: diagnostic
summary: VXLAN VNI, VTEP and tunnel observations and forwarding boundaries.
topics:
  - vxlan
  - vni
  - vtep
related_capabilities: []
references:
  - vxlan-cli
---

# VXLAN Observations

VNI and tunnel views describe local overlay state. Distinguish the local VNI-to-service mapping, remote VTEP visibility, and underlay reachability from actual encapsulation and delivery. A listed VNI or remote peer does not prove that a specific MAC or packet used that overlay. See `vxlan-cli` for command examples.
