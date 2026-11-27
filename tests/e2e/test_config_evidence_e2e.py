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
from anthill.verification.semantics import SemanticsProfile, SemanticsProfileRegistry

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
            config_epoch=records[0].version.config_epoch,
            checker_model_version=POLICY_MODEL_VERSION,
            semantics_profile_id=PROFILE.profile_id,
            semantics_profile_digest=PROFILE.digest,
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
        profiles=SemanticsProfileRegistry((PROFILE,)),
    )
    evaluation = EvaluationContext(
        config_epoch=records[0].version.config_epoch, checker_model_version=POLICY_MODEL_VERSION
    )
    claim = make_claim()
    plan = runtime.resolver.resolve(
        claim, evaluation, case_id=CASE_ID, evidence=ledger.active_for_case(CASE_ID)
    )

    finding = runtime.verify(
        claim,
        evaluation.model_copy(update={
            "semantics_profile_id": PROFILE.profile_id, "semantics_profile_digest": PROFILE.digest
        }),
        case_id=CASE_ID,
        claim_id="claim:from-isp",
        requirements=plan,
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
                config_epoch=records[0].version.config_epoch,
                checker_model_version=POLICY_MODEL_VERSION,
                semantics_profile_id=PROFILE.profile_id,
                semantics_profile_digest=PROFILE.digest,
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
            config_epoch=records[0].version.config_epoch,
            checker_model_version=POLICY_MODEL_VERSION,
            semantics_profile_id=PROFILE.profile_id,
            semantics_profile_digest=PROFILE.digest,
        ),
        profile=PROFILE,
    )

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert "prefix-list:Q" in (result.missing_facts or ())


async def test_e7_case_application_pins_profile_and_commits_binding(tmp_path) -> None:
    from anthill.case.application import VerificationCaseApplication
    from anthill.case.sqlite_store import SQLiteDomainStore
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.goals import ClaimProposal, EvaluateAction, VerificationTurnProposal
    from anthill.contracts.relations import NetworkRelationType

    store = SQLiteDomainStore(tmp_path / "live-policy.sqlite3")
    policy = make_claim()
    binding = AtomicClaim.model_validate({
        "predicate": "RELATION_EXISTS",
        "subject": {"object_type": "BGP_PEER", "identity": {
            "device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6",
        }},
        "scope": {"device": "CE"},
        "args": {
            "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
            "policy": policy.subject.model_dump(mode="json"),
        },
    })
    plan = VerificationTurnProposal(action=EvaluateAction(
        kind="EVALUATE",
        claims=[ClaimProposal(
            role="DECISIVE",
            relevance="Verify the explicit binding or model action of the import policy.",
            claim=claim,
        ) for claim in (binding, policy)],
    ))
    result = await VerificationCaseApplication(
        environment=LabEnvironment.from_env(), plans=[plan], domain_store=store,
    ).start(StartDiagnosisCommand(
        case_id=CASE_ID,
        scenario_id="e2e-live-policy",
        question="Destination 10.10.10.0 is unreachable from CE.",
        requested_read_devices={"CE"},
        protocol_domains={"bgp"},
    ))

    assert "status: ANSWERED" in (result.rendered_answer or "")
    with store.transaction(write=False) as tx:
        findings = {item.checker_id: item for item in tx.findings(CASE_ID)
                    if item.assertion_truth is TruthValue.TRUE}
        witness = findings["core.route-map-bound-to-peer.v1"]
        finding = findings[PROFILE.implementation.evaluator_id]
        records = {record.evidence_id: record for record in tx.evidence(CASE_ID)}
        relations = tx.network_view(CASE_ID).relations
        (observation,) = tx.observations(CASE_ID)
    assert observation.operation == READ_DEVICE_CONFIG
    assert len(witness.evidence_refs) == 1
    assert {records[ref].observation_id for ref in witness.evidence_refs} == {
        observation.observation_id
    }
    assert any(relation.source_refs == tuple(witness.evidence_refs) for relation in relations)
    assert finding.evaluation.semantics_profile_id == PROFILE.profile_id
    assert finding.evaluation.semantics_profile_digest == PROFILE.digest
    assert len({records[ref].observation_id for ref in finding.evidence_refs}) == 1
    assert any(relation.relation_type is NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER
               and relation.source_object.identity["policy_name"] == "FROM-ISP"
               and set(relation.source_refs) <= records.keys() for relation in relations)


