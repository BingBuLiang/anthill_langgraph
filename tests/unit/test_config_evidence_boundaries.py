r"""P0-4：语义与安全边界（7 条）。

沿用 `test_config_evidence_production.py` 的真实生产链路（Slicer → Interpreter 派生
记录，**不手造**），在真实切片基础上施加**最小扰动**，验证 Checker 对失真输入的
闭合行为：

| # | 场景 | 期望 |
|---|------|------|
| B1 | 配置不完整（normalization_complete=False） | INCOMPLETE_POLICY_SNAPSHOT → UNKNOWN |
| B2 | 跨快照的满足候选（不同观测/摘要） | AMBIGUOUS_POLICY_SNAPSHOT → UNKNOWN |
| B3 | 未建模子句显式告警 | UNSUPPORTED_SEMANTICS → UNKNOWN（不静默忽略） |
| B4 | 引用 prefix-list 缺失 | MISSING_PREFIX_LIST → UNKNOWN |
| B5 | 平台版本未经认证 | UNSUPPORTED_SEMANTICS → UNKNOWN |
| B6 | 出厂档未认证任何版本 | UNKNOWN |
| B7 | 跨 Case 复用 | MISSING_POLICY_SNAPSHOT → UNKNOWN |
"""

import json
import sys
from pathlib import Path

import pytest

from anthill.contracts.enums import TruthValue
from anthill.contracts.evidence import EvaluationContext
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.semantics import SemanticsProfile

sys.path.append(str(Path(__file__).resolve().parents[1]))
from fixtures.config_evidence import produce_sample_records  # noqa: E402

CASE = "case-cfg"
OBS = "obs:cfg:bgp:1"
PROFILE = SemanticsProfile.from_yaml(
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
)
#: 出厂档本地副本：清空已认证平台版本 = 禁用档。
DISABLED_PROFILE = PROFILE.model_copy(update={"platform_versions": ()})
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version=POLICY_MODEL_VERSION
)
SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")


@pytest.fixture
def records():
    return produce_sample_records(case_id=CASE, observation_id=OBS)


def _seq_records(records):
    """FROM-ISP import 闭包的 3 条 route-map 序列记录。"""
    key = json.dumps(
        ["ROUTING_POLICY", "CE", "default", "ipv4", "bgp_import", "FROM-ISP"],
        separators=(",", ":"),
    )
    return [r for r in records if r.fact["kind"] == "route_map_sequence" and r.subject_key == key]


def _pl(records, name):
    return next(r for r in records if r.fact["kind"] == "prefix_list" and r.fact["name"] == name)


def check(records, prefix="10.10.10.0/24", *, expected="DENY", profile=PROFILE):
    return check_policy_evaluates_to(
        SCOPE,
        PolicyEvaluatesToArgs.model_validate(
            {
                "policy_name": "FROM-ISP",
                "input_prefix": prefix,
                "expected_action": expected,
            }
        ),
        EvidenceBundle(CASE, records),
        EVALUATION.model_copy(update={
            "semantics_profile_id": profile.profile_id, "semantics_profile_digest": profile.digest
        }),
        profile=profile,
    )


# --------------------------------------------------------------------------- #
# B1 配置不完整：部分读取 ≠ 完整闭包
# --------------------------------------------------------------------------- #


def test_b1_incomplete_snapshot_is_unknown_not_decided(records) -> None:
    mutated = tuple(record.model_copy(deep=True) for record in records)
    for record in mutated:
        record.fact["normalization_complete"] = False

    result = check(mutated)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "INCOMPLETE_POLICY_SNAPSHOT"
    assert result.actual_action is None


# --------------------------------------------------------------------------- #
# B2 跨快照满足候选 → 歧义，不择其一
# --------------------------------------------------------------------------- #


def test_b2_candidates_across_two_snapshots_are_ambiguous(records) -> None:
    # 第二份“完整闭包”：同一策略/前缀表，但不同观测与不同配置摘要。
    other = tuple(
        record.model_copy(
            deep=True,
            update={
                "observation_id": "obs:cfg:bgp:2",
                "source_config_digest": "sha256:" + "b" * 64,
            },
        )
        for record in records
    )

    result = check(records + other)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "AMBIGUOUS_POLICY_SNAPSHOT"


# --------------------------------------------------------------------------- #
# B3 未建模子句显式告警，绝不静默忽略后裁决
# --------------------------------------------------------------------------- #


def test_b3_unsupported_clause_is_unknown_not_silent(records) -> None:
    mutated = tuple(record.model_copy(deep=True) for record in records)
    seq = _seq_records(mutated)
    assert any(record.fact["sequence"] == 5 for record in seq)
    seq5 = next(record for record in seq if record.fact["sequence"] == 5)
    seq5.fact["unsupported_features"] = ["on-match goto 20"]

    result = check(mutated)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.actual_action is None
    assert result.unresolved_reason and "on-match goto 20" in result.unresolved_reason


# --------------------------------------------------------------------------- #
# B4 引用 prefix-list 缺失 → 整闭包不成立
# --------------------------------------------------------------------------- #


def test_b4_missing_referenced_prefix_list_is_unknown(records) -> None:
    q = _pl(records, "Q")
    trimmed = tuple(r for r in records if r.evidence_id != q.evidence_id)

    result = check(trimmed)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert "prefix-list:Q" in (result.missing_facts or ())
    assert result.actual_action is None


# --------------------------------------------------------------------------- #
# B5 平台版本未经认证
# --------------------------------------------------------------------------- #


def test_b5_unapproved_platform_version_is_unknown(records) -> None:
    mutated = tuple(record.model_copy(deep=True) for record in records)
    for record in mutated:
        record.fact["platform_version"] = "9.9.9"

    result = check(mutated)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"


# --------------------------------------------------------------------------- #
# B6 出厂档未认证任何平台版本
# --------------------------------------------------------------------------- #


def test_b6_disabled_profile_cannot_approve_closure(records) -> None:
    result = check(records, profile=DISABLED_PROFILE)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"


# --------------------------------------------------------------------------- #
# B7 跨 Case 证据不可复用
# --------------------------------------------------------------------------- #


def test_b7_cross_case_evidence_cannot_prove(records) -> None:
    stray = tuple(
        record.model_copy(deep=True, update={"case_id": "other-case"}) for record in records
    )

    result = check(stray)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_POLICY_SNAPSHOT"
    assert result.actual_action is None
