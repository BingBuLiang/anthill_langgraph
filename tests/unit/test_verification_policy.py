import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    TruthValue,
)
from anthill.contracts.evidence import (
    ConfigPath,
    Coverage,
    EvaluationContext,
    EvidenceRecord,
    VersionAnchor,
)
from anthill.network.config_slicer import POLICY_NORMALIZER_ID, POLICY_NORMALIZER_VERSION
from anthill.network.frr import CONFIG_PARSER_VERSION, CONFIG_SEMANTIC_MODEL_VERSION
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyCheckResult,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.semantics import SemanticsProfile, SemanticsProfileRegistry

TIME = datetime(2026, 2, 1, tzinfo=UTC)
SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")
POLICY = "FROM-ISP"
#: P0 认证的 FRR 版本（已写入 shipped YAML，见 config/semantics/...yaml）。
PLATFORM_VERSION = "8.4_git"
CONFIG_DIGEST = "sha256:" + "a" * 64
CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
)

# 出厂 YAML 已认证该精确版本；测试里硬编码的版本必须与 YAML 一致。
PROFILE = SemanticsProfile.from_yaml(CONFIG_PATH)
assert PROFILE.platform_versions == (PLATFORM_VERSION,)
# 用一个未认证任何平台版本的副本演示“禁用 Profile”。
DISABLED_PROFILE = PROFILE.model_copy(update={"platform_versions": ()})

# A profile must be selected and pinned before the Checker runs.
EVALUATION = EvaluationContext(
    config_epoch="C1",
    state_epoch="S1",
    checker_model_version=POLICY_MODEL_VERSION,
)


def _fact(sequence, action, match_name, **updates) -> dict:
    fact = {
        "kind": "route_map_sequence",
        "device": "CE",
        "route_map": POLICY,
        "sequence": sequence,
        "policy_sequences": [5, 10, 20],
        "action": action,
        "match": {"kind": "PREFIX_LIST_REF", "name": match_name} if match_name else None,
        "vrf": "default",
        "afi_safi": "ipv4",
        "stage": "bgp_import",
        "normalization_complete": True,
        "unsupported_features": [],
        "platform_version": PLATFORM_VERSION,
    }
    fact.update(updates)
    return fact


