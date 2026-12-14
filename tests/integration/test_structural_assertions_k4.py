"""Actual native structural writes with authorized inert material and transactional failures."""

from collections import Counter
from datetime import UTC, datetime
from sqlite3 import OperationalError
from types import SimpleNamespace

import pytest

from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore

from test_runtime_evaluation import CASE, GDA, WAIT, OfflineEnvironment, diagnose


SCOPING = "diagnosis.scoping"
CFG = "cfg:fixture"
STATE = "state:fixture"


class StructuralEnvironment(OfflineEnvironment):
    inventory_source_ref = None
    snapshot = SimpleNamespace(config_epoch=CFG, state_epoch=STATE)


def archive_raw(
    store, sample="shape", text="Local interface eth0 is UP.\n", *,
    device="EXAMPLE", command=None, platform=None,
):
    """Fixture source only; any capability, scope grant and receipt must come from Runtime."""
    blob = text.encode()
    digest = store.raw_outputs(CASE).put(blob)
    now = datetime.now(UTC)
    with store.transaction() as tx:
        ops = tx.get(CASE).task.allowed_operations
        operation = "READ_CLI" if command else "READ_LLDP_NEIGHBORS"
        assert operation in ops
        request = ReadRequest(
            request_id=f"read:{sample}", case_id=CASE, device=device, operation=operation,
            args={"command": command} if command else {},
        )
        obs = ObservationRecord(
            case_id=CASE, observation_id=f"obs:{sample}", request_id=request.request_id,
            device=device, operation=operation, request=request, status="SUCCEEDED",
            collected_at=now, raw_archive_status="AVAILABLE",
            payload={"config_epoch": CFG, "state_epoch": STATE, **(
                {"executed_command": command, "platform": platform} if command else {}
            )},
            raw_output_refs=(RawOutputRef(
                stream="stdout", digest=digest, captured_bytes=len(blob), capture_complete=True,
            ),),
        )
        tx.append_observation(obs)
        tx.append_evidence(EvidenceRecord(
            case_id=CASE, evidence_id=f"ev:{obs.observation_id}:raw-cli",
            observation_id=obs.observation_id, subject_key="sample-archive", origin="OBSERVED_STATE",
            fact={"kind": "raw_cli", "archive_digest": digest},
            coverage=Coverage(domain="fixture", completeness="PARTIAL", negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=now, config_epoch=CFG, state_epoch=STATE),
            parser_version="fixture",
        ))
    return obs.observation_id


def restore(ref):
    return "restore_evidence", {"observation_ids": [ref]}


def assert_items(*items):
    return "assert_structure", {"operations": list(items)}


def item(pin, subject="EXAMPLE interface eth0", **extra):
    return {"op": "upsert_node", "id": subject, "type": "interface", "sources": [pin], "basis": "observed", **extra}


def records(store, name):
    with store.transaction(write=False) as tx:
        return [row for row in tx.diagnosis_events(CASE)
                if row["kind"] == "action" and row["name"] == name]


def graph(store):
    with store.transaction(write=False) as tx:
        return tx.topology(CASE)


async def structural_case(store, monkeypatch, respond, *, environment=None, **options):
    return await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=environment or StructuralEnvironment(),
        allow_model_raw_output=True, **options,
    )


@pytest.mark.parametrize("forged", [False, True])
async def test_per_item_admission_preserves_real_prefix_and_actual_sdk_span(
    tmp_path, monkeypatch, forged,
):
    store = SQLiteDomainStore(tmp_path / "structure.db")
    turns = 0

    def respond(context):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [restore(archive_raw(store))]
        if turns == 2:
            [read] = context["workbench"]["feedback"]
            pin = read["result"]["material_ref"]
            assert pin in context["workbench"]["material_refs"]
            bad = item("span:forged") if forged else {"subject": "private-invalid", "basis_refs": []}
            return [assert_items(item(pin), bad)]
        return [WAIT]

    _, wires = await structural_case(store, monkeypatch, respond)
    [submit] = records(store, "assert_structure")
    assert submit["outcome"] == "EXECUTED"
    accepted, rejected = submit["result"]["operations"]
    assert accepted["ok"] and not rejected["ok"]
    assert list(graph(store).nodes) == ["EXAMPLE interface eth0"]
    assert not graph(store).edges
    assert "private-invalid" not in str(wires)


