r"""P0-3：一次配置观测派生多条 EXPLICIT_CONFIG 证据（多证据生产验收，7 条）。

原料走**真实装配**：`tests/fixtures/config_evidence.py` 用生产解析器
（`compile_read` / `parse_read`）把镜像回显编成载荷，再经
`containerlab_capabilities()` + `ObservationInterpreter` 派生记录；
**测试不手造 `EvidenceRecord`**。

守护的 P0 不变量（对应验收矩阵“多证据生产”）：

| # | 判据 |
|---|------|
| P1 | 一次观测派生 10 条 EXPLICIT_CONFIG（1 bgp_peer + 2 绑定 + 4 序列 + 3 前缀表） |
| P2 | `evidence_id` 稳定、可观测定界、逐对象互异、幂等 |
| P3 | 逐对象 `subject_key` / `coverage_domain` 与 §4.7 三者映射一致 |
| P4 | `source_span` 双行号 = banner_offset 恒定偏移（每一条记录） |
| P5 | `source_config_digest` = sha256:<64hex>，覆盖剥离 banner 后的正文，全记录同值 |
| P6 | `fact` 只放结构化事实，绝不复制配置正文 |
| P7 | 整链（观测→切片→Checker）真实装配：FROM-ISP 导入策略闭包产出正确动作 |
"""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
)
from anthill.contracts.evidence import EvaluationContext
from anthill.network.config_slicer import ConfigSliceKind
from anthill.network.frr import CONFIG_PARSER_VERSION
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.semantics import SemanticsProfile

# 共享生产链路原料（tests/fixtures 为命名空间包，无 __init__）。
sys.path.append(str(Path(__file__).resolve().parents[1]))
from fixtures.config_evidence import (  # noqa: E402
    SAMPLE_BGP_RAW,
    produce_sample_records,
    sample_config_payload,
)

CASE = "case-cfg"
OBS = "obs:cfg:bgp:1"
PROFILE = SemanticsProfile.from_yaml(
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
)
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version=POLICY_MODEL_VERSION
)
SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")


@pytest.fixture
def records():
    return produce_sample_records(case_id=CASE, observation_id=OBS)


def expected_kinds() -> dict[str, int]:
    return {
        ConfigSliceKind.BGP_PEER.value: 1,
        ConfigSliceKind.PEER_POLICY_BINDING.value: 2,
        ConfigSliceKind.ROUTE_MAP_SEQUENCE.value: 4,
        ConfigSliceKind.PREFIX_LIST.value: 3,
    }


def check(records, prefix, expected):
    """真实 Checker 装配：把切片记录拼成策略闭包并求值。"""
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
        EVALUATION,
        profile=PROFILE,
        polarity=AssertionPolarity.NEGATIVE,
    )


# --------------------------------------------------------------------------- #
# P1 一次观测派生多条证据
# --------------------------------------------------------------------------- #


def test_p1_one_observation_produces_multi_explicit_config(records) -> None:
    payload = sample_config_payload()
    assert len(payload["raw_lines"]) == 38  # 与真实 CE 回显一致（e2e 守护）
    assert len(records) == 10

    kinds: dict[str, int] = {}
    for record in records:
        kinds[record.fact["kind"]] = kinds.get(record.fact["kind"], 0) + 1
        assert record.observation_id == OBS
        assert record.case_id == CASE
        assert record.origin is EvidenceOrigin.EXPLICIT_CONFIG
        assert record.parser_version == CONFIG_PARSER_VERSION

    assert kinds == expected_kinds()


# --------------------------------------------------------------------------- #
# P2 evidence_id 稳定 / 观测定界 / 逐对象互异 / 幂等
# --------------------------------------------------------------------------- #


def test_p2_evidence_id_is_stable_observation_scoped_and_idempotent(records) -> None:
    prefix = f"ev:{OBS}:device-config:"
    for record in records:
        assert record.evidence_id.startswith(prefix), record.evidence_id
        digest_part = record.evidence_id.removeprefix(prefix)
        assert len(digest_part) == 16  # H(obs, kind, locator, normalizedFact) 截断
    assert len({record.evidence_id for record in records}) == 10

    # 幂等：同一观测重复解释 → 完全相同的 evidence_id 集合。
    again = produce_sample_records(case_id=CASE, observation_id=OBS)
    assert {record.evidence_id for record in again} == {r.evidence_id for r in records}


# --------------------------------------------------------------------------- #
# P3 逐对象 subject_key / coverage_domain
# --------------------------------------------------------------------------- #


