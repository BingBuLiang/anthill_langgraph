"""Read-only contract replay of frozen baseline-01 and Q1 response cuts."""

import json
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
from os import environ
from pathlib import Path
from sqlite3 import connect
from types import SimpleNamespace

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.budget import BudgetLedger
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace, recover_diagnosis_trace
from anthill.case.evidence_access import EvidenceAccess
from anthill.evidence.receipts import Receipt
from anthill.host import report_authority
from anthill.contracts.errors import ContractViolation
from anthill.communication.delivery import committed_report
from anthill.evidence.references import evidence_pin
from anthill.reasoning.versions import note_cognition_delivery
from anthill.case.orchestration.decision_admission import admit_response
from anthill.evidence.decision_basis import evidence_version
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.host.permissions import ReadPermissionPolicy
from anthill.evidence.references import ReferenceIssue, resolve_evidence
from anthill.reasoning.versions import bind_delivered_version
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.case import OutputSpec
from anthill.contracts.cognition import CognitionCommit
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.communication.messages import VerificationReport
from anthill.agents.general_diagnosis.native_tools import (
    diagnosis_native_action,
    diagnosis_native_tools,
)
from anthill.agents.general_diagnosis.supervisor import DiagnosisTurn
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

ARCHIVE_ROOT = Path(environ.get(
    "ANTHILL_READONLY_CT_ARCHIVES", Path(__file__).resolve().parents[2] / ".anthill/ctbench",
))
ARCHIVE = ARCHIVE_ROOT / "20261208-p2-ca3-strategy-live/baseline-01"
MANUAL_RUN = ARCHIVE_ROOT / "20261208-210334-Q1"
RECORDED_TURNS = [(14, 369), (15, 404), (16, 439), (17, 450)]
if environ.get("ANTHILL_STABILIZATION_Q1_REPLAY") == "1":
    RECORDED_TURNS.extend(((21, 545), (22, 577)))


def body(sequence, direction, archive=ARCHIVE):
    return json.loads((archive / "sdk" / f"{sequence:04d}-{direction}.json").read_text())["body"]


class _HistoricalPrefix(DomainTransaction):
    """Real read-only SQLite material/authority; only the journal view is pinned."""

    def __init__(self, db, *, raw_for, case_id, through, history):
        super().__init__(db, raw_for=raw_for)
        self._selected_case = case_id
        self._through = through
        self._history = tuple(history)

    def diagnosis_events(self, requested_case_id):
        assert requested_case_id == self._selected_case
        prefix = super().diagnosis_events(requested_case_id)[:self._through]
        assert prefix == self._history
        return prefix


