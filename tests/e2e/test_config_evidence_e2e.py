r"""真实 Containerlab + FRR 的 P0 配置证据闭环验收（6 条）。

默认跳过；设置 ``ANTHILL_LIVE_LAB=1`` 且 ``.env`` 指向已部署实验时才执行。
只做发现与只读查询（不部署、不改拓扑），沿 `test_live_containerlab.py` 既有模式。

每条用例都**显式区分真实与模拟**：

- **真实链**：`session.adapter().read(READ_DEVICE_CONFIG)` 从运行中的容器读到
  当前 `show running-config bgp` 回显，再经 `parse_device_config`（生产代码）剥离
  banner、计算摘要，Slicer 切片，`ObservationInterpreter` 派生 EXPLICIT_CONFIG；
- **模拟链**：`tests/fixtures/config_evidence.py` 用同一生产解析/切片/解释代码
  处理真实回显的注释化镜像。

两条链共享同一套裁决装配，因此产出必须一致——这验证“镜像忠实于真实回显”，
而不是在两个实现之间循环论证。

    ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_config_evidence_e2e.py -q
"""

import json
import os
import sys
from pathlib import Path

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import (
    AssertionPolarity,
    EvidenceOrigin,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.network import ReadRequest
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities
from anthill.network.environment import LabEnvironment
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver
from anthill.verification.semantics import SemanticsProfile

sys.path.append(str(Path(__file__).resolve().parents[1]))
from fixtures.config_evidence import produce_sample_records  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("ANTHILL_LIVE_LAB") != "1",
    reason="set ANTHILL_LIVE_LAB=1 with a deployed lab in .env",
)

PROFILE = SemanticsProfile.from_yaml(
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
)
SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")
CASE_ID = "e2e:config-evidence"


def make_claim(prefix: str = "10.10.10.0/24", *, expected: str = "DENY") -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.POLICY_EVALUATES_TO,
        subject=ObjectRef(
            object_type=ObjectType.ROUTING_POLICY,
            identity={
                "device": "CE",
                "vrf": "default",
                "afi_safi": "ipv4",
                "stage": "bgp_import",
                "policy_name": "FROM-ISP",
            },
        ),
        scope=ClaimScope(device="CE"),
        args={"policy_name": "FROM-ISP", "input_prefix": prefix, "expected_action": expected},
        polarity=AssertionPolarity.POSITIVE,
    )


async def read_real_config() -> tuple:
    """真实链：从运行中的容器读当前配置并派生 EXPLICIT_CONFIG 记录。"""
    environment = LabEnvironment.from_env()
    session = await environment.connect()
    obs = await session.adapter().read(
        ReadRequest(
            request_id="e2e:cfg:bgp",
            case_id=CASE_ID,
            device="CE",
            operation=READ_DEVICE_CONFIG,
            args={"section": "bgp"},
        )
    )
    assert obs.status.value == "SUCCEEDED"
    interpreter = ObservationInterpreter(containerlab_capabilities())
    observation = obs
    result = interpreter.interpret_result(observation.request, observation)
    return result.records


# --------------------------------------------------------------------------- #
# E1 真实链：一次观测派生多条 EXPLICIT_CONFIG
# --------------------------------------------------------------------------- #


async def test_e1_real_read_produces_multi_explicit_config() -> None:
    records = await read_real_config()

    assert len(records) == 10
    kinds: dict[str, int] = {}
    for record in records:
        assert record.origin is EvidenceOrigin.EXPLICIT_CONFIG
        kinds[record.fact["kind"]] = kinds.get(record.fact["kind"], 0) + 1
    assert kinds == {
        "bgp_peer": 1,
        "peer_policy_binding": 2,
        "route_map_sequence": 4,
        "prefix_list": 3,
    }


# --------------------------------------------------------------------------- #
# E2 真实链：摘要同值 + 双行号偏移 + 逐对象键
# --------------------------------------------------------------------------- #


async def test_e2_real_records_share_digest_span_and_object_keys() -> None:
    records = await read_real_config()

    digests = {record.source_config_digest for record in records}
    assert len(digests) == 1
    (digest,) = digests
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64

    # 双行号恒定偏移（真实 banner_offset == 3，见 test_live_read_device_config）。
    for record in records:
        span = record.source_span
        assert span is not None
        assert span.raw_line_start - span.line_start == 3
        assert span.raw_line_end - span.line_end == 3

    front_isp = sum(
        1
        for r in records
        if r.fact["kind"] == "route_map_sequence"
        and r.subject_key
        == json.dumps(
            ["ROUTING_POLICY", "CE", "default", "ipv4", "bgp_import", "FROM-ISP"],
            separators=(",", ":"),
        )
    )
    assert front_isp == 3
    assert len({record.subject_key for record in records}) >= 6


