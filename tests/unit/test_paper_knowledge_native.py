"""Native adapter regressions on neutral fake Host objects only."""

from types import SimpleNamespace as NS

from anthill.paper_knowledge import Observation, Role, Truth, native


def test_reference_syntax_is_strict_and_contextual():
    good = b"route-map P permit 20\n match ip address prefix-list TEST\n!\n"
    assert native._reference_name(good) == "TEST"
    assert native._reference_name(b" description match ip address prefix-list TEST\n") is None
    assert native._reference_name(good.replace(b"match", b"no match")) is None
    assert native._reference_name(good.replace(b"TEST", b"A B")) is None
    assert native._reference_name(good[:-2]) == "TEST"
    assert native._reference_name(good[:-2].rstrip()) is None
    assert (
        native._reference_name(
            good.replace(b"!\n", b"route-map Q permit 1\n match ip address prefix-list OTHER\n")
        )
        is None
    )


def test_only_current_full_report_can_change_truth():
    base = {"applicable": True, "coverage": "FULL_MECHANISM", "verdict": "REFUTED"}
    assert native._truth({"reports": [base]}) == Truth.REFUTED
    assert native._truth({"reports": [{**base, "applicable": False}]}) == Truth.ACTIVE
    assert native._truth({"reports": [{**base, "coverage": "PARTIAL"}]}) == Truth.ACTIVE
    assert native._truth({"reports": [base, {**base, "verdict": "SUPPORTED"}]}) == Truth.ACTIVE


def test_positive_only_registry():
    methods = native.reviewed_methods()
    assert len(methods) == 2
    assert all(
        m.roles == frozenset({Role.GDA, Role.HVA}) and m.exploration_only and m.supportive_only
        for m in methods
    )
    assert all("UNKNOWN" in m.stop for m in methods)


def test_reference_check_requires_exact_authority_and_capture(monkeypatch):
    payload = b"route-map P permit 10\n match ip address prefix-list TEST\n!\n"
    source = NS(
        raw_output_refs=(
            NS(
                stream="stdout",
                digest="d",
                capture_complete=True,
                truncated=False,
                captured_bytes=len(payload),
            ),
        ),
        truncated=False,
    )

    class Tx:
        def observation(self, *_):
            return source

        def raw_outputs(self, *_):
            return NS(read_range=lambda *a, **kw: NS(data=payload))

    tx = Tx()
    monkeypatch.setattr(native, "is_configuration_source", lambda _: True)
    monkeypatch.setattr(native, "configuration_capture", lambda _: (None, b"end"))
    monkeypatch.setattr(native, "_search_budget", lambda *_: True)
    captures = (
        (
            Observation("router", "receipt", "configuration capture"),
            "O1",
            "show running-config",
            0,
            len(payload),
        ),
    )
    menu = [{"function": {"name": "search_observations"}}]
    result = native._rcc_check(tx, "c", "a", "router", captures, menu, lambda *_: True)
    assert result and '"O1"' in result.argument and "ip prefix-list TEST " in result.argument
    assert native._rcc_check(tx, "c", "a", "router", captures, menu, lambda *_: False) is None
    assert native._rcc_check(tx, "c", "a", "router", captures, [], lambda *_: True) is None
    source.raw_output_refs[0].capture_complete = False
    assert native._rcc_check(tx, "c", "a", "router", captures, menu, lambda *_: True) is None
    source.raw_output_refs[0].capture_complete = True
    monkeypatch.setattr(native, "_search_budget", lambda *_: False)
    assert native._rcc_check(tx, "c", "a", "router", captures, menu, lambda *_: True) is None


