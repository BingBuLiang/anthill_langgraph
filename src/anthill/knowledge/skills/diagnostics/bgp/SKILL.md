---
skill_id: diagnostic.bgp
version: 1.0.0
kind: diagnostic
summary: BGP VPNv4 and EVPN route views, address-family scope and evidentiary limits.
topics:
  - bgp
  - evpn
  - vpnv4
related_capabilities: []
references:
  - bgp-cli
---

# BGP Route Observations

VPNv4 and EVPN views show routes in specific address families. Interpret route type, next hop, route distinguisher and route targets in scope where the output provides them. Presence in one BGP table does not establish import into the intended VRF, selection in the local RIB, installation in the FIB or actual traffic delivery. The `bgp-cli` section gives address-family command examples.
