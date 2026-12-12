---
skill_id: diagnostic.bfd
version: 1.0.0
kind: diagnostic
summary: BFD session identity, operational state and liveness boundaries.
topics:
  - bfd
  - liveness
  - session
related_capabilities: []
references:
  - bfd-cli
---

# BFD Observations

BFD reports the liveness state of a particular session. Match the peer, local interface or routing instance, session type and observation time where available. Up does not establish application delivery, and Down does not identify the failed link or show which client protocol reacted. Missing output alone does not establish absence. See `bfd-cli` for command examples.
