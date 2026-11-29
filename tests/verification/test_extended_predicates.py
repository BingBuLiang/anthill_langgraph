"""Source-backed proofs and fail-closed edges for the P3 predicate additions."""

from datetime import UTC, datetime, timedelta

import pytest
from fixtures.config_evidence import produce_sample_records
from pydantic import ValidationError

from anthill.case.orchestration.verification_admission import _normalize_claim, stable_claim_id
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObservationStatus, TruthValue
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind
from anthill.network.capabilities import READ_BGP_PEER, READ_VRRP_STATUS, containerlab_capabilities
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    PARSER_VERSION,
    PEER_SESSION_SEMANTIC_MODEL_VERSION,
    VRRP_PARSER_VERSION,
    VRRP_SEMANTIC_MODEL_VERSION,
)
from anthill.verification.args import CompareArgs
from anthill.verification.checkers.core import CheckerOutcome
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver

CASE = "case:p3-proof"
AT = datetime(2026, 5, 1, tzinfo=UTC)
PEER = "192.0.2.6"
CAPS = containerlab_capabilities()


def evaluation(version, **overrides):
    return EvaluationContext.model_validate({
        "config_epoch": "C1", "state_epoch": "S1",
        "checker_model_version": version, "semantic_model_version": version,
        **overrides,
    })


def binding_claim(*, name="FROM-ISP", stage="bgp_import", peer=PEER, vrf="default", family="ipv4"):
    peer_scope = {"device": "CE", "vrf": vrf, "afi_safi": family}
    return AtomicClaim.model_validate({
        "predicate": "RELATION_EXISTS", "scope": {"device": "CE"},
        "subject": {"object_type": "BGP_PEER", "identity": peer_scope | {"peer": peer}},
        "args": {
            "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
            "policy": {"object_type": "ROUTING_POLICY", "identity":
                       peer_scope | {"policy_name": name, "stage": stage}},
        },
    })


def membership(values, *, polarity="POSITIVE", attribute="session_state"):
    return AtomicClaim.model_validate({
        "predicate": "IN_SET", "scope": {"device": "CE"}, "polarity": polarity,
        "subject": {"object_type": "BGP_PEER", "identity": {
            "device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": PEER,
        }},
        "args": {"attribute": attribute, "expected_values": values},
    })


def compare_claim(op, value, *, polarity="POSITIVE"):
    return AtomicClaim.model_validate({
        "predicate": "COMPARE", "scope": {"device": "CE"}, "polarity": polarity,
        "subject": {"object_type": "VRRP_INSTANCE", "identity": {
            "device": "CE", "interface": "eth1", "vrid": "42", "family": "ipv4",
        }},
        "args": {"attribute": "effective_priority", "op": op, "value": value},
    })


def runtime_with(records=(), **kwargs):
    ledger = InMemoryEvidenceLedger()
    for item in records:
        ledger.append_once(item)
    return VerificationRuntime(
        resolver=EvidenceRequirementResolver(CAPS), ledger=ledger, store=MemoryFindingStore(),
        parser_versions=frozenset({PARSER_VERSION, CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION}),
        **kwargs,
    )


def verify(runtime, claim, context):
    subject, _, args = runtime.resolver.validate_claim(claim)
    normalized = _normalize_claim(claim, subject, args.model_dump())
    candidates = runtime.prepare_evidence(subject, args, context, case_id=CASE)[0]
    result = runtime.verify(
        normalized, context, case_id=CASE, claim_id=stable_claim_id(CASE, normalized),
        requirements=runtime.resolver.resolve(
            normalized, context, case_id=CASE, evidence=candidates,
        ),
    )
    return result


def interpreted(operation, payload, *, label, at=AT, state_epoch="S1"):
    args, scope = (
        ({"peer": PEER}, ReadScope(vrf="default", afi_safi="ipv4"))
        if operation == READ_BGP_PEER else ({}, ReadScope())
    )
    request = ReadRequest(request_id=label, case_id=CASE, device="CE", operation=operation,
                          scope=scope, args=args)
    observation = ObservationRecord(
        observation_id=f"obs:{label}", request_id=label, case_id=CASE, device="CE",
        operation=operation, status=ObservationStatus.SUCCEEDED, collected_at=at,
        collection_started_at=at, collection_ended_at=at, request=request,
        payload=payload | {"config_epoch": "C1", "state_epoch": state_epoch},
    )
    return ObservationInterpreter(CAPS).interpret(request, observation)


