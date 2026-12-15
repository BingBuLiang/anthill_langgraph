"""Deterministic binding from an Observation to one lawful delivered citation."""


def observation_citation(tx, case_id, observation, delivered, resolve):
    """Bind exactly one current source; do not infer a range or grant a receipt."""
    candidates = {
        pin
        for pin in delivered
        if pin.startswith("E")
        and (span := tx.span(case_id, pin))
        and span.observation_id == observation
    }
    lawful = {pin for pin in candidates if resolve(pin) == pin}
    return next(iter(lawful)) if len(lawful) == 1 else None