async def native_frr_read(session, device: str, command: str) -> str:
    """Independent read-only reference for the deployed FRR test fixture."""
    inspected = await session.transport.inspect(session.topology.name_for(device))
    assert inspected.status == "SUCCESS"
    node = session.topology.parse_inspect(device, inspected.stdout)
    output = await session.transport.exec_read_only(
        node.container_id, ("vtysh", "-d", "bgpd", "-c", command),
    )
    assert output.status == "SUCCESS", output.stderr
    return output.stdout.decode()


def model_decision(records, prefix: str):
    return check_policy_evaluates_to(
        SCOPE,
        PolicyEvaluatesToArgs(
            policy_name="FROM-ISP", input_prefix=prefix, expected_action="PERMIT",
        ),
        EvidenceBundle(CASE_ID, records),
        EvaluationContext(
            config_epoch=records[0].version.config_epoch,
            checker_model_version=POLICY_MODEL_VERSION,
            semantics_profile_id=PROFILE.profile_id,
            semantics_profile_digest=PROFILE.digest,
        ),
        profile=PROFILE,
    )


async def test_e8_policy_decisions_against_native_frr_rules_and_prefix_list_lookup() -> None:
    """Compare selected sequences with FRR's live BGP rule order and native list lookups."""
    import re

    session = await LabEnvironment.from_env().connect()
    config = await read_real_config()
    payload = json.loads(await native_frr_read(session, "CE", "show route-map FROM-ISP json"))
    rules = payload["BGP"]["FROM-ISP"]["rules"]
    assert [rule["sequenceNumber"] for rule in rules] == [5, 10, 20]
    for prefix in ("10.10.10.0/24", "10.20.20.0/24", "10.10.10.0/25", "203.0.113.0/24"):
        matching = set()
        for name in ("P", "Q"):
            text = await native_frr_read(
                session, "CE", f"show ip prefix-list {name} {prefix} first-match",
            )
            matches = re.findall(r"\bseq \d+ (permit|deny)\b", text)
            if matches and matches[0] == "permit":
                matching.add(f"ip address prefix-list {name}")
        first = next(
            (rule for rule in rules if set(rule["matchClauses"]) <= matching), None
        )
        model = model_decision(config, prefix)
        assert model.actual_action == (first["type"].upper() if first else "DENY")
        assert model.matched_sequence == (first["sequenceNumber"] if first else None)
    after = await read_real_config()
    assert {record.source_config_digest for record in config} == {
        record.source_config_digest for record in after
    }


async def test_e9_policy_actions_against_advertised_and_accepted_routes() -> None:
    """Observe runtime processing only when the fixture offers both inputs on the same edge."""
    session = await LabEnvironment.from_env().connect()
    config = await read_real_config()
    prefixes = ("10.10.10.0/24", "10.20.20.0/24")
    summary = json.loads(await native_frr_read(session, "CE", "show bgp ipv4 unicast summary json"))
    if summary["peers"]["192.0.2.6"]["state"] != "Established":
        pytest.skip("CE–ISP BGP session is not Established; no input route processing to compare")
    advertised = json.loads(await native_frr_read(
        session, "ISP", "show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes json",
    ))["advertisedRoutes"]
    if not set(prefixes) <= advertised.keys():
        pytest.skip("ISP does not currently advertise both differential input prefixes")
    accepted = json.loads(await native_frr_read(
        session, "CE", "show bgp ipv4 unicast neighbors 192.0.2.6 routes json",
    ))["routes"]
    recheck = json.loads(await native_frr_read(
        session, "ISP", "show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes json",
    ))["advertisedRoutes"]
    assert all(advertised[prefix] == recheck.get(prefix) for prefix in prefixes)
    for prefix in prefixes:
        assert model_decision(config, prefix).actual_action == (
            "PERMIT" if prefix in accepted else "DENY"
        )