def peer_fact(state, **kwargs):
    return interpreted(READ_BGP_PEER, {
        "vrf": "default", "afi_safi": "ipv4-unicast", "peer": PEER,
        "bgp_state": state, "completeness": "COMPLETE",
    }, label=state, **kwargs)


def priority_fact(priority, **kwargs):
    return interpreted(READ_VRRP_STATUS, {
        "device": "CE", "completeness": "COMPLETE", "instances": [{
            "interface": "eth1", "vrid": 42, "family": "ipv4", "status": "Backup",
            "effective_priority": priority, "primary_address": None, "addresses": (),
        }],
    }, label=str(priority), **kwargs)


@pytest.mark.parametrize(("selector", "truth"), [
    ({}, TruthValue.TRUE),
    ({"stage": "bgp_export", "name": "TO-ISP"}, TruthValue.TRUE),
    ({"stage": "bgp_export"}, TruthValue.UNKNOWN),
    ({"peer": "192.0.2.9"}, TruthValue.UNKNOWN),
    ({"vrf": "other"}, TruthValue.UNKNOWN),
])
def test_binding_requires_exact_source_backed_endpoints(selector, truth):
    runtime = runtime_with(produce_sample_records(case_id=CASE))
    result = verify(runtime, binding_claim(**selector), evaluation(CONFIG_SEMANTIC_MODEL_VERSION))
    assert result.predicate_truth is truth
    assert not result.negative_evidence_refs


