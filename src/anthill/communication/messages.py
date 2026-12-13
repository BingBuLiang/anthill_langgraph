"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

PARAMETERS = {
    "request": ("receiver", "content", "references"),
    "report": ("content", "references"),
    "wait": (),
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


def resolve_receiver(name, receiver, *, capabilities, actor, inbound, relations):
    """Resolve an address in one supplied snapshot, without granting access."""
    if name == "request":
        if receiver not in capabilities:
            raise ValueError("INVALID_TARGET")
        return receiver
    if name == "report" and inbound is not None:
        return relations[inbound][0]
    raise ValueError("INVALID_ACTION")
