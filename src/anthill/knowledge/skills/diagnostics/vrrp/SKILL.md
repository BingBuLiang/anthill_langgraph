---
skill_id: diagnostic.vrrp
version: 1.0.0
kind: diagnostic
summary: Compare both participants before attributing a VRRP dual-master fault.
applicability:
  protocols:
    - vrrp
topics:
  - vrrp
  - dual-master
references: []
---

# VRRP Dual-Master Checklist

1. Confirm the interface, VRID, and reported state on both authorized peers. Read
   each peer's real interface address and prefix from its own interface view.
   Compare those addresses separately from the virtual IP and reported Master IP.
   Keep duplicate or incorrect real interface addresses open until both are observed.
2. Compare VRRP state, priority, and other relevant parameters on both peers. Check
   evidence for the shared L2 segment and the conditions needed to receive adverts.
   Local interface state or VLAN membership alone cannot establish end-to-end delivery.
3. If a peer is outside the read scope or its capture is absent, document the missing
   comparison. Attribute the fault only to a device and mechanism supported by evidence.