def translated(arguments):
    """Map field roles from the immutable call, without upgrading claims or findings."""
    [anchor] = arguments["anchors"]
    [hypothesis] = arguments["selected_hypotheses"]
    [symptom] = arguments["explained_symptoms"]
    span = anchor["span_ref"] if isinstance(anchor["span_ref"], str) else anchor["evidence_ref"]
    quote = (
        anchor["span_ref"]["quote"].splitlines()
        if isinstance(anchor["span_ref"], dict) else []
    )
    if not quote:
        earlier = json.loads(body(15, "response")["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
        quote = earlier["anchors"][0]["span_ref"]["quote"].splitlines()
    return {
        "decision": "complete",
        "summary": arguments["causal_adequacy"]["rationale"],
        "selected": [{
            "hypothesis": hypothesis, "reports": arguments["report_refs"],
            "anchor": {
                "device": anchor["device"], "kind": anchor["kind"], "object": quote[0],
                **({"fault_kind": "INCORRECT"} if anchor["kind"] == "CONFIGURATION" else {}),
                "entry": quote[1].strip(), "evidence": span,
            },
        }],
        "basis": arguments["causal_adequacy"]["evidence_refs"],
        # The historical contract requested an ID; in the new single-symptom contract,
        # reuse the agent's own explicit causal contribution when it only supplied an ID.
        "explained_symptoms": [
            anchor["contribution"] if symptom == "symptom-1"
            else symptom + ". " + anchor["contribution"]
        ],
        "alternatives": arguments["alternatives"],
    }


def manual_response_cut(store, case, history, through, destination):
    """Restore only the attested read-only Q1 authority needed by these two cuts."""
    from ctbench_p2_inputs import RecordedMaterialFixture, recorded_fixture_db

    case_id = case.case_id
    assert through in {545, 577}
    accepted = history[577]
    assert accepted["kind"] == "diagnosis_turn"
    assert accepted["payload"]["diagnostic_decision"] == "complete"
    assert case.diagnosis_result is not None
    assert case.revision == case.diagnosis_result.case_revision
    revision = case.diagnosis_result.proposal.case_revision
    assert accepted["payload"]["proposal"]["case_revision"] == revision == case.revision - 1
    assert history[547]["kind"] == "diagnosis_read_context"
    assert history[547]["payload"]["case_revision"] == revision
    assert all(row["payload"]["case_revision"] == revision for row in history[540:577]
               if row["kind"] == "diagnosis_read_context")
    # Neither last respond attempt advances the investigation scope. No evidence read,
    # invalidation, or quotation is created after the earliest replay cut.
    assert not {e["kind"] for e in history[545:]} & {
        "diagnosis_read", "scoping_read", "evidence_access", "evidence_window_delivered",
        "verification_action_result", "verification_report", "verification_report_delivered",
    }
    at = datetime.fromisoformat(history[through - 1]["recorded_at"])
    assert history[through - 1]["kind"] == "native_tool_arguments"
    with recorded_fixture_db(store.path) as (source, _), closing(connect(destination)) as db:
        source.backup(db)
        cut_case = case.model_copy(update={"status": CaseStatus.RUNNING, "revision": revision,
                                           "diagnosis_result": None})
        with db:
            db.execute(
                "DELETE FROM diagnosis_events WHERE case_id = ? AND sequence > ?", (case_id, through),
            )
            db.execute("UPDATE cases SET revision = ?, payload = ? WHERE case_id = ?",
                       (revision, cut_case.model_dump_json(), case_id))

    class ReadOnlyCut(RecordedMaterialFixture):
        def raw_outputs(self, owner):
            return store.raw_outputs(owner)

        @contextmanager
        def transaction(self, *, write=True):
            if write:
                raise ValueError("This Q1 authority snapshot is read-only")
            with recorded_fixture_db(self.path) as (db, _):
                db.execute("BEGIN")
                yield DomainTransaction(db, raw_for=self.raw_outputs)

    replay = ReadOnlyCut(destination)
    with replay.transaction(write=False) as tx:
        assert tx.get(case_id) == cut_case
        assert tx.diagnosis_events(case_id) == history[:through]
        assert tx.scope(case_id).revision == accepted["payload"]["proposal"]["scope_revision"] == 0
        assert len(tx.observations(case_id)) == 8
        assert all(row.collected_at <= at for row in tx.observations(case_id))
        assert all(row.version.observed_at <= at for row in tx.evidence(case_id))
        # All available Span references derive from authentic prefix journal deliveries.
        assert not tx.spans(case_id) and not tx.case_invalidations(case_id)
    return replay, cut_case, at


@pytest.mark.parametrize(("sequence", "through"), RECORDED_TURNS)
async def test_recorded_response_uses_confirmed_historical_scope(
    sequence, through, record_property, monkeypatch, tmp_path,
):
    manual = sequence >= 21
    archive = MANUAL_RUN if manual else ARCHIVE
    if not manual and not archive.is_dir():
        pytest.skip("The private baseline-01 capture is required for historical replay.")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from ctbench_p2_inputs import RecordedMaterialFixture, recorded_fixture_db

    class ImmutableArchive(RecordedMaterialFixture):
        @contextmanager
        def transaction(self, *, write=True):
            if write:
                raise ValueError("Cannot write to the historical replay")
            with recorded_fixture_db(self.path) as (db, version):
                assert version == 13
                assert not db.execute(
                    "select name from sqlite_master where name = 'communication_envelopes'"
                ).fetchone(), "Legacy recordings did not contain v16 envelope authority"
                db.execute("BEGIN")
                yield DomainTransaction(db, raw_for=self.raw_outputs)

    store = ImmutableArchive(archive / "state.sqlite3")
    result_path = archive / (f"{archive.name}.json" if manual else "result.json")
    case_id = json.loads(result_path.read_text())["case_id"]
    archive_files = (
        store.path, result_path, *(archive / "sdk" / f"{sequence:04d}-{kind}.json"
                                   for kind in ("request", "response")),
    )
    fingerprints = {path: sha256(path.read_bytes()).hexdigest() for path in archive_files}

    def assert_original_unchanged():
        assert {path: sha256(path.read_bytes()).hexdigest() for path in archive_files} == fingerprints

    with store.transaction(write=False) as tx:
        archived = tx.get(case_id)
        scope = tx.scope(case_id)
        all_events = tx.diagnosis_events(case_id)
        history = all_events[:through]
        evidence = {row.evidence_id: row for row in tx.evidence(case_id)}
        observations = {row.observation_id: row for row in tx.observations(case_id)}
    replay, cutoff_case = store, archived
    if manual:
        replay, cutoff_case, cutoff_clock = manual_response_cut(
            store, archived, all_events, through, tmp_path / "authority.sqlite3",
        )
        # Re-evaluate applicability at the recorded cut, separately from present-day freshness.
        class HistoricalClock(datetime):
            instant = cutoff_clock

            @classmethod
            def now(cls, tz=None):
                if tz is not None:
                    return cls.instant.astimezone(tz)
                return cls.instant.replace(tzinfo=None)

        monkeypatch.setattr(report_authority, "datetime", HistoricalClock)
    trace = DiagnosisTrace(case_id, None)
    trace.events[:] = history
    epochs = ContextEpochs(**{
        key: next(iter(evidence.values())).version.model_dump()[key]
        for key in ContextEpochs.model_fields
    })
    policy = ReadPermissionPolicy.for_task(archived.task)

    def permitted(row):
        if not scope.observes(row.device):
            return False
        policy.check(archived.task, row.request)
        return True

    scope_receipts = [
        event["payload"] for event in history
        if event["kind"] == "evidence_window_delivered"
        and event["payload"].get("substantive") and event["payload"].get("evidence_ref")
        and event["payload"]["actor"].startswith("diagnosis.general:")
    ]
    [actor] = {row["actor"] for row in scope_receipts}
    access = EvidenceAccess(
        store=replay, case=lambda: cutoff_case, actor=actor, allow_text=True, budget=BudgetLedger({}),
        epochs=epochs, trace=trace, remaining_seconds=lambda: 10, persist_budget=lambda _: None,
        permits_observation=permitted,
    )
    for row in scope_receipts:
        source, raw = replay.authorized_raw_ref(cutoff_case, row["observation_id"], row["stream"])
        assert raw.digest == row["blob_digest"] and source.case_id == case_id
        receipt = Receipt(
            case_id, source.observation_id, row["stream"], row["start_byte"], row["end_byte"],
            row["blob_digest"], row["slice_digest"], raw, row["epoch_match"],
            access._epoch_snapshot(source)[1], archived.task.revision,
        )
        with replay.transaction(write=False) as tx:
            span = tx.span(case_id, row["evidence_ref"], include_delivered=True)
        assert span is not None
        assert (span.observation_id, span.stream, span.start_byte, span.end_byte,
                span.blob_digest, span.slice_digest) == (
            receipt.observation_id, receipt.stream, receipt.start, receipt.end,
            receipt.blob_digest, receipt.slice_digest,
        )
        data = replay.read_raw_output(
            cutoff_case, source.observation_id, receipt.stream, byte_range=(receipt.start, receipt.end),
        ).data
        assert sha256(data).hexdigest() == receipt.slice_digest
        access.receipts[row["receipt_id"]] = receipt
        access._substantive_receipts.add(row["receipt_id"])

    state = EpistemicState(case_id=case_id)
    reports = {}
    for event in history:
        if event["kind"] == "cognition_committed":
            state.record_cognition(CognitionCommit.model_validate(event["payload"]))
        elif event["kind"] == "verification_report":
            # Preserve the historical correlation key within this archived trace only.
            recorded = dict(event["payload"])
            recorded["request_ref"] = recorded.pop("goal_id")
            report = VerificationReport.model_validate(recorded)
            reports[report.request_ref] = report

    request = body(sequence, "request", archive)
    workbench = json.loads(request["messages"][-1]["content"])["context_pack"]
    versions = {}
    note_cognition_delivery(versions, workbench.get("cognition_graph"),
                            workbench.get("epistemic_state", {}).get("hypotheses", ()))
    delivered_facts = {row["evidence_id"] for row in workbench.get("evidence_summary", ())}

    def resolve(ref, field, *, strict_epochs=False, require_delivery=True):
        row = evidence.get(ref)
        return resolve_evidence(
            case_id, field, ref, row, observations.get(row.observation_id) if row else None,
            active=True, epochs=epochs, strict_epochs=strict_epochs, permitted=permitted,
            delivered=not require_delivery or ref in delivered_facts,
        )[0]

    def material(ref, field, *, delivered=False):
        if ref.startswith("receipt:"):
            assert not delivered
            return ref if access.topology_raw_observation(ref) else None
        if ref.startswith("span:"):
            _, source = access.resolve_span(ref, field, delivered=delivered)
            if not permitted(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            return ref
        return evidence_pin(resolve(ref, field, require_delivery=delivered))

    def bind(ref, field, version, kind):
        return bind_delivered_version(ref, field, current=version, delivered=versions,
                                      request=versions, kind=kind)

    # Product requirements attach to the mapped response. Raw reads still use the
    # original frozen Task and its archived bytes.
    from scripts.run_ctbench import _ctbench_output_spec

    output: OutputSpec = _ctbench_output_spec(archived.task.question)
    case = archived.model_copy(update={"task": archived.task.model_copy(update={"output_spec": output})})
    archived_store = replay
    if not manual:
        assert archived.task.output_spec != output
        archived_store = SimpleNamespace(
            read_raw_output=lambda _, *args, **kwargs: store.read_raw_output(archived, *args, **kwargs),
        )

        @contextmanager
        def archived_prefix_transaction(*, write: bool):
            # C07 checks the producer against the actual durable Task and journal.
            # Do not replace the historical Task with the mapped scoring contract.
            if write:
                raise ValueError("Cannot write to the frozen baseline replay")
            with recorded_fixture_db(store.path) as (db, version):
                assert version == 13
                db.execute("BEGIN")
                yield _HistoricalPrefix(db, raw_for=store.raw_outputs, case_id=case_id,
                                        through=through, history=history)

        archived_store.transaction = archived_prefix_transaction
        archived_store.raw_outputs = store.raw_outputs

    session = SimpleNamespace(
        case=cutoff_case if manual else case, scope=scope, trace=trace, epistemic=state,
        epochs=epochs, access=access,
        store=archived_store,
        committed_observations=list(observations.values()), completed_reports=reports,
        permits_relation_source=permitted, resolve_general_evidence=resolve,
        bind_cognition_version=bind,
        refresh_projection_evidence=lambda: None,
        require_current_model_context=lambda: None,
        ledger=SimpleNamespace(active_for_case=lambda _: tuple(evidence.values())),
    )
    if manual:
        assert output == cutoff_case.task.output_spec
    projector = SimpleNamespace(
        session=session, model_snapshot=(session.case.revision, scope.revision,
                                         evidence_version(epochs, evidence.values())),
        cognition_material=material,
    )
    response = body(sequence, "response", archive)
    message = response["choices"][0]["message"]
    [call] = message["tool_calls"]
    args = json.loads(call["function"]["arguments"])
    if not manual:
        args = translated(args)
    else:
        # Test-only replay adapter. The captured Q1 action denotes an existing
        # incorrect line, but predates the required fault_kind. Never edit the archive.
        for selected in args["selected"]:
            anchor = selected["anchor"]
            if anchor.get("kind", "CONFIGURATION") == "CONFIGURATION":
                anchor["fault_kind"] = "INCORRECT"
    call["function"]["arguments"] = json.dumps(args)
    tools = diagnosis_native_tools({
        "final_turn": sequence == 17,
        "context_pack": {"diagnosis_goal": case.task.goal.model_dump(mode="json"),
                         "output_spec": output.model_dump(mode="json")},
    })
    captured = []

    def provider(sdk_request):
        wire = json.loads(sdk_request.content)
        captured.append(wire)
        assert wire["messages"][-1]["content"] == request["messages"][-1]["content"]
        return httpx.Response(200, json=response)

    sdk = openai.AsyncOpenAI

    def offline_client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))

    monkeypatch.setattr(openai, "AsyncOpenAI", offline_client)
    model = OpenAIStructuredModel(
        trace, api_key="fixture", base_url="https://fixture.invalid/v1", model="fixture",
        roles=AgentRoleRegistry.from_package(),
    )
    returned = await model.propose_tools(
        "diagnosis.general", request["messages"][0]["content"], request["messages"][1:], tools,
    )
    [wire] = captured
    tool = next(item["function"] for item in wire["tools"] if item["function"]["name"] == "respond")
    record_property("wire_respond_sha256", sha256(json.dumps(
        tool, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest())
    record_property("wire_respond_bytes", len(json.dumps(tool, separators=(",", ":")).encode()))
    complete = tool["parameters"]["oneOf"][0]["properties"]
    assert complete["explained_symptoms"]["items"]["type"] == "string"
    assert complete["explained_symptoms"]["maxItems"] == 1
    import re
    basis = re.compile(complete["basis"]["items"]["pattern"])
    assert basis.match("E12") and basis.match("claim:existing")
    assert not basis.match("E12oops") and not basis.match("span:internal")
    action = diagnosis_native_action(returned, tools)
    if manual:
        turn = DiagnosisTurn(action=action)

        def admit(action):
            return admit_response(projector, turn.model_copy(update={"action": action}),
                                  action_identity=("recorded", call["id"]), action_digest="recorded")

        [report_event] = [row for row in history if row["kind"] == "verification_report"]
        [report] = reports.values()
        assert report_event["epistemic_commit"]["task"] == session.case.task.model_dump(mode="json")
        with replay.transaction(write=False) as tx:
            # v13 never issued a formal v16 envelope. An authentic and once
            # delivered historic body is not an alternate RCA authority.
            with pytest.raises(ContractViolation, match="VERIFICATION_REPORT_ENVELOPE_MISMATCH"):
                committed_report(tx, case_id, report_event["payload"])
            assert not report_authority.report_disclosable(session, report, material)
            assert report_authority.assess_reports(
                session, report.target_ref, material, tx=tx,
            ) == (set(), set(), False)

        candidate, issue = admit(action)
        with replay.transaction(write=False) as tx:
            assert tx.get(case_id) == cutoff_case and tx.diagnosis_events(case_id) == tuple(history)
        record_property("historical_sdk", sequence)
        record_property("historical_cut_event_sequence", through)
        record_property("authority_clock", cutoff_clock.isoformat())
        record_property("as_of_report_verdict", "LEGACY_NO_V16_AUTHORITY")
        record_property("candidate_present", candidate is not None)
        record_property("candidate_persisted", False)
        record_property("response_admission", json.dumps(issue, ensure_ascii=False))
        assert candidate is None and issue is not None
        codes = {row["code"] for row in issue["errors"]}
        if sequence == 21:
            assert {"DIAGNOSIS_BASIS_WRONG_TYPE", "RCA_INVALID_SYMPTOM"} <= codes
        else:
            assert codes == {"RCA_REPORT_NOT_DELIVERED"}
            [item] = action.selected
            conflicting = item.model_copy(update={"anchor": item.anchor.model_copy(
                update={"fault_port": "Vlanif121"},
            )})
            _, conflict = admit(action.model_copy(update={"selected": (conflicting,)}))
            assert any(row["field"] == "selected[0].anchor.fault_port" for row in conflict["errors"])
            ambiguous = item.model_copy(update={"anchor": item.anchor.model_copy(update={
                "fault_reason": "OSPF configuration error", "fault_port": None, "destination": None,
            })})
            _, ambiguity = admit(action.model_copy(update={"selected": (ambiguous,)}))
            assert any(row["field"] == "selected[0].anchor.fault_reason" for row in ambiguity["errors"])
            access.receipts.clear()
            _, no_receipt = admit(action)
            assert "EVIDENCE_SPAN_NOT_DELIVERED" in {row["code"] for row in no_receipt["errors"]}
        recovered = recover_diagnosis_trace(store, case_id)
        assert recovered["diagnostic_decision"] == "complete"
        assert recovered["rendered_answer"] == "CORE_SW_01;Vlanif120;interface IP error"
        assert "causal_adequacy" not in recovered["diagnosis_result"]["proposal"]
        assert "investigation_value" not in recovered["diagnosis_result"]["proposal"]
        assert_original_unchanged()
        return
    review = TurnAdmissionService(session, projector, None, None, lambda: 0, set(), None)
    issue = review.review_native_decision(
        action, sequence, "LLM_LAST_CALL" if sequence == 17 else None,
        ("historical-contract-replay", call["id"]),
    )
    assert session.case.diagnosis_result is None
    record_property("historical_sdk", sequence)
    record_property("mapped_admission", json.dumps(issue, ensure_ascii=False, sort_keys=True))
    if sequence in {15, 17}:
        assert len(args["basis"]) == 6 and all(ref.startswith("span:") for ref in args["basis"])
    assert "CTBENCH_ANSWER_FIELDS" in {row["code"] for row in issue["errors"]}
    # The genuine old REPORT is present, but cannot certify the separately mapped
    # scoring Task under the current producer-authority check.
    assert [row["code"] for row in issue["errors"] if row["field"] == "selected[0].reports"] == [
        "RCA_REPORT_NOT_DELIVERED",
    ]
    assert not any(row["field"].startswith("basis[") for row in issue["errors"])
    assert not any(row["field"].startswith("explained_symptoms") for row in issue["errors"])
    assert any(row["code"] == (
        "HYPOTHESIS_WRONG_TYPE" if sequence == 16 else "SELECTED_HYPOTHESIS_IS_ALTERNATIVE"
    ) for row in issue["errors"])
    historical = recover_diagnosis_trace(store, case_id)
    assert historical["diagnostic_decision"] is None and historical["execution_status"] == "STOPPED"
    assert_original_unchanged()
