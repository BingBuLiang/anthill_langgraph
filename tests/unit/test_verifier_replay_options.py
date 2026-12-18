"""Replay action metadata cannot carry fact values or grant a verifier citation."""

from types import SimpleNamespace as NS

from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import READ_CLI
from anthill.network.vrp_topology import FACT


def test_reuse_flag_needs_matching_authorized_option_source_epochs_and_cache():
    epochs = {"config_epoch": "config", "state_epoch": "state"}
    devices = ["OK", "WRONG-EPOCH", "EXPIRED", "DISALLOWED", "WRONG-CACHE", "RAW"]
    options = [{"device": d, "scope": {}, "args": {"command": "read sample"}} for d in devices]
    sources = {
        d: NS(
            observation_id=d,
            payload={**epochs, **({"state_epoch": "past"} if d == "WRONG-EPOCH" else {})},
            request=NS(
                operation=READ_CLI,
                device=d,
                args={"command": "read sample"},
                scope=NS(model_dump=lambda **_: {}),
            ),
        )
        for d in [*devices, "OUTSIDE-MENU"]
    }
    records = [
        NS(
            observation_id=d,
            fact={"kind": "raw_cli" if d == "RAW" else FACT, "private": "not an affordance"},
            version=NS(**epochs),
        )
        for d in sources
    ]
    owner = NS(
        runner=NS(
            session=NS(
                epochs=NS(model_dump=lambda: epochs),
                case=NS(case_id="synthetic"),
                ledger=NS(active_for_case=lambda _: records),
            ),
            read_coordinator=NS(
                committed_read_feedback=lambda req: NS(
                    observation_id=req.device if req.device != "WRONG-CACHE" else "other",
                    status=ObservationStatus.SUCCEEDED,
                    truncated=False,
                )
            ),
        ),
        visible_rows=lambda: [s for d, s in sources.items() if d != "DISALLOWED"],
        observation_is_fresh=lambda s: s.observation_id != "EXPIRED",
    )
    _VerificationAssignmentSession.annotate_replay_options(
        owner,
        options,
        lambda *_: "NORMALIZED_FACTS_POSSIBLE",
    )
    assert [o["device"] for o in options] == devices
    assert [o["device"] for o in options if o.get("prior_sealed_capture")] == ["OK"]
    assert all(
        set(o) <= {"device", "scope", "args", "replay_projection", "prior_sealed_capture"}
        for o in options
    )