async def test_live_observed_route_prefix_reaches_policy_finding(tmp_path: Path) -> None:
    """Drive a fresh Case against FRR, selecting the NLRI only from its route evidence."""
    from anthill.case.application import VerificationCaseApplication
    from anthill.case.diagnosis_trace import recover_diagnosis_trace
    from anthill.case.sqlite_store import SQLiteDomainStore
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.context_pack import ContextPack

    case_id = "case:live-observed-policy-input"
    store = SQLiteDomainStore(tmp_path / "observed-policy.sqlite")
    selected = {}

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({
                    "scope_prior": {"observation_targets": ["CE", "ISP"]},
                })
            if role == "diagnosis.verifier":
                (target,) = payload["exact_targets"]
                goal = payload["goal"]
                claim = (
                    make_claim(target["prefix"]).model_dump(mode="json")
                    if goal.route_input_evidence_ref else {
                        "predicate": "EXISTS",
                        "subject": {"object_type": "BGP_ROUTE", "identity": target},
                        "scope": {"device": "ISP"},
                    }
                )
                return schema.model_validate({"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE", "relevance": "Resolve the delegated observation.",
                        "claim": claim, "addresses_refs": goal.critical_unknown_refs,
                    }],
                }})

            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            hypotheses = [{
                "ref": "H1", "mechanism": "A route may be filtered.",
                "rationale": "Compare runtime state with modeled policy behavior.",
            }]
            if revision == 2:
                assert payload["feedback"].stop_reason == "GOAL_ANSWERED"
                return schema.model_validate({
                    "hypotheses": hypotheses, "critical_unknowns": [],
                    "abstain": "The observed route was evaluated. Live arrival remains unknown.",
                })
            target = {"device": "ISP", "vrf": "default", "afi_safi": "ipv4"}
            operation = "READ_BGP_ROUTE"
            chosen_ref = None
            if revision == 0:
                target.update(table="loc_rib", prefix="10.10.10.10/32")
            else:
                (route,) = [
                    item for item in context.evidence_summary if item.fact.get("observed_prefixes")
                ]
                (prefix,) = route.fact["observed_prefixes"]
                selected.update(prefix=prefix, ref=route.evidence_id)
                operation = READ_DEVICE_CONFIG
                chosen_ref = route.evidence_id
                target.update(
                    device="CE", stage="bgp_import", prefix=prefix, policy_name="FROM-ISP",
                )
            return schema.model_validate({
                "hypotheses": hypotheses,
                "critical_unknowns": [{
                    "ref": "U1", "question": "Check the route observation or policy behavior.",
                    "hypothesis_refs": ["H1"], "observation_operation": operation,
                }],
                "verify_hypothesis": {
                    "requested_operation": operation, "targets": [target],
                    "goal": {
                        "goal_id": f"observed-route:{revision}", "case_id": case_id,
                        "diagnosis_revision": revision,
                        "question": "Check the delegated observable.",
                        "purpose": "DISCOVER_DEPENDENCY",
                        "requested_scope_ref": context.investigation_scope.scope_id,
                        "evaluation_context_ref": f"eval:{case_id}",
                        "critical_unknown_refs": ["U1"],
                        "expected_decision_impact": "Compare evidence across the relevant segment.",
                        "route_input_evidence_ref": chosen_ref,
                    },
                },
            })

    await VerificationCaseApplication(
        environment=LabEnvironment.from_env(), domain_store=store, model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="observed-policy-input",
        question="Destination 10.10.10.10 is unreachable from CE.",
        requested_read_devices={"CE", "ISP"},
    ))
    trace = recover_diagnosis_trace(store, case_id)
    assert selected["prefix"] == "10.10.10.0/24"
    (policy,) = [item for item in trace["findings"] if item["policy_sequence"] is not None]
    assert policy["policy_action"] == "DENY"
    assert policy["policy_sequence"] == 5
    assert policy["evaluation"]["semantics_profile_digest"] == PROFILE.digest
    (assignment,) = [
        event["payload"] for event in trace["events"]
        if event["kind"] == "verification_assignment"
        and event["payload"]["goal"]["route_input_evidence_ref"]
    ]
    assert assignment["goal"]["route_input_evidence_ref"] == selected["ref"]
    assert trace["case"]["status"] == "ABSTAINED"
