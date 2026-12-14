"""Deterministic binding from an Observation to one lawful delivered citation."""

from anthill.evidence.references import evidence_pin


def observation_citation(tx, case_id, observation, delivered, resolve):
    """Bind exactly one current source; do not infer a range or grant a receipt."""
    candidates = {
        pin for pin in delivered if pin.startswith("span:")
        and (span := tx.span(case_id, pin)) and span.observation_id == observation
    }
    candidates.update(
        pin for row in tx.evidence(case_id) if row.observation_id == observation
        and (pin := f"{row.evidence_id}@{evidence_pin(row)}") in delivered
    )
    lawful = {pin for pin in candidates if resolve(pin) == pin}
    return next(iter(lawful)) if len(lawful) == 1 else None