def test_hva_rejects_wrong_assignment_and_excludes_sibling(monkeypatch):
    class Tx:
        def instances(self, *_):
            return {"a": {"capability": native.VERIFIER, "status": "RUNNING"}}

        def active_request(self, *_):
            return "my-request"

        def relations(self, *_):
            return {"my-request": ("g", "a")}

        def actor_events(self, *a, **kw):
            return ()

    tx = Tx()
    monkeypatch.setattr(native, "formal_request", lambda *_: "hyp:mine@1")
    monkeypatch.setattr(native, "_confirmed_captures", lambda *_: ())
    monkeypatch.setattr(native, "source_revision", lambda *_: {"case": 1})
    context = {
        "capability": native.VERIFIER,
        "instance_handle": "a",
        "inbound": ["my-request"],
        "projection": {
            "cognition": {
                "nodes": [
                    {"version_ref": "hyp:sibling@1", "mechanism": "BGP secret-host.example"},
                    {"version_ref": "hyp:mine@1", "mechanism": "UDP socket exhaustion hostA"},
                ]
            }
        },
    }
    snapshot = native.snapshot_from_host(tx, "c", "a", context, [], lambda *_: True)
    assert snapshot and snapshot.role == Role.HVA
    assert snapshot.assignment == "my-request" and snapshot.subject == "hyp:mine@1"
    assert [h.ref for h in snapshot.hypotheses] == ["hyp:mine@1"]
    assert not snapshot.authorized_checks
    assert snapshot.query == "socket exhaustion udp socket"
    assert (
        native.snapshot_from_host(
            tx, "c", "a", {**context, "inbound": ["sibling"]}, [], lambda *_: True
        )
        is None
    )


