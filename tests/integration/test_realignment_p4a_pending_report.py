"""An actually committed REPORT survives process interruption before verified delivery."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    OfflineEnvironment,
    OpenAIStructuredModel,
    VerificationCaseApplication,
    append_observation,
    diagnose,
)

from anthill.host import loop
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("scenario", ["direct", "restart", "invalidated_source"])
async def test_committed_review_is_not_visible_until_actual_confirmed_delivery(
    tmp_path, monkeypatch, scenario
):
    store = SQLiteDomainStore(tmp_path / "delivery.db")
    counts = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == HVA:
            if n == 1:
                assert not ctx["workbench"]["evaluations"]
                return [INSPECT]
            if n == 2:
                return [
                    (
                        "evaluate_independently",
                        {
                            "request_id": ctx["inbound"][0],
                            "evaluation": {
                                "target_ref": refs["hypothesis"],
                                "coverage": "FULL_MECHANISM",
                                "verdict": "SUPPORTED",
                                "content": "The fixture directly supports the premise.",
                                "references": [FACT],
                            },
                        },
                    )
                ]
            assert n == 3
            refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "content": "Completed the requested review.",
                        "references": [refs["evaluation"]],
                    },
                ),
                WAIT,
            ]

        if n == 1:
            append_observation(store)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A changed record explains the fixture.",
                                "rationale": "The recorded state is observable.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                )
            ]
        if n == 2:
            refs["hypothesis"] = feedback[0]["result"]["hypotheses"][0]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Investigate the exact subject.",
                        "references": [refs["hypothesis"]],
                    },
                ),
                WAIT,
            ]
        if n == 3:
            [item] = ctx["events"]
            assert item["message"]["references"] == [refs["evaluation"]]
            [assessment] = ctx["workbench"]["evaluations"]
            assert assessment["ref"] == refs["evaluation"]
            if scenario == "invalidated_source":
                assert assessment["references"] == [] and assessment["references_withheld"]
            else:
                assert assessment["references"][0].startswith(FACT + "@")
                assert assessment["source_only_refs"] == assessment["references"]
            with store.transaction(write=False) as tx:
                assert not evaluation_delivered(
                    tx, CASE, ctx["instance_handle"], refs["evaluation"]
                )
        if n == 4:
            [assessment] = ctx["workbench"]["evaluations"]
            assert assessment["ref"] == refs["evaluation"]
        return [WAIT]

    if scenario == "restart":
        original = loop._turn

        async def interruption(storage, case, actor, *args, **kwargs):
            with storage.transaction(write=False) as tx:
                if actor == tx.execution(case)[0] and any(
                    event.get("outcome") == "REPORTED" for _, event in tx.pending(case, actor)
                ):
                    raise RuntimeError("interrupted before REPORT wire")
            return await original(storage, case, actor, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(loop, "_turn", interruption)
            # Install the HTTP Mock SDK in outer scope so the restarted app uses the
            # same simulated peer with no duplicated provider-side cognition.
            with pytest.raises(RuntimeError, match="interrupted before REPORT wire"):
                await diagnose(store, monkeypatch, respond)
        with store.transaction(write=False) as tx:
            root = tx.execution(CASE)[0]
            assert refs["evaluation"]
            assert not evaluation_delivered(tx, CASE, root, refs["evaluation"])
            assert tx.get(CASE).status == "RUNNING"
        restarted = VerificationCaseApplication(
            environment=OfflineEnvironment(),
            domain_store=SQLiteDomainStore(store.path),
            root=GDA, workbench_enabled=True,
            model_factory=lambda trace, roles: OpenAIStructuredModel(
                trace,
                api_key="offline",
                model=None,
                roles=roles,
                base_url="https://mock.invalid/v1",
                context_limit_tokens=8192,
            ),
        )
        recovered = await restarted.recover_diagnosis(CASE)
        assert recovered["checkpoint_status"] == "COMPLETE"
    elif scenario == "invalidated_source":
        original = loop._turn
        withdrawn = False

        async def invalidate(storage, case, actor, *args, **kwargs):
            nonlocal withdrawn
            with storage.transaction() as tx:
                if (
                    actor == tx.execution(case)[0]
                    and not withdrawn
                    and any(
                        event.get("outcome") == "REPORTED" for _, event in tx.pending(case, actor)
                    )
                ):
                    tx.mark_evidence_invalid(case, FACT, "Source withdrawn before delivery.")
                    withdrawn = True
            return await original(storage, case, actor, *args, **kwargs)

        monkeypatch.setattr(loop, "_turn", invalidate)
        await diagnose(store, monkeypatch, respond)
        assert withdrawn
    else:
        await diagnose(store, monkeypatch, respond)

    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        root = tx.execution(CASE)[0]
        log = tx.diagnosis_events(CASE)
        assert evaluation_delivered(tx, CASE, root, refs["evaluation"])
        assert counts[HVA] == 3
        assert len([e for e in log if e["kind"] == "independent_evaluation"]) == 1
        assert len([e for e in log if e.get("outcome") == "REPORTED"]) == 1
        assert tx.get(CASE).diagnosis_result is None
