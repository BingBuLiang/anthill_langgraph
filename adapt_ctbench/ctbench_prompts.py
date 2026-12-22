"""Task-neutral constraints for ADAPT in CTBench replay mode."""

def build_golden_rules(_cfg: dict) -> list[str]:
    return [
        "Use only read-only diagnostic CLI commands. Do not change device configuration.",
        "Use Hostname::command to explicitly target a device in the replay inventory.",
        "Follow the scope and restrictions stated in the question.",
        "For the final diagnosis, put each supported fault in the root cause field "
        "on a separate line as fault node;object;root cause, using the question categories.",
    ]


def build_custom_instructions(_cfg: dict) -> str:
    return (
        "Diagnose using the question and observations returned by the replay tool. "
        "Unrecorded commands do not establish that a device or resource is absent. "
        "Submit only the supported faults in the final root cause field, one per line: "
        "fault node;object;root cause. Use the question's fault categories as written. "
        "If evidence is insufficient, report that rather than guessing."
    )