def seq_record(
    sequence: int,
    action: str,
    match_name: str | None,
    *,
    evidence_id: str | None = None,
    observation_id: str = "config-read",
    digest: str = CONFIG_DIGEST,
    **updates,
) -> EvidenceRecord:
    """真实 Slicer 形状的 route-map 序列配置证据（EXPLICIT_CONFIG）。"""
    return EvidenceRecord(
        evidence_id=evidence_id or f"policy-f1-{sequence}",
        observation_id=observation_id,
        case_id="case",
        subject_key=SCOPE.subject_key(POLICY),
        fact=_fact(sequence, action, match_name, **updates),
        coverage=Coverage(
            domain=SCOPE.subject_key(POLICY) + f"/sequence:{sequence}",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=digest,
        capability="READ_DEVICE_CONFIG",
        source_span=ConfigPath(
            blocks=(), section="bgp", view="bgpd", line_start=1, line_end=1,
            raw_line_start=1, raw_line_end=1,
        ),
    )


def prefix_record(
    name: str,
    entries: list[dict],
    *,
    evidence_id: str | None = None,
    observation_id: str = "config-read",
    digest: str = CONFIG_DIGEST,
    **updates,
) -> EvidenceRecord:
    """真实 Slicer 形状的 prefix-list 配置证据（EXPLICIT_CONFIG）。"""
    fact = {
        "kind": "prefix_list",
        "device": "CE",
        "name": name,
        "afi_safi": "ipv4",
        "entries": entries,
        "normalization_complete": True,
        "unsupported_features": [],
        "platform_version": PLATFORM_VERSION,
    }
    fact.update(updates)
    return EvidenceRecord(
        evidence_id=evidence_id or f"prefix-list:{name}",
        observation_id=observation_id,
        case_id="case",
        subject_key=json.dumps(["PREFIX_LIST", SCOPE.device, name], separators=(",", ":")),
        fact=fact,
        coverage=Coverage(
            domain=f"CE/default/prefix-list:{name}",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=digest,
        capability="READ_DEVICE_CONFIG",
        source_span=ConfigPath(
            blocks=(), section="bgp", view="bgpd", line_start=1, line_end=1,
            raw_line_start=1, raw_line_end=1,
        ),
    )


def f1_records(
    *,
    observation_id: str = "config-read",
    digest: str = CONFIG_DIGEST,
) -> tuple[EvidenceRecord, ...]:
    """FROM-ISP import 闭包的完整 per-object 配置证据（3 序列 + P/Q 前缀表）。"""
    return (
        seq_record(5, "DENY", "P", observation_id=observation_id, digest=digest),
        seq_record(10, "PERMIT", "P", observation_id=observation_id, digest=digest),
        seq_record(20, "PERMIT", "Q", observation_id=observation_id, digest=digest),
        prefix_record(
            "P",
            [{"sequence": 5, "action": "PERMIT", "prefix": "10.10.10.0/24"}],
            observation_id=observation_id,
            digest=digest,
        ),
        prefix_record(
            "Q",
            [{"sequence": 5, "action": "PERMIT", "prefix": "10.20.20.0/24"}],
            observation_id=observation_id,
            digest=digest,
        ),
    )


def check(
    records: tuple[EvidenceRecord, ...],
    prefix: str = "10.10.10.0/24",
    *,
    expected: str = "DENY",
    scope: PolicyScope = SCOPE,
    evaluation: EvaluationContext = EVALUATION,
    profile: SemanticsProfile = PROFILE,
) -> PolicyCheckResult:
    return check_policy_evaluates_to(
        scope,
        PolicyEvaluatesToArgs.model_validate(
            {"policy_name": POLICY, "input_prefix": prefix, "expected_action": expected}
        ),
        EvidenceBundle("case", records),
        evaluation.model_copy(update={
            "semantics_profile_id": profile.profile_id, "semantics_profile_digest": profile.digest
        }),
        profile=profile,
    )


def evaluate(
    records: tuple[EvidenceRecord, ...],
    prefix: str = "10.10.10.0/24",
    *,
    expected: str = "DENY",
    scope: PolicyScope = SCOPE,
    evaluation: EvaluationContext = EVALUATION,
    profile: SemanticsProfile = PROFILE,
) -> PolicyCheckResult:
    return check(
        records,
        prefix,
        expected=expected,
        scope=scope,
        evaluation=evaluation,
        profile=profile,
    )


@pytest.mark.parametrize(
    ("prefix", "action", "sequence"),
    [
        ("10.10.10.0/24", "DENY", 5),
        ("10.20.20.0/24", "PERMIT", 20),
        ("10.10.10.0/25", "DENY", None),
        ("10.10.10.10/32", "DENY", None),
    ],
)
def test_f1_route_map_orders_entries_and_checks_exact_prefixes(prefix, action, sequence) -> None:
    result = evaluate(f1_records(), prefix)

    assert result.actual_action == action
    assert result.matched_sequence == sequence
    # 证据引用必须覆盖用到的全部片段：3 条 route-map 序列 + 2 张 prefix-list。
    assert result.evidence_refs == (
        "policy-f1-10",
        "policy-f1-20",
        "policy-f1-5",
        "prefix-list:P",
        "prefix-list:Q",
    )
    assert result.predicate_truth is (TruthValue.TRUE if action == "DENY" else TruthValue.FALSE)


def test_prefix_list_deny_skips_rule_and_next_matching_route_map_rule_can_permit() -> None:
    records = list(f1_records())
    # P 表 deny：5 / 10 被跳过；Q 不匹配输入前缀；25 无 match → PERMIT。
    records[3] = prefix_record(
        "P", [{"sequence": 5, "action": "DENY", "prefix": "10.10.10.0/24"}]
    )
    records.append(seq_record(25, "PERMIT", None))
    for record in records:
        if record.fact["kind"] == "route_map_sequence":
            record.fact["policy_sequences"] = [5, 10, 20, 25]

    result = evaluate(tuple(records))

    assert result.actual_action == "PERMIT"
    assert result.matched_sequence == 25


def test_missing_list_is_reported_even_when_an_earlier_entry_would_match() -> None:
    records = [record for record in f1_records() if record.fact.get("name") != "Q"]

    result = evaluate(tuple(records))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert result.missing_facts == ("prefix-list:Q",)
    assert result.actual_action is None


def test_partial_prefix_list_cannot_satisfy_the_full_closure() -> None:
    # P 存在但未确认闭口（normalization_complete=False）→ 不是“找不到”，而是闭包未确认。
    records = [
        seq_record(5, "DENY", "P"),
        seq_record(10, "PERMIT", "P"),
        seq_record(20, "PERMIT", "Q"),
        prefix_record(
            "P",
            [{"sequence": 5, "action": "PERMIT", "prefix": "10.10.10.0/24"}],
            normalization_complete=False,
        ),
        prefix_record(
            "Q",
            [{"sequence": 5, "action": "PERMIT", "prefix": "10.20.20.0/24"}],
        ),
    ]

    result = evaluate(tuple(records))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert result.missing_facts == ("prefix-list:P",)


@pytest.mark.parametrize(
    "rule_update",
    [
        {"action": "REJECT"},
        {"call": "ANOTHER-POLICY"},
        {"on_match": "next"},
        {"set": {"local_preference": 100}},
        {"match": {"kind": "match community", "name": "red"}},
        {"match": {"kind": "match as-path", "name": "transit"}},
    ],
)
def test_unsupported_or_ambiguous_later_rule_blocks_the_entire_policy(rule_update) -> None:
    records = list(f1_records())
    # 序列 5 携带未识别子句；绝不静默忽略后裁决。
    records[0] = seq_record(5, "DENY", "P")
    records[0].fact.update(rule_update)

    result = evaluate(tuple(records))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.actual_action is None


def test_duplicate_sequence_is_unsupported() -> None:
    # 同一策略出现两个相同序号 → PolicySnapshot 无法建立有序闭包 → UNSUPPORTED。
    records = list(f1_records())
    records[1] = seq_record(5, "PERMIT", "P")

    result = evaluate(tuple(records))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"


@pytest.mark.parametrize("version", ["9.0.0", "10.6.1"])
def test_unapproved_versions_are_unsupported(version) -> None:
    records = [record.model_copy(deep=True) for record in f1_records()]
    for record in records:
        record.fact["platform_version"] = version

    assert evaluate(tuple(records)).reason_code == "UNSUPPORTED_SEMANTICS"


def test_shipped_profile_approves_no_platform_version() -> None:
    assert DISABLED_PROFILE.platform_versions == ()
    result = evaluate(f1_records(), profile=DISABLED_PROFILE)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"


def test_checker_rejects_another_platform_even_with_a_valid_pin() -> None:
    result = evaluate(f1_records(), profile=PROFILE.model_copy(update={"platform": "other"}))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"


def test_profile_resolution_rejects_wrong_pin_outside_evaluation_context() -> None:
    registry = SemanticsProfileRegistry((PROFILE,))
    for profile_id, digest in (
        (PROFILE.profile_id, "sha256:" + "b" * 64),
        ("other.profile", PROFILE.digest),
    ):
        result = registry.resolve(
            platform=PROFILE.platform,
            platform_version=PROFILE.platform_versions[0],
            parser_version=PROFILE.parser.parser_versions[0],
            predicate="POLICY_EVALUATES_TO",
            afi_safi="ipv4",
            stage="bgp_import",
            model_version=POLICY_MODEL_VERSION,
            pinned_profile_id=profile_id,
            pinned_digest=digest,
        )
        assert result.profile is None
        assert result.reason_code == "PROFILE_PIN_MISMATCH"


def test_snapshot_provenance_is_pinned_by_slicer_constants() -> None:
    # 归一化器身份由 Slicer 常量声明，装配快照只接受 Profile 认可的 normalizer。
    assert PROFILE.parser.normalizer_id == POLICY_NORMALIZER_ID
    assert POLICY_NORMALIZER_VERSION in PROFILE.parser.normalizer_versions

    result = evaluate(f1_records())

    assert result.predicate_truth is TruthValue.TRUE
    assert result.evidence_refs  # 快照装配成功即 provenance 成立


def test_incomplete_normalization_is_unknown() -> None:
    records = [record.model_copy(deep=True) for record in f1_records()]
    for record in records:
        record.fact["normalization_complete"] = False

    result = evaluate(tuple(records))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "INCOMPLETE_POLICY_SNAPSHOT"


def test_conflicting_snapshots_are_ambiguous() -> None:
    # 两份不同观测/摘要的完整闭包都能满足 → 不应选择其一，报歧义。
    other = f1_records(observation_id="config-read-2", digest="sha256:" + "b" * 64)

    result = check(f1_records() + other)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "AMBIGUOUS_POLICY_SNAPSHOT"


def test_unsupported_prefix_length_range_and_stage_are_rejected() -> None:
    records = list(f1_records())
    records[3] = prefix_record(
        "P", [{"sequence": 5, "action": "PERMIT", "prefix": "10.10.10.0/24", "le": 32}]
    )

    assert evaluate(tuple(records)).reason_code == "UNSUPPORTED_SEMANTICS"
    assert (
        evaluate(f1_records(), scope=SCOPE.model_copy(update={"stage": "loc_rib"})).reason_code
        == "UNSUPPORTED_SEMANTICS"
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"case_id": "other"},
        {"subject_key": SCOPE.model_copy(update={"vrf": "blue"}).subject_key(POLICY)},
        {"origin": EvidenceOrigin.OBSERVED_STATE},
        {"parser_version": "old-parser"},
        {
            "coverage": Coverage(
                domain="CE/default/ipv4/bgp_import/route-map:FROM-ISP",
                completeness=CoverageCompleteness.PARTIAL,
                negative_proof=NegativeProofStatus.OPEN_WORLD,
            )
        },
    ],
)
def test_stale_or_incomplete_config_cannot_prove_policy_action(updates) -> None:
    records = tuple(record.model_copy(deep=True, update=updates) for record in f1_records())

    result = evaluate(records)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_POLICY_SNAPSHOT"
    assert result.actual_action is None


