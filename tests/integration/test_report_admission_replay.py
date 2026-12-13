"""Read-only regression with the original Q37 envelopes, receipts and archived captures."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from anthill.reasoning.epistemic_history import EPISTEMIC_SCHEMA_VERSION
from anthill.reasoning.epistemic_recovery import recover_epistemic_projection
from anthill.host import report_authority
from anthill.evidence.anchors import bind_missing_entry
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import ResponseAnchor
from anthill.workbench.cognition import cognition_view
from anthill.network.capabilities import CapabilityRegistry


def test_archived_descriptor_and_receipts_without_upgrading_v16_report(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    archive = root / ".anthill/ctbench/20261212-125220-Q37"
    db_path = archive / "state.sqlite3"
    if not db_path.is_file():
        pytest.skip("Requires the local archived Q37 run")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    from ctbench_p2_inputs import RecordedMaterialFixture, recorded_fixture_db, sdk_record

    digest = sha256(db_path.read_bytes()).digest()
    run = json.loads((archive / f"{archive.name}.json").read_bytes())
    case_id = run["case_id"]

    class FixtureTransaction(DomainTransaction):
        def diagnosis_events(self, requested):
            events = super().diagnosis_events(requested)
            # Only the in-memory test input changes schema. No replay authority is synthesized.
            for event in events:
                if commit := event.get("epistemic_commit"):
                    assert commit.pop("freshness_seconds") == 600
                    assert commit["schema_version"] == 5
                    commit["schema_version"] = EPISTEMIC_SCHEMA_VERSION
            return events

    class Fixture(RecordedMaterialFixture):
        @contextmanager
        def transaction(self, *, write=True):
            assert not write
            with recorded_fixture_db(self.path) as (db, version):
                assert version == 16
                yield FixtureTransaction(db, raw_for=self.raw_outputs)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    store = Fixture(db_path)
    monkeypatch.setattr(report_authority, "datetime", Clock)
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        events = tx.diagnosis_events(case_id)
        [checkpoint] = [e["epistemic_commit"] for e in events if e["kind"] == "verification_report"]
        epochs = ContextEpochs.model_validate(checkpoint["epochs"])
        times = [
            datetime.fromisoformat(e["recorded_at"])
            for e in events
            if e["kind"] == "diagnosis_turn_rejected"
        ]
        assert len(times) == 7 and times[-1] - times[0] > timedelta(seconds=600)
        for instant in (times[0], times[2], times[-1], datetime.now(UTC) + timedelta(days=2)):
            projection = recover_epistemic_projection(
                tx,
                store,
                case,
                events,
                epochs=epochs,
                host_policy=None,
                allow_raw=True,
                capabilities=CapabilityRegistry(()),
                parser_versions=frozenset(),
                render_graph=cognition_view,
            )
            # A v16 assignment has no v19 REQUEST. Never upgrade it into an eligible report.
            assert not projection["verification_reports"]

        [report] = [event["payload"] for event in events if event["kind"] == "verification_report"]
        for number in range(33, 39):
            call = sdk_record(archive, number, "response")["body"]["choices"][0]["message"][
                "tool_calls"
            ][0]
            [selected] = json.loads(call["function"]["arguments"])["selected"]
            assert selected["reports"] == [report["report_ref"]]
            anchor = ResponseAnchor.model_validate(selected["anchor"])
            span = tx.span(case_id, anchor.evidence, include_delivered=True)
            source = tx.observation(case_id, span.observation_id)
            [receipt] = [
                e["payload"]
                for e in events
                if e["kind"] == "evidence_window_delivered"
                and e["payload"]["actor"].startswith("diagnosis.general:")
                and e["payload"].get("evidence_ref") == anchor.evidence
            ]
            assert receipt["substantive"] and receipt["slice_digest"] == span.slice_digest
            key = receipt["receipt_id"]
            access = SimpleNamespace(
                receipts={
                    key: SimpleNamespace(
                        start=receipt["start_byte"],
                        end=receipt["end_byte"],
                        slice_digest=receipt["slice_digest"],
                    )
                }
            )
            binding = SimpleNamespace(span=span, citation_receipt_ids=(key,))
            scope, _, receipts = bind_missing_entry(
                anchor, binding, source, "anchor", config_epoch=epochs.config_epoch, access=access,
                read_capture=lambda digest, length: store.raw_outputs(case_id).read_capture(
                    digest, length, account=lambda _: None,
                ),
            )
            assert receipts == (key,) and scope.path == anchor.object
    assert sha256(db_path.read_bytes()).digest() == digest
