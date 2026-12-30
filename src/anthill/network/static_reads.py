"""Shared identity and completeness checks for static CLI acquisitions."""


def complete_stdout(observation, acquisition):
    if (
        not observation
        or observation.status != "SUCCEEDED"
        or not acquisition
        or acquisition.cli_status != "OUTPUT_PRESENT"
        or acquisition.truncated
        or acquisition.archive_error
    ):
        return None
    return next(
        (
            r
            for r in observation.outputs
            if r.stream == "stdout"
            and r.total_lines
            and not r.truncated
            and r.capture_complete is not False
        ),
        None,
    )


def static_facts(event, epochs):
    if event.get("name") == "read_cli" and event.get("outcome") == "EXECUTED":
        facts = event.get("runtime_facts") or {}
    elif event["kind"] == "topology_capture":
        facts = event
    else:
        return None
    if epochs and facts.get("static_epochs") == epochs:
        return facts
    return None
