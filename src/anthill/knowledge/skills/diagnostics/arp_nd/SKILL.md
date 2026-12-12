---
skill_id: diagnostic.arp_nd
version: 1.0.0
kind: diagnostic
summary: ARP and ND bindings, incompleteness, and VIP responders are distinct conditions.
aliases:
  - arp
  - neighbor discovery
  - nd
keywords:
  - arp
  - nd
  - gratuitous
  - proxy
  - vip
topics:
  - arp
  - nd
  - vrrp
related_capabilities: []
references:
  - neighbor-cli
---

# ARP and ND Semantics

An ARP or ND entry binds an IP to a MAC as seen by that device in that routing instance. A local hit does not establish Layer-3 forwarding beyond that segment, return-path success, or that the named peer is the current owner of a virtual address.

Incomplete, stale, reachable, proxy, and gratuitous or unsolicited updates are different conditions. Incomplete records a failed or unfinished resolution, not remote interface health. Proxy ARP answers for addresses the device does not own as connected; it is not evidence of direct attachment.

A VRRP virtual IP is answered by the current Master on that VRID and segment. Configuring the VIP on a participant does not make that participant the ARP or ND responder. The real interface address, the VIP, and the MAC used in replies are distinct identities.

IPv6 uses Neighbor Discovery. Do not transfer an IPv4 ARP conclusion to ND without corresponding observations. Load `diagnostic.vrrp` for role election and `diagnostic.interface_address` for real versus virtual addresses.
