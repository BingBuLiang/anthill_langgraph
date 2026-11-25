"""Evidence contracts for explicit configuration bindings and VRRP priority."""

from collections.abc import Set
from operator import ge, gt, le, lt

from anthill.contracts.enums import CoverageCompleteness, EvidenceOrigin
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import assess_applicability_detail
from anthill.network.capabilities import READ_VRRP_STATUS
from anthill.network.derivation import policy_binding_relation
from anthill.network.frr import CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION
from anthill.verification.args import CompareArgs, RelationExistsArgs
from anthill.verification.objects import (
    VRRP_PRIORITY_MAX,
    VRRP_PRIORITY_MIN,
    BgpPeerIdentity,
    VrrpInstanceIdentity,
)


def binding_support(
    record: EvidenceRecord, subject: BgpPeerIdentity, args: RelationExistsArgs,
    evaluation: EvaluationContext, *, case_id: str, parser_versions: Set[str],
) -> tuple[bool | None, str | None]:
    """Check an explicit binding witness. Configuration coverage remains open-world."""
    _, reason = assess_applicability_detail(
        record, evaluation, case_id=case_id, subject_key=subject.domain,
        config_only=True, parser_version=CONFIG_PARSER_VERSION,
    )
    if reason:
        return None, reason
    if record.parser_version not in parser_versions:
        return None, "APPLICABILITY.PARSER_UNSUPPORTED"
    relation = policy_binding_relation(record)
    if relation is None:
        return None, "CHECKER.NO_EXPLICIT_BINDING_WITNESS"
    span = record.source_span
    if (
        span is None or span.view != "bgpd" or span.section != "bgp"
        or record.coverage.completeness is not CoverageCompleteness.COMPLETE
        or record.fact.get("normalization_complete") is not True
        or record.fact.get("unsupported_features") != []
    ):
        return None, "CHECKER.SCOPE_OR_COVERAGE_INSUFFICIENT"
    if (
        relation.source_object != args.policy
        or relation.target_object.identity != subject.model_dump(mode="json")
    ):
        return None, "CHECKER.OBJECT_IDENTITY_MISMATCH"
    direction = "import" if args.policy.identity["stage"] == "bgp_import" else "export"
    expected_domain = (
        f"{subject.device}/{subject.vrf}/{subject.afi_safi}/{subject.peer}/"
        f"{direction}/route-map-binding"
    )
    if record.coverage.domain != expected_domain:
        return None, "CHECKER.SCOPE_MISMATCH"
    return True, None


def vrrp_priority(
    record: EvidenceRecord, subject: VrrpInstanceIdentity, evaluation: EvaluationContext,
    *, case_id: str, parser_versions: Set[str],
) -> tuple[int | None, str | None]:
    _, reason = assess_applicability_detail(
        record, evaluation, case_id=case_id, subject_key=subject.domain,
        parser_version=VRRP_PARSER_VERSION,
    )
    if reason:
        return None, reason
    if record.parser_version not in parser_versions:
        return None, "APPLICABILITY.PARSER_UNSUPPORTED"
    if record.origin is not EvidenceOrigin.OBSERVED_STATE or record.capability != READ_VRRP_STATUS:
        return None, "CHECKER.ORIGIN_NOT_SUPPORTED"
    if record.coverage.domain != subject.domain or record.fact.get("device") != subject.device:
        return None, "CHECKER.SCOPE_MISMATCH"
    instances = record.fact.get("instances")
    if not isinstance(instances, list):
        return None, "CHECKER.UNSUPPORTED_FACT_SHAPE"
    matching = [
        item for item in instances
        if isinstance(item, dict) and type(item.get("vrid")) is int
        and (item.get("interface"), item["vrid"], item.get("family"))
        == (subject.interface, subject.vrid, subject.family)
    ]
    if len(matching) != 1:
        return None, "CHECKER.NO_UNAMBIGUOUS_VRRP_INSTANCE"
    priority = matching[0].get("effective_priority")
    if type(priority) is not int or not VRRP_PRIORITY_MIN <= priority <= VRRP_PRIORITY_MAX:
        return None, "CHECKER.ATTRIBUTE_UNOBSERVED"
    return priority, None


_PRIORITY_OPERATORS = {"LT": lt, "LE": le, "GT": gt, "GE": ge}


def compare_priority_support(
    record: EvidenceRecord, subject: VrrpInstanceIdentity, args: CompareArgs,
    evaluation: EvaluationContext, *, case_id: str, parser_versions: Set[str],
) -> tuple[bool | None, str | None]:
    priority, reason = vrrp_priority(
        record, subject, evaluation, case_id=case_id, parser_versions=parser_versions,
    )
    return (None, reason) if priority is None else (
        bool(_PRIORITY_OPERATORS[args.op](priority, args.value)), None
    )
