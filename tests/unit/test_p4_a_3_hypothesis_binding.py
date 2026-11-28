"""Untrusted textual agreement is not a semantic hypothesis binding."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration.epistemic_state import hypothesis_goal_matches


@pytest.mark.parametrize(
    "mechanism", ["Interface reports MTU 1500", "Business failure is explained"]
)
def test_no_projection_without_trusted_binding(mechanism):
    hypothesis = SimpleNamespace(
        ref="h1", mechanism=mechanism, most_specific_localization="CE eth0",
        fault_targets=("CE",), necessary_unknown_refs=(),
    )
    assignment = SimpleNamespace(
        goal=SimpleNamespace(
            hypothesis_refs=("h1",), parent_goal_ref=None,
            question="Interface reports MTU 1500", assessment_scope="CE eth0",
            critical_unknown_refs=(),
        ),
        granted_scope=SimpleNamespace(devices={"CE"}),
    )
    # Includes exact agreement, which the previous string-based gate accepted.
    assert not hypothesis_goal_matches(hypothesis, assignment)
