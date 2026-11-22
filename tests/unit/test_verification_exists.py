from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network

import pytest

from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.args import ExistsArgs
from anthill.verification.checkers.core import EvidenceBundle, check_exists
from anthill.verification.objects import BgpRouteIdentity
from anthill.verification.truth import truth_from_support

TIME = datetime(2026, 2, 1, tzinfo=UTC)
SUBJECT = BgpRouteIdentity(
    device="CE",
    vrf="default",
    afi_safi="ipv4",
    table="loc_rib",
    prefix=IPv4Network("192.0.2.0/24"),
)
EVALUATION = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1")


def observation_evidence(present: bool) -> EvidenceRecord:
    label = "witness" if present else "absence"
    return EvidenceRecord(
        evidence_id=label,
        observation_id=f"obs-{label}",
        case_id="case",
        subject_key=SUBJECT.domain,
        fact={"prefix": str(SUBJECT.prefix), "present": present},
        coverage=Coverage(
            domain=SUBJECT.domain,
            completeness=CoverageCompleteness.PARTIAL if present else CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="parser-1",
        semantic_model_version="bgp-1",
    )


@pytest.mark.parametrize(
    ("positive", "negative", "expected"),
    [
        (False, False, TruthValue.UNKNOWN),
        (True, False, TruthValue.TRUE),
        (False, True, TruthValue.FALSE),
        (True, True, TruthValue.INCONSISTENT),
    ],
)
def test_truth_from_support(positive, negative, expected) -> None:
    assert truth_from_support(positive, negative) is expected


@pytest.mark.parametrize(
    ("status", "routes", "completeness", "expected"),
    [
        (ObservationStatus.SUCCEEDED, None, "PARTIAL", TruthValue.UNKNOWN),
        (ObservationStatus.FAILED, [], "COMPLETE", TruthValue.UNKNOWN),
        (ObservationStatus.SUCCEEDED, [], "PARTIAL", TruthValue.UNKNOWN),
        (ObservationStatus.SUCCEEDED, [], "COMPLETE", TruthValue.FALSE),
        (ObservationStatus.SUCCEEDED, [{"prefix": "192.0.2.0/24"}], "PARTIAL", TruthValue.TRUE),
    ],
)
async def test_exists_uses_evidence_from_successful_l2_observations(
    status, routes, completeness, expected
) -> None:
    catalog = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="parser-1",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
        ]
    )
    request = ReadRequest(
        request_id="check",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": str(SUBJECT.prefix)},
    )
    payload = (
        {}
        if routes is None
        else {
            "scope": SUBJECT.model_dump(mode="json", exclude_none=True),
            "routes": routes,
            "completeness": completeness,
            "config_epoch": "C1",
            "state_epoch": "S1",
        }
    )
    gateway = FakeReadGateway(
        {("CE", READ_BGP_ROUTE): FakeResponse(status=status, payload=payload)}
    )
    observation = await gateway.read(request)
    ledger = InMemoryEvidenceLedger()
    for record in ObservationInterpreter(catalog).interpret(request, observation):
        ledger.append_once(record)

    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle("case", ledger.find("case", SUBJECT.domain)),
        EVALUATION,
        parser_versions={"parser-1"},
        polarity=AssertionPolarity.NEGATIVE,
    )

    assert result.predicate_truth is expected
    assert (
        result.assertion_truth
        is {
            TruthValue.TRUE: TruthValue.FALSE,
            TruthValue.FALSE: TruthValue.TRUE,
            TruthValue.UNKNOWN: TruthValue.UNKNOWN,
        }[expected]
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"case_id": "other"},
        {"parser_version": "unapproved"},
        {"semantic_model_version": "bgp-2"},
        {"origin": EvidenceOrigin.EXPLICIT_CONFIG},
        {"fact": {"prefix": "192.0.2.0/24", "present": 0}},
        {"fact": {"prefix": "192.0.2.0/24", "present": False, "selection": "any"}},
        {"fact": {"prefix": "192.0.2.0/25", "present": False}},
        {"subject_key": SUBJECT.model_copy(update={"vrf": "blue"}).domain},
        {"subject_key": SUBJECT.domain.replace("loc_rib", "adj_rib_in")},
        {"version": VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S2")},
        {"version": VersionAnchor(observed_at=TIME, config_epoch=None, state_epoch="S1")},
        {
            "coverage": observation_evidence(False).coverage.model_copy(
                update={"negative_proof": NegativeProofStatus.OPEN_WORLD}
            )
        },
    ],
)
def test_inapplicable_absence_cannot_cancel_a_witness(updates) -> None:
    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle(
            "case",
            (
                observation_evidence(True),
                observation_evidence(False).model_copy(update=updates),
            ),
        ),
        EVALUATION,
        parser_versions={"parser-1"},
    )
    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == ("witness",)
    assert result.negative_evidence_refs == ()
    assert result.excluded_evidence_refs == ("absence",)


def test_compatible_opposing_records_are_inconsistent() -> None:
    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle("case", (observation_evidence(True), observation_evidence(False))),
        EVALUATION,
        parser_versions={"parser-1"},
        polarity=AssertionPolarity.NEGATIVE,
    )
    assert result.predicate_truth is result.assertion_truth is TruthValue.INCONSISTENT
    assert result.positive_evidence_refs == ("witness",)
    assert result.negative_evidence_refs == ("absence",)


def test_competing_times_are_unknown_until_a_target_time_is_pinned() -> None:
    witness = observation_evidence(True)
    absence = observation_evidence(False)
    later = absence.version.model_copy(update={"observed_at": TIME + timedelta(seconds=1)})
    bundle = EvidenceBundle("case", (witness, absence.model_copy(update={"version": later})))

    ambiguous = check_exists(
        SUBJECT, ExistsArgs(), bundle, EVALUATION, parser_versions={"parser-1"}
    )
    pinned = check_exists(
        SUBJECT,
        ExistsArgs(),
        bundle,
        EVALUATION.model_copy(update={"target_time": TIME}),
        parser_versions={"parser-1"},
    )

    assert ambiguous.predicate_truth is TruthValue.UNKNOWN
    assert ambiguous.unresolved_reason and "jointly applicable" in ambiguous.unresolved_reason
    assert ambiguous.excluded_evidence_refs == ("absence", "witness")
    assert pinned.predicate_truth is TruthValue.TRUE
    assert pinned.excluded_evidence_refs == ("absence",)


def test_opposing_records_from_different_approved_parsers_are_not_jointly_applicable() -> None:
    witness = observation_evidence(True)
    absence = observation_evidence(False).model_copy(update={"parser_version": "parser-2"})
    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle("case", (witness, absence)),
        EVALUATION,
        parser_versions={"parser-1", "parser-2"},
    )

    assert result.predicate_truth is TruthValue.UNKNOWN


def test_any_selection_and_empty_parser_allowlist_cannot_reuse_selected_evidence() -> None:
    bundle = EvidenceBundle("case", (observation_evidence(False),))

    for args, parsers in ((ExistsArgs(selection="any"), {"parser-1"}), (ExistsArgs(), set())):
        result = check_exists(SUBJECT, args, bundle, EVALUATION, parser_versions=parsers)
        assert result.predicate_truth is TruthValue.UNKNOWN
        assert result.excluded_evidence_refs == ("absence",)