# --------------------------------------------------------------------------- #
# E3 真实链：需求规划认为整闭包已齐
# --------------------------------------------------------------------------- #


async def test_e3_requirement_plan_sees_complete_closure() -> None:
    records = await read_real_config()
    resolver = EvidenceRequirementResolver(containerlab_capabilities())
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)

    plan = resolver.resolve(
        make_claim(),
        EvaluationContext(
            config_epoch="C1",
            state_epoch="S1",
            checker_model_version=POLICY_MODEL_VERSION,
        ),
        case_id=CASE_ID,
        evidence=ledger.active_for_case(CASE_ID),
    )

    assert plan.satisfied_needs.get("routing_policy.complete_snapshot")
    assert not plan.missing_needs
    assert plan.unresolved_reason is None


# --------------------------------------------------------------------------- #
# E4 真实链：Runtime.verify 产出真实 Finding
# --------------------------------------------------------------------------- #


async def test_e4_verify_commits_policy_finding() -> None:
    records = await read_real_config()
    from anthill.network.frr import CONFIG_PARSER_VERSION, PARSER_VERSION

    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(containerlab_capabilities()),
        ledger=ledger,
        store=store,
        parser_versions=frozenset({PARSER_VERSION, CONFIG_PARSER_VERSION}),
    )
    evaluation = EvaluationContext(
        config_epoch="C1", state_epoch="S1", checker_model_version=POLICY_MODEL_VERSION
    )
    claim = make_claim()
    plan = runtime.resolver.resolve(
        claim, evaluation, case_id=CASE_ID, evidence=ledger.active_for_case(CASE_ID)
    )

    finding = runtime.verify(
        claim,
        evaluation,
        case_id=CASE_ID,
        claim_id="claim:from-isp",
        requirements=plan,
        profile=PROFILE,
    )

    # 真实设备上 FROM-ISP import 对 10.10.10.0/24 求值为 DENY（seq 5 match P）。
    assert finding.predicate_truth is TruthValue.TRUE
    assert finding.assertion_truth is TruthValue.TRUE  # POSITIVE 断言
    assert finding.evidence_refs
    assert not finding.missing_requirements


# --------------------------------------------------------------------------- #
# E5 真实 vs 模拟：两条独立链必须收敛到同一裁决
# --------------------------------------------------------------------------- #


async def test_e5_real_and_simulated_chains_agree() -> None:
    real = await read_real_config()
    simulated = produce_sample_records(case_id=CASE_ID, observation_id="obs:sim:1")

    assert len(real) == len(simulated) == 10

    def verdict(records, prefix):
        result = check_policy_evaluates_to(
            SCOPE,
            PolicyEvaluatesToArgs.model_validate(
                {
                    "policy_name": "FROM-ISP",
                    "input_prefix": prefix,
                    "expected_action": "DENY",
                }
            ),
            EvidenceBundle(CASE_ID, records),
            EvaluationContext(
                config_epoch="C1",
                state_epoch="S1",
                checker_model_version=POLICY_MODEL_VERSION,
            ),
            profile=PROFILE,
        )
        return result.predicate_truth, result.actual_action

    # 10.10.10.0/24 命中 DENY；10.20.20.0/24 放行到 PERMIT。两类链必须一致。
    assert verdict(real, "10.10.10.0/24") == verdict(simulated, "10.10.10.0/24")
    assert verdict(real, "10.20.20.0/24") == verdict(simulated, "10.20.20.0/24")
    assert verdict(real, "10.10.10.0/24")[1] == "DENY"
    assert verdict(simulated, "10.20.20.0/24")[1] == "PERMIT"


# --------------------------------------------------------------------------- #
# E6 真实链上的边界：引用 prefix-list 缺失 → 整闭包 UNKNOWN
# --------------------------------------------------------------------------- #


async def test_e6_real_chain_missing_prefix_list_is_unknown() -> None:
    records = await read_real_config()
    q = next(r for r in records if r.fact["kind"] == "prefix_list" and r.fact["name"] == "Q")
    trimmed = tuple(r for r in records if r.evidence_id != q.evidence_id)

    result = check_policy_evaluates_to(
        SCOPE,
        PolicyEvaluatesToArgs.model_validate(
            {
                "policy_name": "FROM-ISP",
                "input_prefix": "10.10.10.0/24",
                "expected_action": "DENY",
            }
        ),
        EvidenceBundle(CASE_ID, trimmed),
        EvaluationContext(
            config_epoch="C1", state_epoch="S1", checker_model_version=POLICY_MODEL_VERSION
        ),
        profile=PROFILE,
    )

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert "prefix-list:Q" in (result.missing_facts or ())
