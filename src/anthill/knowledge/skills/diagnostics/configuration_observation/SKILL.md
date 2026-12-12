---
skill_id: diagnostic.configuration_observation
version: 1.0.0
kind: diagnostic
summary: What running configuration establishes and how to distinguish it from operational state and flow behavior.
topics:
  - config
  - configuration
  - running config
  - configuration evidence
aliases:
  - configuration observation
  - current configuration
  - running configuration
keywords:
  - display current-configuration
  - show running-config
related_capabilities: []
references:
  - config-cli
---

# Configuration Observation

A running configuration is a scoped snapshot of settings the device presents as active. It can establish an explicit declaration at a named scope, such as interface membership, address assignment, a policy attachment, a protocol option, or a NAT interface role. Identify the device, time or config epoch, routing instance and owning stanza before interpreting a line. A saved/startup configuration is not automatically the running configuration.

An absent line is not automatically an absent function. The material must cover the relevant device and parent scope, and the setting must be one the platform represents explicitly. Filters, CLI errors, truncated windows, hidden defaults, inheritance and generated configuration can make absence indeterminate. Even verified absence of an explicit declaration is not proof that a setting was intended, required, or responsible for an incident.

An operational view reports current local state, not necessarily what is saved or configured. A controller or neighbor report is scoped to its observation point. A packet observation, matching session entry or scoped forwarding result is needed to establish behavior for a particular flow. For example, a translation rule or address pool is configured intent, not proof that a session was translated or which address was used for a return lookup. A configured policy attachment does not establish which rule matched the packet.

Use configuration to describe functional dependencies and what is explicitly declared; use runtime and flow evidence to substantiate operation and causal claims. For the broader distinction see `diagnostic.observation_planes`. The `config-cli` section gives cross-platform command examples, not evidence or permission.
