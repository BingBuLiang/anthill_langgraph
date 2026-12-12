---
skill_id: diagnostic.srv6
version: 1.0.0
kind: diagnostic
summary: SRv6 policy and local SID observations and their applicability to traffic.
topics:
  - srv6
  - sid
  - segment routing
related_capabilities: []
references:
  - srv6-cli
---

# SRv6 Observations

A policy view describes candidate paths and local policy state within its scope. A local SID view describes behaviors or entries on the reporting node. Check the role of each node, policy or SID identity and routing instance before connecting the views. Policy or SID presence does not show that a given flow was steered into the policy or completed traversal. See `srv6-cli` for command examples.
