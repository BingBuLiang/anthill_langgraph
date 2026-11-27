from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.orchestration.diagnosis import _build_certainty_disclaimer
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs, ContextPackFocus
from anthill.contracts.enums import BudgetResource, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import initial_network_context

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
        "context": CaseContext(case_id=_CASE),
        "network_view": initial_network_context(_CASE),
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


def test_certainty_disclaimer_distinguishes_stop_reasons_and_preserves_multiple() -> None:
    # 1. No Checker -> capability gap stated
    no_checker = _build_certainty_disclaimer(
        stop_code="ABSTAIN",
        stop_reason="No checker available",
        unresolved_unknowns=(SimpleNamespace(status="BLOCKED", blocked_reason="CHECKER_UNAVAILABLE"),),
        trace_events=(),
        observations=(),
        competing_hypotheses=False,
        has_terminal_findings=False,
        archive_failed=False,
    )
    assert "deterministic Checker unavailable" in no_checker
    assert "resource budget" not in no_checker

    # 2. Budget exhausted WITH Checker available -> does NOT blame missing Checker
    budget_only = _build_certainty_disclaimer(
        stop_code="INVESTIGATION_BUDGET_EXHAUSTED",
        stop_reason="Budget exhausted",
        unresolved_unknowns=(SimpleNamespace(status="OPEN", blocked_reason=None),),
        trace_events=(),
        observations=(),
        competing_hypotheses=False,
        has_terminal_findings=False,
        archive_failed=False,
    )
    assert "resource budget or turn/deadline limit exhausted" in budget_only
    assert "insufficient field evidence or unresolved critical unknowns" in budget_only
    assert "Checker unavailable" not in budget_only
    assert "without a deterministic Checker" not in budget_only

    # 3. Permission denied -> preserves permission limitation
    perm = _build_certainty_disclaimer(
        stop_code="ABSTAIN",
        stop_reason="READ_NOT_AUTHORIZED: ISP",
        unresolved_unknowns=(),
        trace_events=(
            {"kind": "verification_report", "payload": {"stop_reason": "ASSIGNMENT_REJECTED", "reason_codes": ["READ_NOT_AUTHORIZED"]}},
        ),
        observations=(SimpleNamespace(status=ObservationStatus.PERMISSION_DENIED, error_code="PERMISSION_DENIED", raw_archive_status="SKIPPED"),),
        competing_hypotheses=False,
        has_terminal_findings=False,
        archive_failed=False,
    )
    assert "read or verification permission denied" in perm
    assert "Checker unavailable" not in perm

    # 4. Multiple concurrent limitations -> all preserved
    multi = _build_certainty_disclaimer(
        stop_code="LLM_CALL_BUDGET_EXHAUSTED",
        stop_reason="LLM budget exhausted",
        unresolved_unknowns=(
            SimpleNamespace(status="BLOCKED", blocked_reason="CHECKER_UNAVAILABLE; UNSUPPORTED_SEMANTICS"),
            SimpleNamespace(status="OPEN", blocked_reason=None),
        ),
        trace_events=(),
        observations=(SimpleNamespace(status=ObservationStatus.FAILED, error_code="TIMEOUT", raw_archive_status="FAILED"),),
        competing_hypotheses=True,
        has_terminal_findings=False,
        archive_failed=True,
    )
    assert "predicate or verification capability unsupported" in multi
    assert "deterministic Checker unavailable" in multi
    assert "resource budget or turn/deadline limit exhausted" in multi
    assert "read or verification execution failed" in multi
    assert "insufficient field evidence or unresolved critical unknowns" in multi
    assert "multiple competing explanations remain unresolved" in multi