def test_native_domain_store_positive_and_epoch_guard(tmp_path, monkeypatch):
    """Seed a neutral committed receipt; this is not a real provider dispatch."""
    import os
    from datetime import UTC, datetime
    from functools import partial

    from anthill.case.records import CaseRecord, CaseStatus, DiagnosisGoal, TaskContract
    from anthill.evidence.observations import ObservationRecord, RawOutputRef
    from anthill.host.budget import BudgetLedger, BudgetResource
    from anthill.host.policy import authorize
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    from anthill.network.reads import READ_CLI, ReadRequest
    from anthill.paper_knowledge import PaperKnowledge, SourceIndex

    case = "case:neutral-reference"
    store = SQLiteDomainStore(tmp_path / "case.db")
    task = TaskContract(
        question="Check configuration references.",
        goal=DiagnosisGoal.single_symptom("Check configuration references."),
        readable_devices=frozenset({"ROUTER"}),
        allowed_operations=frozenset({READ_CLI}),
        allowed_config_sections=frozenset({"bgp"}),
    )
    record = CaseRecord(case_id=case, task=task)
    query = ReadRequest(
        case_id=case, request_id="read-neutral", device="ROUTER", command="show running-config bgpd"
    )
    data = b"route-map P permit 20\n match ip address prefix-list TEST\n!\nend\n"
    ref = RawOutputRef(
        stream="stdout",
        digest=store.raw_outputs(case).put(data),
        captured_bytes=len(data),
        capture_complete=True,
    )
    source = ObservationRecord(
        observation_id="O1",
        request_id=query.request_id,
        case_id=case,
        device=query.device,
        operation=READ_CLI,
        status="SUCCEEDED",
        request=query,
        collected_at=datetime.now(UTC),
        raw_archive_status="AVAILABLE",
        raw_output_refs=(ref,),
        initiator="A1",
        payload={
            "executed_command": query.command,
            "platform": "frr",
            "command_family": "running_config_daemon",
            "config_epoch": "C1",
            "state_epoch": "S1",
        },
    )
    permission = partial(
        authorize,
        read_access=None,
        registered={native.GENERAL, native.VERIFIER},
        allow_model_raw_output=True,
        store=store,
        command_catalog=None,
        read_gateway=None,
        material=None,
        resolve=None,
    )
    with store.transaction() as tx:
        tx.create(record)
        tx.record(case, kind="initialized", config_epoch="C1", state_epoch="S1")
        tx.replace(record.advance(CaseStatus.RUNNING), 0)
        tx.add_task(case, "T0", ())
        actor = tx.add_instance(case, native.GENERAL, task_id="T0", fingerprint="neutral")
        tx.initialize_execution(case, actor, {})
        tx.create_budget(
            case,
            BudgetLedger(
                {
                    BudgetResource.EVIDENCE_ACCESS: 8,
                    BudgetResource.ARCHIVE_SCAN_BYTES: 1024,
                    BudgetResource.MODEL_RAW_BYTES: 1024,
                }
            ),
        )
        tx.append_observation(source)
        pin = f"window:O1:0:{len(data)}"
        tx.record(
            case,
            kind="material_delivered",
            actor=actor,
            turn="seeded-receipt",
            refs=[pin],
            raw_spans=[pin],
        )
        context = {
            "capability": native.GENERAL,
            "instance_handle": actor,
            "projection": {"material_refs": [pin]},
        }
        menu = [{"function": {"name": "search_observations"}}]
        state = native.snapshot_from_host(tx, case, actor, context, menu, permission)
        assert state and len(state.authorized_checks) == 1
        assert "TEST" in state.authorized_checks[0].argument
        corpus = os.environ.get("ANTHILL_TEST_PINNED_PAPER_INDEX")
        if corpus:
            index = SourceIndex(
                corpus, None, "25f9bea26eec3e2a2e97c99cc4f83516345d89fd11a1e9841e84d3bd249f2081"
            )
            assert index.valid()
            advice = PaperKnowledge(index, native.reviewed_methods()).advise(state)
            assert advice and advice.authority == "advisory_only"
            assert advice.source.passage in (31224, 31225)
            assert "UNKNOWN" in advice.text and advice.check == state.authorized_checks[0]
        # Independent verifier receives the same narrow proposition and its own
        # distinct captured observation. GDA receipt alone cannot authorize it.
        rid = "r:neutral"
        verifier = tx.add_instance(
            case,
            native.VERIFIER,
            task_id="T0",
            fingerprint="neutral-verify",
            hypothesis_id="hyp:presence",
        )
        subject = "hyp:presence@1"
        tx.add_message(
            case, rid, "REQUEST", actor, verifier, {"hypothesis": subject, "targets": []}
        )
        tx.open_request(case, rid, actor, verifier)
        tx.record(
            case,
            kind="action",
            actor=actor,
            name="request",
            outcome="ACCEPTED",
            turn="seeded-request",
            ordinal=0,
            request_id=rid,
        )
        statement = (
            "IPv4 prefix-list TEST declaration is present in the captured configuration on ROUTER"
        )
        node = {"version_ref": subject, "mechanism": statement, "fault_targets": ["ROUTER"]}
        vctx = {
            "capability": native.VERIFIER,
            "instance_handle": verifier,
            "inbound": [rid],
            "projection": {"material_refs": [pin], "cognition": {"nodes": [node]}},
        }
        sibling_only = native.snapshot_from_host(tx, case, verifier, vctx, menu, permission)
        assert sibling_only and not sibling_only.authorized_checks and not sibling_only.observations
        own_query = query.model_copy(update={"request_id": "verify-read", "task_ref": rid})
        own_source = source.model_copy(
            update={
                "observation_id": "O2",
                "request_id": "verify-read",
                "request": own_query,
                "initiator": verifier,
                "task_ref": rid,
            }
        )
        tx.append_observation(own_source)
        own_pin = f"window:O2:0:{len(data)}"
        tx.record(
            case,
            kind="material_delivered",
            actor=verifier,
            turn="seeded-own-receipt",
            refs=[own_pin],
            raw_spans=[own_pin],
        )
        vctx["projection"]["material_refs"] = [pin, own_pin]
        vstate = native.snapshot_from_host(tx, case, verifier, vctx, menu, permission)
        assert vstate and len(vstate.authorized_checks) == 1
        assert (
            '"O2"' in vstate.authorized_checks[0].argument
            and '"O1"' not in vstate.authorized_checks[0].argument
        )
        if corpus:
            v_advice = PaperKnowledge(index, native.reviewed_methods()).advise(vstate)
            assert v_advice and "supportive-only" in v_advice.text.lower()
            assert v_advice.scope == vstate.scope and v_advice.check == vstate.authorized_checks[0]
        # Wrong named child, wrong object, and arbitrary assertion get no bound method.
        for bad in (
            {**node, "mechanism": statement.replace("TEST", "OTHER")},
            {**node, "fault_targets": ["OTHER"]},
            {**node, "mechanism": "Maybe prefix list TEST is incorrect"},
        ):
            vctx["projection"]["cognition"]["nodes"] = [bad]
            blocked = native.snapshot_from_host(tx, case, verifier, vctx, menu, permission)
            assert blocked and not blocked.authorized_checks
        vctx["projection"]["cognition"]["nodes"] = [node]
    if corpus:
        from copy import deepcopy

        from anthill.paper_knowledge.runtime import FIELD, attach

        service = PaperKnowledge(index, native.reviewed_methods())
        prepared = NS(
            actor=actor,
            context=deepcopy(context),
            menu=menu,
            authorize=permission,
            handoff=None,
            cost=lambda _: NS(blocked=False),
            paper_delivery=None,
        )
        attach(store, case, prepared, service, measure=True)
        assert prepared.paper_delivery and FIELD in prepared.context
        assert {k: v for k, v in prepared.context.items() if k != FIELD} == context
        with store.transaction(write=False) as tx:
            assert prepared.paper_delivery.validate(tx, prepared.context)
            assert not prepared.paper_delivery.validate(tx, {**prepared.context, FIELD: {}})
        assert prepared.paper_delivery.confirmed()
        repeat = NS(
            actor=actor,
            context=deepcopy(context),
            menu=menu,
            authorize=permission,
            handoff=None,
            cost=lambda _: NS(blocked=False),
            paper_delivery=None,
        )
        attach(store, case, repeat, service, measure=True)
        assert FIELD not in repeat.context and repeat.paper_delivery is None
        # A too-small budget leaves the preselected native evidence byte-for-byte unchanged.
        blocked = NS(
            actor=verifier,
            context=deepcopy(vctx),
            menu=menu,
            authorize=permission,
            handoff=None,
            cost=lambda _: NS(blocked=True),
            paper_delivery=None,
        )
        attach(store, case, blocked, service, measure=True)
        assert blocked.context == vctx and blocked.paper_delivery is None
        # Dropped advice has not consumed the verifier's own suggestion slot.
        vprep = NS(
            actor=verifier,
            context=deepcopy(vctx),
            menu=menu,
            authorize=permission,
            handoff=None,
            cost=lambda _: NS(blocked=False),
            paper_delivery=None,
        )
        attach(store, case, vprep, service, measure=True)
        assert vprep.paper_delivery and FIELD in vprep.context
        assert {k: v for k, v in vprep.context.items() if k != FIELD} == vctx
        with store.transaction(write=False) as tx:
            assert vprep.paper_delivery.validate(tx, vprep.context)
            assert not vprep.paper_delivery.validate(tx, prepared.context)
        assert vprep.paper_delivery.confirmed()
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="C2", state_epoch="S1")
        stale = native.snapshot_from_host(tx, case, actor, context, menu, permission)
        assert stale and not stale.authorized_checks and not stale.observations


