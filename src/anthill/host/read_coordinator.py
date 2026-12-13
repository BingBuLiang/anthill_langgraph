"""Commit actual read observations, evidence and their neutral structural derivations."""

from anthill.evidence.ledger import InMemoryEvidenceLedger, supersede_stale_evidence
from anthill.network.derivation import relations_from_observation_evidence
from anthill.topology.ingestion import ingest_observation


def commit_observation(tx, observation, result, *, devices, cli_attributes=()):
    case_id = observation.case_id
    before = tx.topology(case_id)
    observations = tx.observations(case_id)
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
        ):
            tx.append_invalidation(case_id, event)
    derivation = relations_from_observation_evidence(observation, result.records)
    topology = ingest_observation(
        before, observation, relations=derivation.relations,
        attributes=(*derivation.attributes, *cli_attributes),
        committed=observations, evidence=ledger.get,
        span_origin=lambda ref: span.observation_id if (span := tx.span(case_id, ref)) else None,
        events=tx.diagnosis_events(case_id), devices=devices,
    )
    tx.replace_topology(before, topology)