async def test_structural_fault_rolls_back_same_action_not_an_earlier_native_action(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "atomic.db")
    turns = 0
    pin = None
    original = DomainTransaction.append_diagnosis_event

    def fault(self, case_id, sequence, event):
        if (event["kind"] == "action" and event["name"] == "assert_structure"
                and event["ordinal"] == 1):
            raise OperationalError("injected audit fault")
        return original(self, case_id, sequence, event)

    def respond(context):
        nonlocal turns, pin
        turns += 1
        if turns == 1:
            return [restore(archive_raw(store, text="Local interface eth0 and interface eth1.\n"))]
        if turns == 2:
            [read] = context["workbench"]["feedback"]
            pin = read["result"]["material_ref"]
            return [assert_items(item(pin)), assert_items(item(pin, "EXAMPLE interface eth1"))]
        return [WAIT]

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fault)
    with pytest.raises(OperationalError, match="audit fault"):
        await structural_case(store, monkeypatch, respond)
    [accepted] = records(store, "assert_structure")
    assert accepted["ordinal"] == 0
    assert list(graph(store).nodes) == ["EXAMPLE interface eth0"]


async def test_handoff_transfers_task_not_sender_capture_receipts(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "handoff.db")
    turns = Counter()
    pin = None

    def respond(context):
        nonlocal pin
        actor = context["capability"]
        turns[actor] += 1
        n = turns[actor]
        if actor == SCOPING and n == 1:
            return [restore(archive_raw(store))]
        if actor == SCOPING and n == 2:
            [read] = context["workbench"]["feedback"]
            pin = read["result"]["material_ref"]
            return [("handoff", {"receiver": GDA, "content": "Continue using lawful material.",
                                  "references": [pin]}), WAIT]
        if actor == GDA and n == 1:
            assert context["events"][0]["message"]["references"] == [pin]
            assert pin not in context["workbench"]["material_refs"]
            assert not context["workbench"]["feedback"]
            return [("submit_claims", {"claims": [{
                "ref": "local:guess", "statement": "The fixture claims a link.",
                "basis_refs": [pin],
            }]})]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    [denied] = records(store, "submit_claims")
    assert denied["outcome"] == "REJECTED"
    assert not graph(store).edges


async def test_invalidated_source_filters_whole_group_and_exact_delivery(tmp_path, monkeypatch):
    from test_runtime_evaluation import feedback_from_wire
    store = SQLiteDomainStore(tmp_path / "groups.db")
    submitted = []
    snapshots = []
    observed = []

    def respond(ctx):
        n = len(submitted)
        feedback = feedback_from_wire(ctx, submitted[-1])
        if n == 1:
            observed.extend(archive_raw(store, sample=sample, text=sample) for sample in ("one", "two"))
            return [restore(key) for key in observed]
        if n == 2:
            one, two = [row["result"]["material_ref"] for row in feedback]
            return [assert_items(
                item(one, "N", sources=[one, two], properties={"exclusive": "withdrawn"}),
                item(two, "N", basis="inferred", properties={"retained": None}),
                item("E999999", "Unknown"),
                item("task:question", "gap", basis="unresolved", note="Not inspected"),
                item("task:question", "wrong"),
            )]
        if n == 3:
            assert [r["ok"] for r in feedback[0]["result"]["operations"]] == [True, True, False, True, False]
            with store.transaction() as tx:
                tx.mark_evidence_invalid(CASE, f"ev:{observed[0]}:raw-cli", "expired")
            return [("query_topology", {"node": "N"})]
        if n == 4:
            [row] = feedback[0]["result"]["nodes"]
            assert list(row["properties"]) == ["retained"]
            assert row["properties"]["retained"][0]["value"] is None
            assert [group["basis"] for group in row["supports"]] == ["inferred"]
            snapshots.extend(p for p in ctx["workbench"]["material_refs"] if p.startswith("topology:node:N@"))
        return [WAIT]

    await structural_case(store, monkeypatch, respond, submitted=submitted)
    [pin] = snapshots
    with store.transaction(write=False) as tx:
        archived = tx.topology_at(CASE, pin)
        assert list(archived.properties) == ["retained"]
        assert len(tx.topology(CASE).nodes["N"].supports) == 2
