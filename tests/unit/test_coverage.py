import pytest

from anthill.network.capabilities import CoverageCompleteness, DomainClosure
from anthill.network.capabilities import Coverage


@pytest.mark.parametrize(
    ("coverage", "requested_domain", "expected"),
    [
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=DomainClosure.CLOSED_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            True,
        ),
        # 域不匹配
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=DomainClosure.CLOSED_WORLD,
            ),
            "PE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 覆盖不完整 (PARTIAL) 不能证明不存在
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.PARTIAL,
                negative_proof=DomainClosure.CLOSED_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 开域假定 (OPEN_WORLD) 不能证明不存在
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=DomainClosure.OPEN_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 覆盖未知 (UNKNOWN)
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.UNKNOWN,
                negative_proof=DomainClosure.UNKNOWN,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
    ],
)
def test_covers_closed_domain(
    coverage: Coverage,
    requested_domain: str,
    expected: bool,
) -> None:
    assert coverage.covers_closed_domain(requested_domain) is expected
