"""Receipt-proof checks coalesce only within one read-only authorization pass."""

from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from json import dumps
from types import SimpleNamespace

import pytest

from anthill.contracts.errors import PermissionDenied
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import (
    ModelDelivery,
    NativeHistoryBatch,
    ReadOnlyHistoryProof,
)
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner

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


def test_verifier_readonly_group_preserves_exact_wire_and_revocation():
    receipts = tuple(f"Scoped synthetic receipt {i}".encode() for i in range(12))
    digests = tuple(sha256(row).digest() for row in receipts)
    def check_policy(trusted, raw_text):
        planner = ModelVerificationPlanner(
            None, SimpleNamespace(assignment_ref="local-role"), None,
            record=lambda *_: None, readonly_history_proofs=trusted,
        )
        counts = Counter()
        revoked = set()

        def source(i):
            def check():
                counts[i] += 1
                if i in revoked or sha256(receipts[i]).digest() != digests[i]:
                    raise PermissionDenied("REVOKED_SYNTHETIC_SOURCE")

            return check

        proofs = tuple(source(i) for i in range(len(receipts)))

        def group(size):
            return planner._history_proof(
                {("input", str(i)): check for i, check in enumerate(proofs[:size])},
                raw_text_available=raw_text,
            )

        batches = tuple(
            NativeHistoryBatch(str(i), exchange(str(i)), group(i + 1), actor="local-role")
            for i in range(len(receipts))
        )
        tx = delivery(batches, authorize_current=group(len(receipts)))
        messages = [*exchange("current"), WORKBENCH]
        prepared = tx.prepare_native_current(messages)
        eligibility_checks = sum(counts.values())
        actual = tx.render(prepared)
        tx.check_wire_authority(actual)
        sdk_checks = sum(counts.values()) - eligibility_checks

        revoked.add(len(receipts) - 1)
        with pytest.raises(ModelCallFailed, match="REVOKED_SYNTHETIC_SOURCE"):
            tx.check_wire_authority(actual)
        assert batches[-1].authorize is not None
        with pytest.raises(PermissionDenied, match="REVOKED_SYNTHETIC_SOURCE"):
            batches[-1].authorize()
        assert tx.prepare_native_current(messages) == [WORKBENCH]
        assert tx.eligible_history == batches[:-1]
        return dumps(actual, sort_keys=True), eligibility_checks, sdk_checks

    wire_and_counts = [
        check_policy(trusted, raw_text)
        for trusted, raw_text in ((False, False), (True, True), (True, False))
    ]
    assert len({wire for wire, *_ in wire_and_counts}) == 1
    assert [result[1:] for result in wire_and_counts] == [(90, 90), (90, 90), (12, 12)]
