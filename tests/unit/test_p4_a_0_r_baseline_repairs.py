from datetime import UTC, datetime

from anthill.host.budget import BudgetLedger
from anthill.workbench.context_pack import build_context_pack
from anthill.case.records import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.evidence.epochs import ContextEpochs
from anthill.workbench.views import ContextPackFocus
from anthill.host.resources import BudgetResource
from anthill.evidence.excerpts import EvidenceSpan
from anthill.host.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import CapabilityRegistry
from anthill.topology.pool import TopologyPool

_CASE = "case:p4a0r"
_NOW = datetime(2026, 11, 27, tzinfo=UTC)


def _span(span_id: str, *, obs_id: str = "obs:1") -> EvidenceSpan:
    return EvidenceSpan(
        span_id=span_id,
        observation_id=obs_id,
        stream="stdout",
        start_byte=0,
        end_byte=42,
        blob_digest="a" * 64,
        slice_digest="b" * 64,
        retained_by="diagnosis.general:test",
        receipt_id=f"receipt:{span_id}",
    )


def _pack_inputs() -> dict[str, object]:
    case = CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Check OSPF ExStart",
            goal=DiagnosisGoal(symptoms=(ReportedSymptom(symptom_id="sym:1", description="OSPF ExStart"),)),
            readable_devices=frozenset({"CE"}),
            allowed_operations=frozenset(),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope:1",
        case_id=_CASE,
        revision=1,
        task_contract_revision=case.task.revision,
        observation_targets=frozenset({"CE"}),
    )
    return {
        "case": case,
        "scope": scope,
        "network_view": TopologyPool(case_id=_CASE),
        "ledger": InMemoryEvidenceLedger(),
        "capabilities": CapabilityRegistry(()),
        "budget": BudgetLedger(limits={BudgetResource.NETWORK_READ: 5}),
        "budget_stage": "VERIFICATION",
        "epochs": ContextEpochs(config_epoch="c1", state_epoch="s1"),
    }


def test_build_context_pack_deduplicates_and_bounds_retained_spans() -> None:
    spans = (_span("span:1"), _span("span:2"), _span("span:1"), _span("span:3"))
    pack = build_context_pack(
        **_pack_inputs(),
        retained_spans=spans,
        focus=ContextPackFocus(max_items=2),
    )
    assert [row.span_id for row in pack.retained_spans] == ["span:1", "span:2"]
    assert pack.omitted_retained_spans == 1
    assert pack.retained_spans[0].observation_id == "obs:1"
    assert pack.retained_spans[0].start_byte == 0
    assert pack.retained_spans[0].end_byte == 42
    # EvidenceSpan projection does not fabricate trusted EvidenceRecord entries.
    assert pack.evidence_summary == ()
