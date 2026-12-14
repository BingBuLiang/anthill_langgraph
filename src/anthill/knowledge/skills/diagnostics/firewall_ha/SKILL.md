---
skill_id: diagnostic.firewall_ha
version: 1.0.0
kind: diagnostic
summary: Firewall HA and HRP heartbeat, forwarding ownership, state replication and failover.
aliases:
  - firewall HA
  - HA/HRP
  - HRP
  - VGMP
  - hot standby
  - 双机热备
  - 防火墙双机热备
  - 高可用
topics:
  - heartbeat
  - configuration backup
  - session synchronization
  - failover
  - 心跳
  - 主备切换
  - 会话同步
references: []
---

# Firewall High Availability and HRP

## Separate forms of continuity

For stateful active/standby firewalls, the configured preference, current
role, actual traffic owner and replicated state answer different questions.
Peer identity, heartbeat reachability and health inputs participate in role
coordination. A tracked path failure matters only when that object actually
feeds the applicable decision. A configured backup relationship does not
establish which objects were eligible, transmitted and installed.

Forwarding continuity also depends on upstream route convergence, downstream
gateway ownership and neighbor updates. A VRRP election can move a virtual
gateway while return traffic still arrives at the old firewall. Preserving
an existing translated connection can require both its session and NAT
binding at the new owner. Policy synchronization alone cannot prove either.

## Discriminating observations

- Concurrent active reports for the same group and mode, missing peer
  heartbeats and independent ownership observations support a partition.
  Separately timed samples can straddle a normal transition. Heartbeat
  alarms alone cannot distinguish a link interruption from a peer restart.
- A role transition following a tracked fault is more persuasive when
  event timestamps, health changes and the effective tracking relationship
  agree on both peers. Recovered link state does not describe the incident.
- Compare the eligible session population, synchronization errors or backlog
  deltas and corresponding peer entries over the same interval. Aggregate
  counts can differ through aging. Old flows failing while new ones succeed
  is consistent with lost state if the affected entries were absent on
  takeover despite arriving traffic. Both directions missing after takeover
  also fits routing or neighbor convergence. See `diagnostic.vrrp`,
  `diagnostic.arp_nd` and `diagnostic.nat`.
