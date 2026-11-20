import pytest

from anthill.contracts.enums import CoverageCompleteness, NegativeProofStatus
from anthill.contracts.evidence import Coverage
from anthill.evidence.coverage import can_prove_absence


@pytest.mark.parametrize(
    ("coverage", "requested_domain", "expected"),
    [
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            True,
        ),
        # 域不匹配
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            "PE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 覆盖不完整 (PARTIAL) 不能证明不存在
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.PARTIAL,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 开域假定 (OPEN_WORLD) 不能证明不存在
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.OPEN_WORLD,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
        # 覆盖未知 (UNKNOWN)
        (
            Coverage(
                domain="CE/default/ipv4/loc_rib/exact-prefix",
                completeness=CoverageCompleteness.UNKNOWN,
                negative_proof=NegativeProofStatus.UNKNOWN,
            ),
            "CE/default/ipv4/loc_rib/exact-prefix",
            False,
        ),
    ],
)
def test_can_prove_absence(
    coverage: Coverage,
    requested_domain: str,
    expected: bool,
) -> None:
    # 模块独立函数调用
    assert can_prove_absence(coverage, requested_domain) is expected
    # Coverage 模型方法调用
    assert coverage.can_prove_absence(requested_domain) is expected
