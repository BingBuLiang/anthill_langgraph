"""Controlled projection of one historical assembled turn; prints sanitized JSON lines.

PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/replay_f1_p0.py
Uses no database and does not exercise a persistence commit.
"""
import asyncio
import hashlib
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

from anthill.case.orchestration.diagnosis import (
    _bind_interpretation_evidence_refs, _review_turn, _span_reference_verdict,
)
from anthill.contracts.context_pack import EpochMatch
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction, DiagnosisProposal, DiagnosisTurn, GeneralDiagnosisAgent,
)

fixture = runpy.run_path('tests/diagnosis/general_diagnosis/test_l4_p2_causal_explanation.py')
text = Path('.anthill/f1-live-test/20261128-195711/run.log').read_text()
pos = text.index('"kind": "diagnosis_turn_rejected"')
pos = text.index('"payload":', pos) + len('"payload":')
payload, _ = json.JSONDecoder().raw_decode(text[pos:].lstrip())
turn = DiagnosisTurn.model_validate({k: v for k, v in payload.items() if k in DiagnosisTurn.model_fields})
a, b = (i.span_refs[0] for i in turn.candidate_interpretations[:2])

def sanitize(value):
    if isinstance(value, str):
        return value.replace(a, '<historical-evidence-A>').replace(b, '<historical-evidence-B>')
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, tuple):
        return [sanitize(v) for v in value]
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items()}
    return value

def row(ref, active=True, epoch=EpochMatch.MATCH):
    return SimpleNamespace(evidence_id=ref, active=active, epoch_match=epoch)

def access(*allowed):
    return SimpleNamespace(has_span=lambda ref: ref in allowed)

def change_first(t, **kwargs):
    items = list(t.candidate_interpretations)
    items[0] = items[0].model_copy(update=kwargs)
    return t.model_copy(update={'candidate_interpretations': tuple(items)})

def refs(t):
    return [{'span': list(i.span_refs), 'evidence': list(i.evidence_refs)}
            for i in t.candidate_interpretations]

def verdict(v):
    return None if v is None else {'reason': v.reason, 'feedback': v.feedback}

pack = fixture['_pack']().model_copy(update={'evidence_summary': (row(a), row(b))})
task = fixture['_task']()
empty = pack.model_copy(update={'evidence_summary': ()})
extras = tuple(f'ev:synthetic:{n}' for n in range(12))
extra_pack = pack.model_copy(update={'evidence_summary': (*pack.evidence_summary, *(row(x) for x in extras))})
cases = [
    ('1_wrong_type_migration', turn, pack, pack, access()),
    ('2_model_invisible', turn, pack, empty, access()),
    ('3_current_invisible', turn, empty, pack, access()),
    ('4_epoch_mismatch', turn, pack.model_copy(update={'evidence_summary': (row(a, epoch=EpochMatch.MISMATCH), row(b))}), pack, access()),
    ('5_no_access', change_first(turn, span_refs=('span:synthetic-invalid',)), pack, pack, None),
    ('6_over_12', change_first(turn, evidence_refs=extras), extra_pack, extra_pack, access()),
    ('7_accessible_span', change_first(turn, span_refs=('span:synthetic-valid',)), pack, pack, access('span:synthetic-valid')),
    ('8_multiple_invalid', change_first(turn, span_refs=('span:synthetic-bad-1', 'span:synthetic-bad-2')), pack, pack, access()),
    ('10_correct_evidence_field', change_first(turn, span_refs=(), evidence_refs=(a,)), pack, pack, access()),
    ('11_model_inactive_evidence', turn, pack, pack.model_copy(update={'evidence_summary': (row(a, active=False), row(b))}), access()),
]
print(json.dumps({'implementation_sha256': {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in (
    'src/anthill/case/orchestration/diagnosis.py', 'src/anthill/diagnosis/general_diagnosis/supervisor.py')},
    'historical_note': 'first logged assembled rejected turn; synthetic context and access, not historical reconstruction'}))
for name, original, current, model, acc in cases:
    bound = _bind_interpretation_evidence_refs(original, current, model, acc)
    review = _review_turn(
        bound, context=current, task=task, known_hypotheses=set(), required_stop=None,
    )
    span = _span_reference_verdict(bound, current, acc, model) if review is None else None
    if name == '10_correct_evidence_field':
        assert bound.candidate_interpretations[0].span_refs == ()
        assert bound.candidate_interpretations[0].evidence_refs == (a,)
        assert review is None and span is None
    if name == '11_model_inactive_evidence':
        assert bound.candidate_interpretations[0].span_refs == (a,)
        assert review is None and span is not None
        assert span.feedback['stale_evidence_refs'] == [a]
        assert span.feedback['misplaced_evidence_refs'] == []
    if name == '2_model_invisible':
        assert span is not None
        assert all(not field['misplaced_evidence_refs'] and not field['stale_evidence_refs']
                   for field in span.feedback['invalid_fields'])
    print(json.dumps(sanitize({'case': name,
        'model_evidence': [r.evidence_id for r in model.evidence_summary if r.active and r.epoch_match is not EpochMatch.MISMATCH],
        'current_evidence': [r.evidence_id for r in current.evidence_summary if r.active and r.epoch_match is not EpochMatch.MISMATCH],
        'access_A_B': None if acc is None else [acc.has_span(a), acc.has_span(b)],
        'binder_before': refs(original), 'binder_after': refs(bound),
        'review': verdict(review), 'span_verdict': verdict(span),
        'domain_commit': 'not attempted in helper replay'}), ensure_ascii=False))

async def repeated_distinct():
    recorded = []
    bindings = []
    class Model:
        async def propose(self, role, instructions, payload, schema):
            return DiagnosisProposal(action=AbstainAction(reason='synthetic test'))
    class Pack:
        finding_summary = ()
        case_id = 'case:synthetic'
        available_capabilities = ()
        def model_dump(self, **kwargs): return {}
    async def unused(action): raise AssertionError('unexpected action')
    def review(_turn, revision, _stop):
        if revision == 2: return None
        synthetic = change_first(turn, span_refs=(f'span:synthetic-bad-{revision}',))
        bound = _bind_interpretation_evidence_refs(synthetic, pack, pack, access())
        bindings.append({'revision': revision, 'binder_before': refs(synthetic), 'binder_after': refs(bound)})
        return _span_reference_verdict(bound, pack, access(), pack).feedback
    result = await GeneralDiagnosisAgent(Model(), max_turns=4).run(
        context_pack=Pack, verify_hypothesis=unused, revise_scope=unused,
        review_turn=review, required_stop=lambda: None, verification_operations=frozenset(),
        record_correction=recorded.append)
    assert [r['repeated'] for r in recorded[:2]] == [False, False]
    print(json.dumps(sanitize({'case': '9_same_field_distinct_consecutive',
        'bindings': bindings, 'corrections': recorded, 'stop': result.code,
        'domain_commit': 'not attempted; supervisor callback replay'}), ensure_ascii=False))

asyncio.run(repeated_distinct())
