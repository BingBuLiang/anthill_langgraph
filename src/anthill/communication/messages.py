"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

PARAMETERS = {
    "request": ("receiver", "content", "references"),
    "report": ("content", "references"),
    "inform": ("receiver", "content", "references"),
    "handoff": ("receiver", "content", "references"),
    "wait": (),
    "cancel": ("request_id",),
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


def resolve_receiver(name, receiver, *, capabilities, actor, inbound, relations, visible):
    """Resolve an address in one supplied snapshot, without granting access."""
    if name in {"request", "handoff"}:
        if receiver not in capabilities:
            raise ValueError("INVALID_TARGET")
        return receiver
    if name == "inform":
        if receiver.startswith("r:"):
            if receiver not in relations:
                raise ValueError("REQUEST_CLOSED")
            caller, callee = relations[receiver]
            if actor == caller:
                return callee
            if actor == callee:
                return caller
            raise ValueError("POLICY_DENIED")
        if receiver.startswith("i:") and receiver in visible and receiver != actor:
            return receiver
        raise ValueError("INVALID_TARGET")
    if name == "report" and inbound is not None:
        return relations[inbound][0]
    raise ValueError("INVALID_ACTION")
