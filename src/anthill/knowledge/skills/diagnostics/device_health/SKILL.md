---
skill_id: diagnostic.device_health
version: 1.0.0
kind: diagnostic
summary: Interpret device logs, alarms and resource observations without treating them as proof of a flow failure.
topics:
  - logs
  - alarms
  - memory
  - device health
related_capabilities: []
references:
  - health-cli
---

# Device Health Observations

Logs describe recorded events within a retention and timestamp scope. Distinguish a current alarm from a historical event. Empty output may reflect filtering, rollover, unavailable instrumentation or the wrong observation point. A memory sample describes usage at collection time, not resource exhaustion across an incident. Correlate device identity, time, affected object and an actual impact before attributing a flow failure. The `health-cli` section gives cross-vendor examples.
