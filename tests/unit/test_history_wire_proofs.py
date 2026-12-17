"""Receipt-proof checks coalesce only within one read-only authorization pass."""

from collections import Counter
from collections.abc import Callable

import pytest

from anthill.contracts.errors import PermissionDenied
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import (
    ModelDelivery,
    NativeHistoryBatch,
    ReadOnlyHistoryProof,
)

WORKBENCH = {"role": "user", "content": "{}"}


def exchange(identifier: str) -> tuple[dict, ...]:
    return (
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": identifier,
                    "type": "function",
                    "function": {"name": "observe", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": identifier, "content": '{"ok":true}'},
    )


def delivery(
    history: tuple[NativeHistoryBatch, ...],
    *,
    authorize_current: Callable[[], None] | None = None,
) -> ModelDelivery:
    return ModelDelivery(
        "diagnosis.general",
        "next",
        lambda current, results, call: None,
        actor="local-role",
        current_tool_ids=("current",) if authorize_current else (),
        history=history,
        authorize_current=authorize_current,
    )


def test_shared_proofs_checked_once_per_phase_but_never_across_phases():
    counts = Counter()
    revoked = set()

    def source_check(i):
        def check():
            counts[i] += 1
            if i in revoked:
                raise PermissionDenied("REVOKED_SYNTHETIC_SOURCE")

        return check

    size = 12
    checks = tuple(source_check(i) for i in range(size))
    batches = tuple(
        NativeHistoryBatch(
            str(i), exchange(str(i)), ReadOnlyHistoryProof(checks[: i + 1]), actor="local-role"
        )
        for i in range(size)
    )
    candidate = [*exchange("current"), WORKBENCH]
    tx = delivery(batches, authorize_current=ReadOnlyHistoryProof(checks))
    prepared = tx.prepare_native_current(candidate)
    assert tx.eligible_history == batches
    assert counts == dict.fromkeys(range(size), 1)
    actual = tx.render(prepared)
    tx.check_wire_authority(actual)
    assert counts == dict.fromkeys(range(size), 2)

    # The transport's exact-payload check must repeat authority after preflight.
    revoked.add(size - 1)
    with pytest.raises(ModelCallFailed, match="REVOKED_SYNTHETIC_SOURCE"):
        tx.check_wire_authority(actual)
    assert counts == dict.fromkeys(range(size), 3)

    # A standalone recall also rechecks every dependency, even after wire checks.
    with pytest.raises(PermissionDenied, match="REVOKED_SYNTHETIC_SOURCE"):
        assert batches[-1].authorize is not None
        batches[-1].authorize()
    assert counts == dict.fromkeys(range(size), 4)

    # Restart eligibility on the same delivery: one stale source drops only the
    # final old exchange and withholds the current exchange bound to that source.
    assert tx.prepare_native_current(candidate) == [WORKBENCH]
    assert tx.eligible_history == batches[:-1]


def test_plain_authorization_callbacks_are_not_coalesced():
    calls = []

    def callback():
        calls.append(None)

    batches = tuple(
        NativeHistoryBatch(str(i), exchange(str(i)), callback, actor="local-role") for i in range(2)
    )
    tx = delivery(batches)
    actual = tx.render(tx.prepare_native_current([WORKBENCH]))
    tx.check_wire_authority(actual)
    assert calls == [None] * 4
