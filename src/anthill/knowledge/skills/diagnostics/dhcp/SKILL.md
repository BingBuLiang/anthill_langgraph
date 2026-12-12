---
skill_id: diagnostic.dhcp
version: 1.0.0
kind: diagnostic
summary: DHCP server pool observations and the limits of inferring client leases.
topics:
  - dhcp
  - address pool
  - lease
related_capabilities: []
references:
  - dhcp-cli
---

# DHCP Pool Observations

A DHCP pool view describes an address allocation scope and may report usage, depending on the platform. Pool existence and available addresses do not prove a client received a lease. Match a client binding or transaction to the client identity, subnet and time when evaluating actual allocation. An incomplete pool view does not prove the absence of allocation by another server. See `dhcp-cli` for command examples.
