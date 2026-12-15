"""Native read binding keeps exact versions and never substitutes stale references."""

import pytest

from anthill.contracts.errors import ContractViolation
from anthill.reasoning.investigation import bind_read_hypotheses


@pytest.mark.parametrize(
    ("refs", "error"),
    [
        (("hyp:known@0",), "HYPOTHESIS_WRONG_TYPE"),
        (("hyp:known@abc",), "HYPOTHESIS_WRONG_TYPE"),
        (("hyp:foreign@1",), "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS"),
        (("hyp:known@1",), "READ_HYPOTHESIS_VERSION_UNAVAILABLE"),
    ],
)
def test_hypothesis_binding_rejects_unauthorized_invalid_or_stale_versions(refs, error):
    def version(ref, field):
        assert field == "hypothesis_refs[0]"
        raise ContractViolation("READ_HYPOTHESIS_VERSION_UNAVAILABLE")

    with pytest.raises(ContractViolation, match=error):
        bind_read_hypotheses(refs, {"hyp:known"}, version)


def test_hypothesis_binding_uses_existing_pin_and_deduplicates_exact_associations():
    assert bind_read_hypotheses(
        ("hyp:known@2", "hyp:known@2"), {"hyp:known"}, lambda ref, field: ref
    ) == ("hyp:known@2",)
