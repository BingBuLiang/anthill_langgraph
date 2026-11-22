r"""Step 2 / 2-0 契约微调的回归测试。

本轮只冻结**类型边界**，不实现配置读取、Parser 或 Checker。这些用例钉住
评审里最容易被"保存了字段"冒充"字段参与了裁决"的六条边界：

1. `ConfigPath` 的双行号与恒定 banner 偏移（人工复核能回到原始回显）；
2. `EvidenceRecord` 的两个新字段是**可选增强**，历史证据不重算、不重解释；
3. `source_config_digest` 格式唯一（规范化正文的 `sha256:<64hex>`）；
4. `config_facts_can_be_combined` 真正让 Digest 参与裁决，且 `None` 不通配；
5. 组合判据与 `assess_joint_applicability` **职责不同**（后者强制同主体）；
6. Digest 不等只表示"不可组合"，绝不是 `INCONSISTENT`。
"""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.evidence import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.applicability import (
    EvidenceApplicability,
    assess_joint_applicability,
    config_facts_can_be_combined,
)

_CASE = "case-2-0"
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_OBS = "obs:ce:running-config:bgp:1"


def _config_path(**overrides: object) -> ConfigPath:
    body: dict[str, object] = {
        "blocks": ("router bgp 65010", "address-family ipv4 unicast"),
        "section": "bgp",
        "view": "bgpd",
        # 规范化正文第 8 行；原始输出前面有 3 行 banner → 第 11 行。
        "line_start": 8,
        "line_end": 8,
        "raw_line_start": 11,
        "raw_line_end": 11,
    }
    body.update(overrides)
    return ConfigPath(**body)