def test_p3_per_object_subject_keys_and_coverage_domains(records) -> None:
    policy_keys = {
        record.subject_key
        for record in records
        if record.fact["kind"] == "route_map_sequence"
    }
    # 1 条绑定（neighbor ... in）→ FROM-ISP import；1 条绑定（neighbor ... out）→
    # TO-ISP export：两条策略各有其作用域主体键，互不顶替。
    assert policy_keys == {
        json.dumps(
            ["ROUTING_POLICY", "CE", "default", "ipv4", "bgp_import", "FROM-ISP"],
            separators=(",", ":"),
        ),
        json.dumps(
            ["ROUTING_POLICY", "CE", "default", "ipv4", "bgp_export", "TO-ISP"],
            separators=(",", ":"),
        ),
    }

    # 按策略/阶段分组计数：FROM-ISP import 3 条序列 + TO-ISP export 1 条序列。
    from collections import Counter

    grouped = Counter((record.subject_key, record.fact["sequence"]) for record in records
                      if record.fact["kind"] == "route_map_sequence")
    assert len(grouped) == 4

    pl_names = {
        record.fact["name"]
        for record in records
        if record.fact["kind"] == "prefix_list"
    }
    assert pl_names == {"CLIENT", "P", "Q"}
    for record in records:
        if record.fact["kind"] == "prefix_list":
            assert record.subject_key == json.dumps(
                ["PREFIX_LIST", "CE", record.fact["name"]], separators=(",", ":")
            )
        # 每个切片都有非空的覆盖域（§4.7 Coverage Domain）。
        assert record.coverage.domain
        assert record.coverage.completeness is CoverageCompleteness.COMPLETE


# --------------------------------------------------------------------------- #
# P4 source_span 双行号 banner 偏移恒定
# --------------------------------------------------------------------------- #


def test_p4_source_span_preserves_banner_offset_invariant(records) -> None:
    banner_offset = sample_config_payload()["banner_offset"]
    assert banner_offset == 3
    for record in records:
        span = record.source_span
        assert span is not None
        assert span.raw_line_start - span.line_start == banner_offset
        assert span.raw_line_end - span.line_end == banner_offset
        assert 1 <= span.line_start <= span.line_end <= 38


# --------------------------------------------------------------------------- #
# P5 source_config_digest 覆盖剥离 banner 后的正文
# --------------------------------------------------------------------------- #


def test_p5_source_config_digest_covers_stripped_body(records) -> None:
    payload = sample_config_payload()
    body = "\n".join(payload["raw_lines"])
    expected = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert expected == payload["source_config_digest"]

    digests = {record.source_config_digest for record in records}
    assert digests == {expected}
    assert expected.startswith("sha256:")
    assert len(expected) == len("sha256:") + 64

    # 与含 banner 的原始回显摘要不同：确认只覆盖剥离 banner 后的正文。
    raw_digest = hashlib.sha256(SAMPLE_BGP_RAW).hexdigest()
    assert expected != "sha256:" + raw_digest


# --------------------------------------------------------------------------- #
# P6 fact 只放结构化语义，不复制配置正文
# --------------------------------------------------------------------------- #


def test_p6_facts_are_structured_and_never_copy_config_body(records) -> None:
    for record in records:
        assert "route-map FROM-ISP deny 5" not in json.dumps(
            record.fact, ensure_ascii=False
        )
        assert "neighbor 192.0.2.6" not in json.dumps(record.fact, ensure_ascii=False)
        assert "prefix-list P seq 5" not in json.dumps(record.fact, ensure_ascii=False)

    seq = [r for r in records if r.fact["kind"] == "route_map_sequence"]
    assert {r.fact["sequence"] for r in seq} == {5, 10, 20}
    assert {r.fact["action"] for r in seq} == {"DENY", "PERMIT"}
    pl = {r.fact["name"]: r.fact["entries"] for r in records if r.fact["kind"] == "prefix_list"}
    assert pl["P"][0]["prefix"] == "10.10.10.0/24"


# --------------------------------------------------------------------------- #
# P7 整链真实装配：Checker 从切片装配出策略闭包并求值
# --------------------------------------------------------------------------- #


def test_p7_real_chain_assembles_policy_closure_and_evaluates(records) -> None:
    deny = check(records, "10.10.10.0/24", expected="DENY")
    assert deny.predicate_truth.value == "TRUE"
    assert deny.actual_action == "DENY"
    assert deny.matched_sequence == 5
    # 证据引用必须覆盖整个闭包：3 条 FROM-ISP 序列 + 引用的 P/Q 前缀表。
    seq_ids = {
        r.evidence_id
        for r in records
        if r.fact["kind"] == "route_map_sequence"
        and r.fact["route_map"] == "FROM-ISP"
    }
    assert len(seq_ids) == 3
    assert set(deny.evidence_refs) >= seq_ids
    # 引用的 P / Q 前缀表（其 evidence_id 是哈希形状，非可读名）必须进入闭包引用；
    # CLIENT 属于 TO-ISP 导出闭包，不该渗进 FROM-ISP 导入裁决的引用集。
    pl_ids = {
        r.evidence_id
        for r in records
        if r.fact["kind"] == "prefix_list" and r.fact["name"] in {"P", "Q"}
    }
    assert pl_ids <= set(deny.evidence_refs)
    client_id = next(
        r.evidence_id
        for r in records
        if r.fact["kind"] == "prefix_list" and r.fact["name"] == "CLIENT"
    )
    assert client_id not in set(deny.evidence_refs)

    permit = check(records, "10.20.20.0/24", expected="DENY")
    assert permit.actual_action == "PERMIT"
    assert permit.matched_sequence == 20
