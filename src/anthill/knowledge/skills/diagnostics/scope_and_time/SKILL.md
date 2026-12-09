---
skill_id: diagnostic.scope_and_time
version: 1.0.0
kind: diagnostic
summary: Local snapshots, empty tables, and unexamined paths have strict evidentiary scope.
aliases:
  - local vs peer
  - snapshot
  - coverage gap
keywords:
  - local
  - peer
  - snapshot
  - empty
  - coverage
topics:
  - scope
  - time
  - coverage
related_capabilities: []
references: []
---

# Scope and Time

A local observation records what that device reported for that object at that
sample. It does not establish the peer's corresponding condition, a prior
interval, or a later interval.

An empty neighbor, ARP, MAC, or session table is local visibility. A failed or
rejected command is an execution result. Neither proves that the remote
process, object, or path is down.

Two samples with different timestamps are not a single joint state. Dual Master
or mismatched roles at two reads can coexist with unsynchronized collection.
Do not collapse them into one event without evidence that the samples share a
time and a conversation.

An unexamined member, backup, downstream hop, or return path is a coverage
gap, not proof that the branch is healthy. A local drop can hide an independent
blocker. Keep unobserved participants explicit rather than inferring their
state from the observed side.
