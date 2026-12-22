"""Host bridge tests, no CTBench or live provider."""

from contextlib import contextmanager
from types import SimpleNamespace

from anthill.paper_knowledge import runtime


class Store:
    @contextmanager
    def transaction(self, *, write=False):
        assert not write
        yield object()


class Snapshot(str):
    role = "gda"


class Service:
    def __init__(self):
        self.advice = SimpleNamespace(method_id="test-method", wire=lambda: {"advisory_only": True})
        self.acks = []
        self.valid = True

    def advise(self, snapshot):
        return self.advice

    def current(self, snapshot, advice):
        return self.valid and snapshot == "snapshot" and advice is self.advice

    def delivered(self, snapshot, advice):
        self.acks.append((snapshot, advice))
        return True


def prepared(blocked=False):
    evidence = {"windows": [{"text": "neutral fixture"}], "material_refs": ["E1"]}
    return SimpleNamespace(
        actor="a",
        context={"projection": evidence, "events": []},
        handoff=None,
        menu=[],
        authorize=None,
        paper_delivery=None,
        cost=lambda c: SimpleNamespace(blocked=blocked),
    )


def test_optional_advice_does_not_change_evidence_and_requires_ack(monkeypatch):
    monkeypatch.setattr(runtime, "snapshot_from_host", lambda *a: Snapshot("snapshot"))
    p, service = prepared(), Service()
    original = p.context
    runtime.attach(Store(), "case", p, service, True)
    assert p.context["projection"] is original["projection"]
    assert {k: v for k, v in p.context.items() if k != runtime.FIELD} == original
    assert service.acks == []
    assert p.paper_delivery.validate(None, {runtime.FIELD: service.advice.wire()})
    assert not p.paper_delivery.validate(None, {runtime.FIELD: {"misbound": True}})
    service.valid = False
    assert not p.paper_delivery.validate(None, {runtime.FIELD: service.advice.wire()})
    service.valid = True
    p.paper_delivery.confirmed()
    assert len(service.acks) == 1
    runtime.strip(p)
    assert p.context == original and p.paper_delivery is None


def test_capacity_blocks_only_advice(monkeypatch):
    monkeypatch.setattr(runtime, "snapshot_from_host", lambda *a: Snapshot("snapshot"))
    p, service = prepared(blocked=True), Service()
    original = p.context
    runtime.attach(Store(), "case", p, service, True)
    assert p.context is original and p.paper_delivery is None and not service.acks


def test_optional_failure_does_not_block_native(monkeypatch):
    def fail(*_):
        raise ValueError("test failure")

    monkeypatch.setattr(runtime, "snapshot_from_host", fail)
    p = prepared()
    original = p.context
    runtime.attach(Store(), "case", p, Service(), True)
    assert p.context is original and p.paper_delivery is None


def test_scoping_prefetch_does_not_attach_advice(monkeypatch):
    monkeypatch.setattr(runtime, "scoping_prefetch_query", lambda *a: "generic topic")
    p, service = prepared(), Service()
    p.context["capability"] = "diagnosis.scoping"
    original = p.context
    queries = []
    service.schedule_prefetch = lambda query: queries.append(query) or True
    runtime.attach(Store(), "case", p, service, True)
    assert queries == ["generic topic"] and p.context is original
    assert p.paper_delivery is None and not service.acks
