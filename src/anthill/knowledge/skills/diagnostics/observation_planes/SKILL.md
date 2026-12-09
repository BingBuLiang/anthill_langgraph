---
skill_id: diagnostic.observation_planes
version: 1.0.0
kind: diagnostic
summary: Config, operational, control-plane, and forwarding observations are different planes.
aliases:
  - observation planes
  - config vs operational
  - control vs forwarding
keywords:
  - config
  - operational
  - control-plane
  - forwarding
  - fib
topics:
  - observation
  - config
  - forwarding
related_capabilities: []
references: []
---

# Observation Planes

A running-config excerpt, an operational table, a control-plane session, and a
forwarding result answer different questions. Presence on one plane does not
establish the corresponding fact on another.

Configured membership, timers, addresses, or policy describe intended local
settings. Operational status describes what the device currently reports for an
object. A control-plane adjacency or session records protocol conversation
state. Forwarding records whether a lookup selected a usable route or whether
a probe or counter changed for a flow.

An installed RIB entry is not a FIB hit. A Full or Established session is not
route installation. An Up interface is not end-to-end delivery. A counter or
log can support a behavioral reading; it does not by itself identify the path
or the defective object.

When a mechanism spans planes, name the plane of each observation and keep
unobserved planes explicit. Skill knowledge explains the distinction; it does
not replace current-case evidence.
