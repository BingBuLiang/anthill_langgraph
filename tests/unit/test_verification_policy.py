from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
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
PLATFORM_VERSION = "10.6.0"
CONFIG_DIGEST = "sha256:" + "a" * 64
CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
)

# The shipped artifact deliberately approves no platform version. Tests enable one
# exact version locally; in production the only path is editing the YAML (plus
# external conformance tests), never overriding it at call time.
DISABLED_PROFILE = SemanticsProfile.from_yaml(CONFIG_PATH)
PROFILE = DISABLED_PROFILE.model_copy(update={"platform_versions": (PLATFORM_VERSION,)})

# A profile must be selected and pinned before the Checker runs.
EVALUATION = EvaluationContext(
    config_epoch="C1",
    state_epoch="S1",
    checker_model_version=POLICY_MODEL_VERSION,
)


def snapshot() -> dict:
    """One closed, normalized policy snapshot as the trusted normalizer emits it."""
    return {
        "platform": "frr",
        "platform_version": PLATFORM_VERSION,
        "normalization_complete": True,
        "source_config_digest": CONFIG_DIGEST,
        "normalizer_id": PROFILE.parser.normalizer_id,
        "normalizer_version": PROFILE.parser.normalizer_versions[0],
        "profile_id": PROFILE.profile_id,
        "profile_digest": PROFILE.digest,
        "entries": [
            {
                "sequence": 20,
                "action": "PERMIT",
                "match": {"kind": "PREFIX_LIST_REF", "name": "Q"},
            },
            {
                "sequence": 10,
                "action": "PERMIT",
                "match": {"kind": "PREFIX_LIST_REF", "name": "P"},
            },
            {
                "sequence": 5,
                "action": "DENY",
                "match": {"kind": "PREFIX_LIST_REF", "name": "P"},
            },
        ],
        "prefix_lists": {
            "P": [{"sequence": 5, "action": "PERMIT", "prefix": "10.10.10.0/24"}],
            "Q": [{"sequence": 5, "action": "PERMIT", "prefix": "10.20.20.0/24"}],
        },
        # Required field: an absent list is NOT evidence that all clauses were known.
        "unsupported_features": [],
    }


def f1_record() -> EvidenceRecord:
    domain = SCOPE.subject_key(POLICY)
    return EvidenceRecord(
        evidence_id="policy-f1",
        observation_id="config-read",
        case_id="case",
        subject_key=domain,
        fact=snapshot(),
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=PROFILE.parser.parser_versions[0],
        semantic_model_version=POLICY_MODEL_VERSION,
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
        evaluation,
        profile=profile,
        polarity=AssertionPolarity.NEGATIVE,
    )


def evaluate(
    record: EvidenceRecord,
    prefix: str = "10.10.10.0/24",
    *,
    expected: str = "DENY",
    scope: PolicyScope = SCOPE,
    evaluation: EvaluationContext = EVALUATION,
    profile: SemanticsProfile = PROFILE,
) -> PolicyCheckResult:
    return check(
        (record,),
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
    ],
)
def test_f1_route_map_orders_entries_and_checks_exact_prefixes(prefix, action, sequence) -> None:
    result = evaluate(f1_record(), prefix)

    assert result.actual_action == action
    assert result.matched_sequence == sequence
    assert result.evidence_refs == ("policy-f1",)
    assert result.predicate_truth is (TruthValue.TRUE if action == "DENY" else TruthValue.FALSE)
    assert result.assertion_truth is (TruthValue.FALSE if action == "DENY" else TruthValue.TRUE)


def test_prefix_list_deny_skips_rule_and_next_matching_route_map_rule_can_permit() -> None:
    record = f1_record()
    record.fact["prefix_lists"]["P"][0]["action"] = "DENY"
    record.fact["entries"].append({"sequence": 25, "action": "PERMIT", "match": None})

    result = evaluate(record)

    assert result.actual_action == "PERMIT"
    assert result.matched_sequence == 25


def test_missing_list_is_reported_even_when_an_earlier_entry_would_match() -> None:
    record = f1_record()
    del record.fact["prefix_lists"]["Q"]

    result = evaluate(record)

    assert result.predicate_truth is result.assertion_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_PREFIX_LIST"
    assert result.missing_facts == ("prefix-list:Q",)
    assert result.actual_action is None


