"""Commit actual read observations and evidence."""

from anthill.evidence.ledger import InMemoryEvidenceLedger, supersede_stale_evidence


def commit_observation(tx, observation, result):
    case_id = observation.case_id
    ledger = InMemoryEvidenceLedger()
    for row in (*tx.evidence(case_id), *result.records):
        ledger.append_once(row)
    tx.append_observation(observation)
    for record in result.records:
        tx.append_evidence(record)
    if result.coverage is not None:
        for event in supersede_stale_evidence(
            ledger, case_id=case_id, new_records=result.records,
            source=f"observation:{observation.observation_id}",
            recorded_at=observation.collected_at, observation=observation,
            read_capture=lambda digest, size: tx.raw_outputs(case_id).read_capture(
                digest, size, account=lambda _: None,
            ),
        ):
            tx.append_invalidation(case_id, event)