def test_unlinked_proxy_only_for_complete_exposed_graph(monkeypatch):
    from anthill.paper_knowledge import Hypothesis

    tx = NS(span=lambda *a: NS(observation_id="O1"))
    monkeypatch.setattr(native, "material_delivered", lambda *a: {"E1"})
    capture = (Observation("router", "fingerprint", "configuration capture"), "O1", "show", 0, 4)
    hypothesis = Hypothesis("hyp:test@1", Truth.ACTIVE)
    graph = {
        "nodes": [{"version_ref": "hyp:test@1"}],
        "relations": [],
        "unavailable_dependencies_of": [],
    }
    projection = {
        "cognition": graph,
        "material_refs": ["E1"],
        "evidence_index": [{"version_ref": "E1", "referenceable": True}],
    }

    def check():
        return native._unlinked_observations(
            tx, "case", "actor", projection, (capture,), (hypothesis,)
        )

    assert check() == ("unlinked observation:fingerprint",)
    graph["relations"] = [
        {
            "relation": "GROUNDS",
            "source": {"ref": "E1", "version": "E1"},
            "target": {"ref": "hyp:test", "version": 1},
        }
    ]
    assert check() == ()
    graph["relations"] = []
    graph["unavailable_dependencies_of"] = ["hyp:test@1"]
    assert check() == ()
