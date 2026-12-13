"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

PARAMETERS = {
    "request": ("receiver", "content", "references"),
    "report": ("request_id", "content", "references"),
    "inform": ("receiver", "content", "references"),
    "handoff": ("receiver", "content", "references"),
    "cancel": ("request_id",),
    "wait": (),
    "finish": ("content", "references"),
}


def validate_action(name: str, arguments: dict) -> dict:
    fields = PARAMETERS.get(name)
    if fields is None or not isinstance(arguments, dict) or arguments.keys() - set(fields):
        raise ValueError("INVALID_ACTION")
    for key in fields:
        value = arguments.get(key)
        if key == "references":
            refs = arguments.get(key, [])
            if not isinstance(refs, list) or not all(
                isinstance(r, str) and r.strip() for r in refs
            ):
                raise ValueError("INVALID_ACTION")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError("INVALID_ACTION")
    return arguments


def resolve_receiver(name, arguments, *, capabilities, actor, relations):
    """REPORT and CANCEL address the opposite endpoint of one open request."""
    if name in {"report", "cancel"}:
        endpoints = relations.get(arguments["request_id"])
        if endpoints is None:
            raise ValueError("REQUEST_CLOSED")
        caller, callee = endpoints
        sender, receiver = (callee, caller) if name == "report" else (caller, callee)
        if actor != sender:
            raise ValueError("POLICY_DENIED")
        return receiver
    target = arguments["receiver"]
    if target not in capabilities:
        raise ValueError("INVALID_TARGET")
    if target == actor:
        raise ValueError("SELF_TARGET")
    return target