@pytest.mark.parametrize(
    "rule_update",
    [
        {"action": "REJECT"},
        {"call": "ANOTHER-POLICY"},
        {"on_match": "next"},
        {"set": {"local_preference": 100}},
        {"match": {"kind": "match community", "name": "red"}},
        {"match": {"kind": "match as-path", "name": "transit"}},
        {"sequence": 5},
    ],
)
def test_unsupported_or_ambiguous_later_rule_blocks_the_entire_policy(rule_update) -> None:
    record = f1_record()
    record.fact["entries"][0].update(rule_update)

    result = evaluate(record)

    assert result.predicate_truth is result.assertion_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.actual_action is None


@pytest.mark.parametrize("version", ["9.0.0", "10.6.1"])
def test_unapproved_versions_are_unsupported(version) -> None:
    record = f1_record()
    record.fact["platform_version"] = version

    assert evaluate(record).reason_code == "UNSUPPORTED_SEMANTICS"


def test_shipped_profile_approves_no_platform_version() -> None:
    assert DISABLED_PROFILE.platform_versions == ()
    result = evaluate(f1_record(), profile=DISABLED_PROFILE)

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


def test_snapshot_provenance_must_match_the_profile() -> None:
    record = f1_record()
    record.fact["normalizer_version"] = "v9"

    assert evaluate(record).reason_code == "PROFILE_PROVENANCE_MISMATCH"

    record = f1_record()
    record.fact["profile_digest"] = "sha256:" + "c" * 64

    assert evaluate(record).reason_code == "PROFILE_PROVENANCE_MISMATCH"


def test_incomplete_normalization_is_unknown() -> None:
    record = f1_record()
    record.fact["normalization_complete"] = False

    result = evaluate(record)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "INCOMPLETE_POLICY_SNAPSHOT"


def test_conflicting_snapshots_are_ambiguous() -> None:
    other = f1_record().model_copy(deep=True, update={"evidence_id": "policy-f1b"})
    other.fact["entries"][0]["action"] = "DENY"

    result = check((f1_record(), other))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "AMBIGUOUS_POLICY_SNAPSHOT"


def test_unsupported_prefix_length_range_and_stage_are_rejected() -> None:
    record = f1_record()
    record.fact["prefix_lists"]["P"][0]["le"] = 32

    assert evaluate(record).reason_code == "UNSUPPORTED_SEMANTICS"
    assert (
        evaluate(f1_record(), scope=SCOPE.model_copy(update={"stage": "loc_rib"})).reason_code
        == "UNSUPPORTED_SEMANTICS"
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"case_id": "other"},
        {"subject_key": SCOPE.model_copy(update={"vrf": "blue"}).subject_key(POLICY)},
        {"origin": EvidenceOrigin.OBSERVED_STATE},
        {"parser_version": "old-parser"},
        {"semantic_model_version": "old-model"},
        {"version": VersionAnchor(observed_at=TIME, config_epoch="C0", state_epoch="S1")},
        {
            "coverage": f1_record().coverage.model_copy(
                update={"completeness": CoverageCompleteness.PARTIAL}
            )
        },
        {
            "coverage": f1_record().coverage.model_copy(
                update={"negative_proof": NegativeProofStatus.OPEN_WORLD}
            )
        },
    ],
)
def test_stale_or_incomplete_config_cannot_prove_policy_action(updates) -> None:
    result = evaluate(f1_record().model_copy(update=updates))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "MISSING_POLICY_SNAPSHOT"
    assert result.actual_action is None


def test_single_deny_line_and_wrong_target_time_cannot_prove_denial() -> None:
    record = f1_record()
    record.fact.clear()
    record.fact["raw"] = "route-map FROM-ISP deny 5"

    assert evaluate(record).predicate_truth is TruthValue.UNKNOWN
    assert (
        evaluate(
            f1_record(),
            evaluation=EVALUATION.model_copy(
                update={
                    "target_time": TIME + timedelta(seconds=10),
                }
            ),
        ).reason_code
        == "MISSING_POLICY_SNAPSHOT"
    )


def test_normalizer_reported_unsupported_features_are_preserved_in_the_result() -> None:
    record = f1_record()
    record.fact["unsupported_features"] = ["on-match goto 20"]

    result = evaluate(record)

    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.unresolved_reason and "on-match goto 20" in result.unresolved_reason
