"""
CTBench prompt injection for ADAPT.

ADAPT already has two first-class mechanisms to steer *every* agent at runtime
without touching any agent code:

* ``settings["golden_rules"]`` — appended verbatim to the system prompt of the
  fault-summary, planner, executor, analyzer and result-summary agents by their
  built-in ``add_golden_rules`` hooks.
* ``settings["custom_instructions"]`` — handed to the planner and analyzer as
  explicit troubleshooting guidance.

This module builds both from a CTBench configuration so the workflow learns the
CTBench *environment*: the device list, the cross-device ``Hostname::command``
syntax, the read-only constraint and the strict ``node;object;root cause``
output format.

Fair-comparison note: this is only the environment adaptation needed to run the
benchmark.  It deliberately does NOT steer the agents toward any particular
answer, symptom, object or IP, so ADAPT's diagnosis stays fair versus anthill.
"""

from __future__ import annotations


def build_golden_rules(cfg: dict) -> list[str]:
    """Universal environment rules appended to every agent's system prompt."""
    primary = cfg.get("primary_device", "Core_SW_01")
    rules = [
        "This is a CTBench fault-localization task: locate the faulty node, the affected "
        "object, and the most specific fault root cause in a campus network.",
        "Constraint from the question text: do NOT report or diagnose faults on device "
        "Core_SW_02; it may only be used as reference evidence. The device to localize is "
        f"{primary}.",
        "Only read-only diagnostic commands are permitted (display/show/ping/tracert). "
        "Never run configuration-changing commands.",
        "Commands run on the primary device by default. To query another device, prefix the "
        "command with 'Hostname::' (e.g. 'Core_SW_02::display vrrp verbose').",
        "CLI commands may use vendor abbreviations (e.g. 'dis ip int br'); they are resolved "
        "to valid device commands automatically.",
    ]
    return rules


def build_custom_instructions(cfg: dict) -> str:
    """Troubleshooting guidance handed to the planner & analyzer.

    Environment + method guidance only: it teaches the agent *how* to diagnose
    (Huawei CLI, evidence cross-checking, cross-device comparison) but contains
    no answer elements (no symptom->root-cause mapping, no object/IP names, no
    root-cause classification), so ADAPT's diagnosis stays fair versus anthill.
    """
    primary = cfg.get("primary_device", "Core_SW_01")
    lines = [
        "Objective: diagnose the reported network fault and localize the faulty node, the "
        "affected object, and the most specific root cause, for the CTBench "
        "fault-localization answer.",
        f"The device to localize is {primary}. Core_SW_02 may be queried as reference "
        "evidence only, never reported as a fault.",
        "Environment: vendor is Huawei (V800R023 software); use Huawei CLI (display ...).",
        "Read-only commands only. Do not propose configuration changes.",
        "Commands run on the primary device by default. To query another device, prefix the "
        "command with 'Hostname::' (e.g. 'Core_SW_02::display vrrp verbose').",
        "Final answer must follow CTBench's strict per-line format: 'fault node;object;root cause' "
        "with English symbols, no spaces around ';', and no blank lines between lines.",
        "The root cause must be one of the port-fault/route-fault categories given in the "
        "question's root-cause list; state the most specific one.",
        "",
        "Diagnostic method:",
        f"- On {primary}, collect standard Huawei read-only evidence: L3 interface state/IPs "
        "(display ip interface brief), the running configuration (display current-configuration), "
        "the reported protocol's operational state, and L2/adjacency status (display interface "
        "brief, display vlan, display lldp neighbor brief) as needed.",
        "- Cross-check by comparing across devices: for a redundant pair or any related "
        f"neighbor, use 'Hostname::command' (e.g. 'Core_SW_02::display current-configuration', "
        f"'Core_SW_02::display ip interface brief') to compare the relevant configuration and "
        "state on both sides. Divergence between the two sides is strong evidence that isolates "
        "where the fault lies.",
        "- Validate with multiple evidence sources; do not conclude from a single command "
        "output. Separate interface/port-level evidence from protocol/route-level evidence.",
        "Then choose the most specific matching root cause from the question's vocabulary.",
    ]
    return "\n".join(lines)


def build_conclusion_instructions(cfg: dict) -> str:
    """Short final-format directive used by the answer formatter (result summary)."""
    return (
        "Produce your final fault-localization answer as one line per fault in the exact format "
        "'fault node;object;root cause'. English characters only, lowercase root cause, no blank "
        "lines, no extra whitespace inside or around each line. The root cause must be the most "
        "specific one from the question's route-fault or port-fault vocabulary."
    )