def test_binding_rejects_invalid_endpoints_and_absence_stays_unknown():
    runtime = runtime_with()
    resolver = runtime.resolver
    claim = binding_claim()
    policy = claim.args["policy"]
    assert isinstance(policy, dict)
    for changes in (
        {"object_type": "DEVICE"},
        {"identity": {"device": "ISP", "vrf": "default", "afi_safi": "ipv4",
                      "stage": "bgp_import", "policy_name": "FROM-ISP"}},
        {"identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                      "stage": "bgp_import"}},
    ):
        invalid = claim.model_copy(update={"args": claim.args | {
            "policy": policy | changes,
        }})
        with pytest.raises(ContractViolation):
            resolver.validate_claim(invalid)
    with pytest.raises(InvalidClaim):
        resolver.validate_claim(binding_claim(family="ipv6"))
    assert verify(runtime, claim, evaluation(CONFIG_SEMANTIC_MODEL_VERSION)).predicate_truth is (
        TruthValue.UNKNOWN
    )


def test_invalidated_binding_cannot_be_reused_and_history_is_retained():
    runtime = runtime_with(produce_sample_records(case_id=CASE))
    claim = binding_claim()
    context = evaluation(CONFIG_SEMANTIC_MODEL_VERSION)
    before = verify(runtime, claim, context)
    (reference,) = before.positive_evidence_refs
    runtime.ledger.mark_invalid(
        reference, "configuration replaced", kind=InvalidationKind.SUPERSEDED,
    )
    after = verify(runtime, claim, context)
    assert after.predicate_truth is TruthValue.UNKNOWN
    assert runtime.committed_finding(before.finding_id) == before
    assert after.evidence_reasons[reference] == "LEDGER.EVIDENCE_SUPERSEDED"


def test_grounding_rejects_binding_witness_as_negative_proof():
    def false_binding(_subject, _args, bundle, *_):
        (ref,) = [record.evidence_id for record in bundle.records
                  if record.fact.get("policy") == "FROM-ISP"]
        return CheckerOutcome(TruthValue.FALSE, negative_evidence_refs=(ref,))

    runtime = runtime_with(
        produce_sample_records(case_id=CASE),
        checkers={"core.route-map-bound-to-peer.v1": false_binding},
    )
    with pytest.raises(ContractViolation, match="outside its proof conditions"):
        verify(runtime, binding_claim(), evaluation(CONFIG_SEMANTIC_MODEL_VERSION))


def test_membership_canonicalizes_values_before_claim_addressing():
    runtime = runtime_with(peer_fact("Active"))
    context = evaluation(PEER_SESSION_SEMANTIC_MODEL_VERSION)
    first = verify(runtime, membership(["idle", "Active"]), context)
    second = verify(runtime, membership(["ACTIVE", "Idle", "idle"]), context)
    assert first.claim_id == second.claim_id
    assert first.finding_id == second.finding_id
    assert first.assertion_truth is TruthValue.TRUE
    negate = verify(runtime, membership(["Idle", "Active"], polarity="NEGATIVE"), context)
    assert negate.assertion_truth is TruthValue.FALSE
    assert negate.positive_evidence_refs == first.positive_evidence_refs
    unknown = verify(
        runtime, membership(["Idle"]), context.model_copy(update={"state_epoch": "S2"}),
    )
    assert unknown.assertion_truth is TruthValue.UNKNOWN


@pytest.mark.parametrize(("states", "values", "truth"), [
    (["Active"], ["Established"], TruthValue.FALSE),
    (["Active", "Idle"], ["Idle", "Active"], TruthValue.TRUE),
    (["Active", "Established"], ["Idle", "Active"], TruthValue.INCONSISTENT),
    (["Deleted"], ["Idle", "Active"], TruthValue.UNKNOWN),
    ([], ["Idle", "Active"], TruthValue.UNKNOWN),
])
def test_membership_resolves_proof_directions_on_applicable_observations(states, values, truth):
    records = [record for state in states for record in peer_fact(state)]
    result = verify(runtime_with(records), membership(values), evaluation(
        PEER_SESSION_SEMANTIC_MODEL_VERSION,
    ))
    assert result.predicate_truth is truth


def test_membership_separates_observation_times():
    records = (*peer_fact("Active"), *peer_fact("Established", at=AT + timedelta(seconds=8)))
    result = verify(runtime_with(records), membership(["Active"]), evaluation(
        PEER_SESSION_SEMANTIC_MODEL_VERSION, target_time=AT,
    ))
    assert result.predicate_truth is TruthValue.TRUE


@pytest.mark.parametrize(("values", "attribute"), [
    ([], "session_state"), (["Deleted"], "session_state"), (["Active"], "remote_as"),
])
def test_membership_parameter_domains(values, attribute):
    with pytest.raises(InvalidClaim):
        runtime_with().resolver.validate_claim(membership(values, attribute=attribute))


@pytest.mark.parametrize(("op", "truth"), [
    ("LT", TruthValue.FALSE), ("LE", TruthValue.TRUE),
    ("GT", TruthValue.FALSE), ("GE", TruthValue.TRUE),
])
def test_numeric_boundary_and_polarity(op, truth):
    runtime = runtime_with(priority_fact(100))
    context = evaluation(VRRP_SEMANTIC_MODEL_VERSION)
    result = verify(runtime, compare_claim(op, 100, polarity="NEGATIVE"), context)
    assert result.predicate_truth is truth
    assert result.assertion_truth is not truth


def test_priority_conflict_requires_comparable_records():
    context = evaluation(VRRP_SEMANTIC_MODEL_VERSION)
    claim = compare_claim("GE", 100)
    compatible = (*priority_fact(100), *priority_fact(99))
    conflict = verify(runtime_with(compatible), claim, context)
    assert conflict.predicate_truth is TruthValue.INCONSISTENT
    incompatible = (*priority_fact(100), *priority_fact(99, state_epoch="S2"))
    assert verify(runtime_with(incompatible), claim, context).predicate_truth is TruthValue.TRUE
    assert verify(runtime_with(priority_fact(300)), claim, context).predicate_truth is (
        TruthValue.UNKNOWN
    )
    assert verify(runtime_with(), claim, context).predicate_truth is TruthValue.UNKNOWN


@pytest.mark.parametrize("bad", [True, "100", 100.0, -1, 256])
def test_compare_rejects_nonintegral_or_out_of_domain_constants(bad):
    with pytest.raises(ValidationError):
        CompareArgs.model_validate({"attribute": "effective_priority", "op": "LT", "value": bad})


def test_compare_rejects_invented_units():
    with pytest.raises(ValidationError):
        CompareArgs.model_validate({
            "attribute": "effective_priority", "op": "GT", "value": 100, "unit": "bytes",
        })