def test_single_deny_line_and_wrong_target_time_cannot_prove_denial() -> None:
    bare = EvidenceRecord(
        evidence_id="raw-line",
        observation_id="config-read",
        case_id="case",
        subject_key=SCOPE.subject_key(POLICY),
        fact={"raw": "route-map FROM-ISP deny 5"},
        coverage=Coverage(
            domain=SCOPE.subject_key(POLICY),
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=CONFIG_DIGEST,
    )

    assert evaluate((bare,)).predicate_truth is TruthValue.UNKNOWN
    assert (
        evaluate(
            f1_records(),
            evaluation=EVALUATION.model_copy(
                update={
                    "target_time": TIME + timedelta(seconds=10),
                }
            ),
        ).reason_code
        == "MISSING_POLICY_SNAPSHOT"
    )


def test_normalizer_reported_unsupported_features_are_preserved_in_the_result() -> None:
    records = list(f1_records())
    records[0] = seq_record(5, "DENY", "P", unsupported_features=["on-match goto 20"])

    result = evaluate(tuple(records))

    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.unresolved_reason and "on-match goto 20" in result.unresolved_reason


def test_runtime_rejects_claimed_policy_action_with_a_missing_sequence() -> None:
    from anthill.contracts.claims import AtomicClaim
    from anthill.contracts.errors import ContractViolation
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.capabilities import containerlab_capabilities
    from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
    from anthill.verification.requirements import (
        EvidenceRequirementPlan,
        EvidenceRequirementResolver,
    )

    ledger = InMemoryEvidenceLedger()
    records = [record for record in f1_records() if record.fact.get("sequence") != 5]
    for record in records:
        ledger.append_once(record)

    def incomplete_checker(*_):
        return PolicyCheckResult(
            predicate_truth=TruthValue.TRUE,
            positive_evidence_refs=tuple(record.evidence_id for record in records),
            actual_action="DENY",
        )

    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(containerlab_capabilities()),
        ledger=ledger, store=store, parser_versions=frozenset({CONFIG_PARSER_VERSION}),
        checkers={PROFILE.implementation.evaluator_id: incomplete_checker},
        profiles=SemanticsProfileRegistry((PROFILE,)),
    )
    claim = AtomicClaim.model_validate({
        "predicate": "POLICY_EVALUATES_TO",
        "subject": {"object_type": "ROUTING_POLICY", "identity": {
            **SCOPE.model_dump(), "policy_name": POLICY,
        }},
        "args": {
            "policy_name": POLICY, "input_prefix": "10.10.10.0/24", "expected_action": "DENY",
        },
        "scope": {"device": SCOPE.device},
    })
    evaluation = EVALUATION.model_copy(update={
        "semantics_profile_id": PROFILE.profile_id, "semantics_profile_digest": PROFILE.digest,
    })
    with pytest.raises(ContractViolation, match="ungrounded policy"):
        runtime.verify(
            claim, evaluation, case_id="case", claim_id="claim",
            requirements=EvidenceRequirementPlan(),
        )
    assert not store.all()
