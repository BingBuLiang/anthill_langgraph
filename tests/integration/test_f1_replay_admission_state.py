"""Check rejected synthetic span turn against real application admission and SQLite."""
import sqlite3

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import ValidationError
from test_diagnose_entry import scenario, write_dotenv

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource
from anthill.network.environment import LabEnvironment


async def test_rejected_span_does_not_commit_domain_delta(tmp_path, fake_docker, monkeypatch):
    fake_docker.configure(scenario(present=False))
    env = LabEnvironment.from_env(dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary))
    path = tmp_path / 'state.sqlite3'
    store = SQLiteDomainStore(path)
    snapshots = []
    tables = ('cases', 'scopes', 'case_contexts', 'context_needs', 'observations',
              'evidence', 'findings', 'topology_nodes', 'topology_edges', 'evidence_spans')
    def snapshot():
        with sqlite3.connect(path) as connection:
            return {table: sorted(connection.execute(f'SELECT * FROM {table}').fetchall()) for table in tables}

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == 'diagnosis.scoping':
                return validate_scripted_turn(schema, payload, {})
            assert role == 'diagnosis.general'
            snapshots.append(snapshot())
            if len(snapshots) == 1:
                return validate_scripted_turn(schema, payload, {
                    'hypotheses': [{'ref': 'h-synthetic', 'mechanism': 'Potential fault',
                                    'rationale': 'Synthetic candidate'}],
                    'candidate_interpretations': [{'ref': 'ci-synthetic', 'claim_text': 'Synthetic observation',
                        'span_refs': ['span:synthetic-not-committed']}],
                    'action': {'kind': 'ABSTAIN', 'reason': 'Synthetic admission test'},
                })
            issue = payload['admission_feedback']
            assert issue['code'] == 'INVALID_SPAN_REFERENCE'
            assert issue['field_path'] == 'candidate_interpretations[0].span_refs'
            assert issue['invalid_refs'] == ['span:synthetic-not-committed']
            assert issue['committed'] is False
            assert payload['committed_hypothesis_refs'] == []
            return validate_scripted_turn(schema, payload, {
                'action': {'kind': 'ABSTAIN', 'reason': 'Test complete'},
            })

    outcome = await VerificationCaseApplication(environment=env, domain_store=store,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model()).start(StartDiagnosisCommand(
            case_id='case:synthetic-replay', scenario_id='synthetic-replay',
            requested_read_devices={'CE'}, question='Destination 198.51.100.10 is unreachable from CE.',
        ))
    assert len(snapshots) == 2
    assert snapshots[0] == snapshots[1]
    rejected = [e for e in outcome.diagnosis_trace if e['kind'] == 'diagnosis_turn_rejected']
    assert len(rejected) == 1
    assert rejected[0]['payload']['admission_issue']['committed'] is False


async def test_historical_admission_shapes_then_independent_read(tmp_path, fake_docker, monkeypatch):
    fake_docker.configure(scenario(present=True))
    env = LabEnvironment.from_env(dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary))
    store = SQLiteDomainStore(tmp_path / "admission.sqlite3")
    read = {
        "kind": "READ_NETWORK",
        "request": {
            "device": "CE", "operation": "READ_BGP_ROUTE",
            "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
            "args": {"prefix": "198.51.100.10/32", "semantics": "exact_prefix"},
            "purpose": "Check the local route.",
        },
    }
    calls = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})
            assert role == "diagnosis.general"
            calls.append(payload)
            rev = len(calls) - 1
            assert payload["committed_hypothesis_refs"] == []
            if rev == 0:
                return schema.model_validate({"hypotheses": [{
                    "ref": "H1", "mechanism": "Local route absent", "rationale": "Route lookup needed",
                    "evidence_assessment": "SUPPORTED",
                }], "action": read})
            if rev == 1:
                assert payload["admission_feedback"]["code"] == "HYPOTHESIS_ASSESSMENT_REQUIRES_EVIDENCE"
                return schema.model_validate({"hypotheses": [{"ref": "H1", "rationale": "Check RIB"}],
                                              "action": read})
            if rev == 2:
                assert payload["admission_feedback"]["code"] == "HYPOTHESIS_DESCRIPTION_REQUIRED"
                with pytest.raises(ValidationError, match="investigate_question"):
                    schema.model_validate({"action": {**read, "investigate_question": "need:unregistered"}})
                return schema.model_validate(
                    {
                        "action": {
                            "kind": "VERIFY_OPEN",
                            "goal": {"mode": "premise", "question": "Does the local route exist?"},
                            "question_ref": "need:unregistered",
                            "targets": [{"device": "CE"}],
                        }
                    }
                )
            if rev == 3:
                assert payload["admission_feedback"]["code"] == "UNKNOWN_VERIFICATION_QUESTION"
                return schema.model_validate({"action": read})
            assert payload["context_pack"]["read_feedback"]["observation_id"]
            return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "Replay complete"}})

    outcome = await VerificationCaseApplication(environment=env, domain_store=store,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model()).start(StartDiagnosisCommand(
            case_id="case:admission-replay", scenario_id="admission-replay",
            requested_read_devices={"CE"}, question="Destination 198.51.100.10 is unreachable from CE.",
        ))
    assert len(calls) == 5
    events = outcome.diagnosis_trace
    assert sum(e["kind"] == "diagnosis_turn_rejected" for e in events) == 3
    assert sum(e["kind"] == "diagnosis_read_context" for e in events) == 1
    with store.transaction(write=False) as tx:
        assert len(tx.observations(outcome.case_id)) == 1
        _, budget = tx.budget(outcome.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not budget.reservations
