"""Check rejected synthetic span turn against real application admission and SQLite."""
import sqlite3

from gda_fixtures import validate_scripted_turn
from test_diagnose_entry import scenario, write_dotenv

from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.network.environment import LabEnvironment


async def test_rejected_span_does_not_commit_domain_delta(tmp_path, fake_docker, monkeypatch):
    fake_docker.configure(scenario(present=False))
    env = LabEnvironment.from_env(dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary))
    path = tmp_path / 'state.sqlite3'
    store = SQLiteDomainStore(path)
    snapshots = []
    tables = ('cases', 'scopes', 'case_contexts', 'context_needs', 'observations',
              'evidence', 'findings', 'network_views', 'network_relations', 'evidence_spans')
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
        model_factory=lambda _: Model()).start(StartDiagnosisCommand(
            case_id='case:synthetic-replay', scenario_id='synthetic-replay',
            requested_read_devices={'CE'}, question='Destination 198.51.100.10 is unreachable from CE.',
        ))
    assert len(snapshots) == 2
    assert snapshots[0] == snapshots[1]
    rejected = [e for e in outcome.diagnosis_trace if e['kind'] == 'diagnosis_turn_rejected']
    assert len(rejected) == 1
    assert rejected[0]['payload']['admission_issue']['committed'] is False