def _evidence(
    *,
    evidence_id: str = "ev:1",
    observation_id: str = _OBS,
    subject_key: str = '["BGP_PEER","CE","default","ipv4-unicast","192.0.2.6"]',
    digest: str | None = _DIGEST_A,
    config_epoch: str = "clab:ebgp-evidence-p0:docker",
    case_id: str = _CASE,
    source_span: ConfigPath | None = None,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=case_id,
        subject_key=subject_key,
        fact={"policy_name": "FROM-ISP"},
        coverage=Coverage(
            domain="CE/default/ipv4-unicast/192.0.2.6/import/route-map-binding",
            completeness=CoverageCompleteness.COMPLETE,
            # 配置读取恒 OPEN_WORLD：COMPLETE + OPEN_WORLD 不是矛盾。
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(
            observed_at=datetime(2026, 11, 22, 10, 0, tzinfo=UTC),
            config_epoch=config_epoch,
            state_epoch=None,
        ),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        capability="READ_DEVICE_CONFIG",
        parser_version="containerlab-frr-v1",
        semantic_model_version="frr-config-binding-v1",
        source_span=source_span,
        source_config_digest=digest,
    )


# ---------------------------------------------------------------------------
# ConfigPath：来源片段与双行号
# ---------------------------------------------------------------------------


def test_config_path_raw_lines_point_into_original_observation() -> None:
    path = _config_path(line_start=8, line_end=9, raw_line_start=11, raw_line_end=12)

    # 两套行号都保留：解析器用规范化正文行号，人工复核用原始输出行号。
    assert (path.line_start, path.line_end) == (8, 9)
    assert (path.raw_line_start, path.raw_line_end) == (11, 12)
    assert path.raw_line_start - path.line_start == 3
    assert path.blocks[-1] == "address-family ipv4 unicast"
    assert path.section == "bgp" and path.view == "bgpd"


@pytest.mark.parametrize(
    "overrides",
    [
        {"raw_line_end": 13},  # 尾部偏移 4，与头部偏移 3 不一致
        {"raw_line_start": 12},  # 头部偏移 4，与尾部偏移 3 不一致
    ],
)
def test_config_path_requires_constant_banner_offset(overrides: dict[str, int]) -> None:
    base = {"line_start": 8, "line_end": 9, "raw_line_start": 11, "raw_line_end": 12}

    # 噪声若被混进正文中部，构造必须失败：不能产出一条定位不准的证据。
    with pytest.raises(ValidationError, match="banner offset"):
        _config_path(**{**base, **overrides})


@pytest.mark.parametrize(
    "overrides",
    [
        {"line_start": 10, "line_end": 9},
        {"raw_line_start": 13, "raw_line_end": 12},
        {"line_start": 0},
    ],
)
def test_config_path_rejects_invalid_line_ranges(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        _config_path(**overrides)


def test_source_span_carries_locator_not_raw_configuration_text() -> None:
    # 决定 5：raw_excerpt 不进契约；Checker 不得拿到原文做字符串判断。
    with pytest.raises(ValidationError):
        _config_path(raw_excerpt="neighbor 192.0.2.6 route-map FROM-ISP in")


# ---------------------------------------------------------------------------
# EvidenceRecord：可选增强，不复制权威字段
# ---------------------------------------------------------------------------


def test_historical_evidence_without_source_span_stays_valid() -> None:
    # 历史 BGP Route / Peer 证据没有这两个字段，默认值必须是 None。
    record = _evidence(digest=None, source_span=None)

    assert record.source_span is None
    assert record.source_config_digest is None
    # 权威字段仍只有一份，没有被新类型复制。
    assert record.coverage.negative_proof is NegativeProofStatus.OPEN_WORLD
    assert record.version.config_epoch is not None


def test_evidence_accepts_source_span_and_digest() -> None:
    record = _evidence(source_span=_config_path())

    assert record.source_span == _config_path()
    assert record.source_config_digest == _DIGEST_A


@pytest.mark.parametrize("bad", ["md5:abc", "sha256:ABC", "sha256:" + "a" * 63, ""])
def test_source_config_digest_has_one_stable_definition(bad: str) -> None:
    # 同一个字段只能有一种稳定定义：规范化正文的 sha256:<64hex>。
    with pytest.raises(ValidationError):
        _evidence(digest=bad)


# ---------------------------------------------------------------------------
# config_facts_can_be_combined：Digest 真正参与裁决
# ---------------------------------------------------------------------------


def test_config_facts_from_one_observation_and_digest_can_be_combined() -> None:
    peer_fact = _evidence(evidence_id="ev:1", subject_key="peer-config")
    binding_fact = _evidence(evidence_id="ev:2", subject_key="route-map-binding")

    assert config_facts_can_be_combined(peer_fact, binding_fact) is True


def test_config_facts_from_different_observations_cannot_be_combined() -> None:
    # 即使 Digest 相同，也必须来自同一份 Snapshot。
    left = _evidence(observation_id=_OBS)
    right = _evidence(observation_id="obs:ce:running-config:bgp:2")

    assert config_facts_can_be_combined(left, right) is False


def test_same_epoch_different_digest_cannot_be_combined() -> None:
    # 修正 1 的场景：同一部署内 10:00 与 10:05 改了配置，config_epoch 不变。
    left = _evidence(digest=_DIGEST_A)
    right = _evidence(digest=_DIGEST_B, evidence_id="ev:2")

    assert left.version.config_epoch == right.version.config_epoch
    assert config_facts_can_be_combined(left, right) is False


def test_config_facts_from_different_cases_cannot_be_combined() -> None:
    left = _evidence()
    right = _evidence(evidence_id="ev:2", case_id="case-other")

    assert config_facts_can_be_combined(left, right) is False


@pytest.mark.parametrize(
    "left_digest,right_digest",
    [(None, _DIGEST_A), (_DIGEST_A, None), (None, None)],
)
def test_missing_digest_is_not_a_wildcard(
    left_digest: str | None, right_digest: str | None
) -> None:
    left = _evidence(digest=left_digest)
    right = _evidence(evidence_id="ev:2", digest=right_digest)

    # None 表示"未声明"，不能解释成"与任意配置兼容"。
    assert config_facts_can_be_combined(left, right) is False


def test_combination_does_not_require_same_subject_key() -> None:
    # 配置组合天然是不同主体（Peer 配置 / Route-map 定义 / Prefix-list）。
    peer_fact = _evidence(subject_key="peer-config")
    binding_fact = _evidence(evidence_id="ev:2", subject_key="route-map-binding")

    assert peer_fact.subject_key != binding_fact.subject_key
    assert config_facts_can_be_combined(peer_fact, binding_fact) is True


def test_combination_is_not_assess_joint_applicability() -> None:
    # 实测：assess_joint_applicability 强制同 subject_key，不能拿来组合配置事实。
    peer_fact = _evidence(subject_key="peer-config")
    binding_fact = _evidence(evidence_id="ev:2", subject_key="route-map-binding")

    assert (
        assess_joint_applicability(peer_fact, binding_fact)
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert config_facts_can_be_combined(peer_fact, binding_fact) is True


def test_digest_inequality_is_not_inconsistency() -> None:
    # Digest 是来源快照身份，不是全局等价判据。返回 False 只表示"不可组合"，
    # 绝不签发冲突结论；两条记录仍是各自有效的 EvidenceRecord。
    left = _evidence(digest=_DIGEST_A)
    right = _evidence(evidence_id="ev:2", digest=_DIGEST_B)

    assert config_facts_can_be_combined(left, right) is False
    assert left.evidence_id != right.evidence_id
    assert left.fact == right.fact  # 相同事实可以来自不同快照，不构成矛盾
    assert left.origin is EvidenceOrigin.EXPLICIT_CONFIG
    assert right.origin is EvidenceOrigin.EXPLICIT_CONFIG
