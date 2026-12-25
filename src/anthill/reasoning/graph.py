"""One diagnostic task's versioned propositions and immutable argument edges."""

from types import MappingProxyType

from anthill.contracts.errors import ContractViolation
from anthill.reasoning.records import BoundRef, Claim, CognitionCommit, Hypothesis, Relation
from anthill.topology.versions import topology_ref


class EpistemicState:
    def __init__(self, *, case_id: str, task_id: str):
        if not task_id:
            raise ContractViolation("DIAGNOSTIC_TASK_REQUIRED")
        self.task_id = task_id
        self.case_id = case_id
        self._claims: dict[str, Claim] = {}
        self._hypotheses: dict[str, Hypothesis] = {}
        self._history: dict[BoundRef, Claim | Hypothesis] = {}
        self._edges: dict[tuple, Relation] = {}
        self.retracted: set[str] = set()
        self._calls: dict[tuple[str, str], CognitionCommit] = {}

    @classmethod
    def from_events(cls, case_id, events, *, task_id):
        state = cls(case_id=case_id, task_id=task_id)
        for event in events:
            if event["kind"] not in {"cognition_committed", "relation_retracted"}:
                continue
            if not event.get("task_id"):
                raise ContractViolation("UNSCOPED_COGNITION")
            if event["task_id"] != task_id:
                continue
            if event["kind"] == "cognition_committed":
                if event["payload"].get("schema_version") != 3:
                    raise ContractViolation("UNSUPPORTED_COGNITION_SCHEMA")
                state.record_cognition(CognitionCommit.model_validate(event["payload"]))
            elif event["kind"] == "relation_retracted":
                if not state.retract(event["relation_ref"], event["actor"], event["reason"]):
                    raise ContractViolation("DUPLICATE_RETRACTION")
        return state

    def retract(self, ref, actor, reason):
        edge = next((r for r in self._edges.values() if r.ref == ref), None)
        if not edge or edge.producer.instance_handle != actor or not reason.strip():
            raise ContractViolation("INVALID_RELATION_RETRACTION")
        if ref in self.retracted:
            return False
        self.retracted.add(ref)
        return True

    @property
    def active_relations(self):
        return tuple(r for r in self.relations if r.ref not in self.retracted)

    @property
    def claims(self):
        return MappingProxyType(self._claims)

    @property
    def hypothesis_refs(self):
        return tuple(sorted(self._hypotheses))

    def communication_ids(self):
        """Stable within a task by first commit order, independent of subsequent revisions."""
        return {f"{prefix}{i}": ref for prefix, rows in (("H", self._hypotheses), ("C", self._claims))
                for i, ref in enumerate(rows, 1)}

    def relation_ids(self):
        """Keep IDs stable across filtering and revisions by using first commit order."""
        return {f"rel:{i}": edge.ref for i, edge in enumerate(self._edges.values(), 1)}

    def hypothesis(self, ref):
        return self._hypotheses.get(ref)

    def claim_at(self, ref, version):
        row = self._history.get(BoundRef(ref=ref, version=version))
        return row if isinstance(row, Claim) else None

    def hypothesis_at(self, ref, version):
        row = self._history.get(BoundRef(ref=ref, version=version))
        return row if isinstance(row, Hypothesis) else None

    def pinned_hypothesis(self, pin):
        ref, _, version = pin.rpartition("@")
        if ref not in self._hypotheses or not version.isascii() or not version.isdecimal():
            return None
        if version.startswith("0") or len(version) > len(str(self._hypotheses[ref].version)):
            return None
        return self.hypothesis_at(ref, int(version))

    @property
    def relations(self):
        return tuple(self._edges.values())

    def effective_relations(self, material=None):
        """Keep Claim-sourced edges only while their source has a live factual path."""
        relations = self.active_relations
        grounded = set()
        changed = True
        while changed:
            changed = False
            for edge in relations:
                target = self._claims.get(edge.target.ref)
                if (not target or target.version != edge.target.version
                        or edge.relation != "GROUNDS" or edge.target in grounded):
                    continue
                source = self._claims.get(edge.source.ref)
                if source:
                    valid = source.version == edge.source.version and edge.source in grounded
                else:
                    valid = (edge.source.ref.startswith("E") or topology_ref(edge.source.ref)) and (
                        material is None or material(edge.source.ref) == edge.source.version
                    )
                if valid:
                    grounded.add(edge.target)
                    changed = True
        return tuple(edge for edge in relations if not (
            edge.source.ref in self._claims and edge.source not in grounded
        ))

    def current_relations(self, material):
        def current(pin):
            node = self._claims.get(pin.ref) or self.hypothesis(pin.ref)
            return (node.version if node else material(pin.ref)) == pin.version

        return tuple(r for r in self.effective_relations(material) if current(r.target) and current(r.source))

    def explanation(self, ref, version):
        for commit in reversed(self._calls.values()):
            if ref in commit.explanations and any(
                h.ref == ref and h.version == version for h in commit.hypotheses
            ):
                return commit.explanations[ref]
        return None

    def committed(self, tool_call):
        row = self._calls.get(tool_call)
        return row.model_copy(deep=True) if row else None

    def record_cognition(self, commit: CognitionCommit):
        """Validate the entire delta before publishing any part of it."""
        commit = CognitionCommit.model_validate(commit.model_dump())
        key = commit.invocation, commit.tool_call_id
        if prior := self.committed(key):
            if prior != commit:
                raise ContractViolation("COGNITION_CALL_CONFLICT")
            return
        actor = commit.producer
        if commit.case_id != self.case_id:
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        if not (commit.claims or commit.hypotheses or commit.relations):
            raise ContractViolation("EMPTY_COGNITION")
        if not commit.explanations.keys() <= {h.ref for h in commit.hypotheses}:
            raise ContractViolation("INVALID_EXPLANATION_TARGET")
        changes: dict[str, Claim | Hypothesis] = {}
        for row in (*commit.claims, *commit.hypotheses):
            claim = isinstance(row, Claim)
            ref = row.ref
            old = self._claims.get(ref) if claim else self.hypothesis(ref)
            if (
                ref in changes
                or "@" in ref
                or not ref.startswith("claim:" if claim else "hyp:")
                or row.producer != actor
                or (old and old.producer != actor)
            ):
                raise ContractViolation("COGNITION_OWNERSHIP")
            unchanged = old and old.model_copy(update={"version": row.version}) == row
            if row.version != (old.version if old else 0) + int(not unchanged):
                raise ContractViolation("COGNITION_INVALID_VERSION")
            changes[ref] = row

        if len(set(commit.local_refs.values())) != len(commit.local_refs) or any(
            not alias.startswith("local:") or ref not in changes or changes[ref].version != 1
            for alias, ref in commit.local_refs.items()
        ):
            raise ContractViolation("INVALID_LOCAL_REFS")

        def node(pin):
            obj = changes.get(pin.ref) or self._claims.get(pin.ref) or self.hypothesis(pin.ref)
            return obj if obj and obj.version == pin.version else None

        edges = {}
        for edge in commit.relations:
            src = edge.source
            # Replay verifier edges against the assigned snapshot, even after GDA revision.
            target = node(edge.target)
            if not target and actor.role == "diagnosis.verifier":
                target = self.hypothesis_at(edge.target.ref, edge.target.version)
            if edge.producer != actor or not target:
                raise ContractViolation("INVALID_RELATION_TARGET_OR_PRODUCER")
            if not isinstance(node(src), Claim):
                if (
                    not isinstance(src.version, str)
                    or not src.version
                    or "@" in src.ref
                    or not (
                        src.ref.startswith("E") and src.ref[1:].isdigit() and src.version == src.ref
                        or topology_ref(src.ref)
                        and edge.relation == "GROUNDS"
                    )
                ):
                    raise ContractViolation("INVALID_RELATION_SOURCE")
            identity = (src, edge.target, edge.relation, actor, edge.reason)
            edges.setdefault(identity, edge)
        for ref, row in changes.items():
            if isinstance(row, Claim):
                self._claims[ref] = row
            else:
                self._hypotheses[ref] = row
            self._history[BoundRef(ref=ref, version=row.version)] = row
        for identity, edge in edges.items():
            self._edges.setdefault(identity, edge)
        self._calls[key] = commit


def load_task_graph(tx, case_id, actor, *, events=None):
    """Resolve only the executing instance's task, also for historical prefix reads."""
    rows = tx.instances(case_id)
    task_id = rows[actor]["task_id"]
    if task_id is None:
        return None
    if events is None:
        events = tx.cognition_events(case_id, task_id)
    for event in events:
        if event.get("task_id") != task_id:
            continue
        if event["kind"] == "cognition_committed":
            producer = event["payload"]["producer"]
            row = rows.get(producer["instance_handle"], {})
            if row.get("task_id") != task_id or row["capability"] != producer["role"]:
                raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        elif event["kind"] == "relation_retracted":
            if rows.get(event["actor"], {}).get("task_id") != task_id:
                raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
    return EpistemicState.from_events(case_id, events, task_id=task_id)


def statement_at(tx, case_id, actor, ref):
    """An explicit disclosure to Scoping grants a statement, never a graph handle."""
    identity, mark, version = ref.rpartition("@")
    if (not mark or not identity.startswith(("hyp:", "claim:"))
            or not version.isascii() or not version.isdecimal()):
        return None
    number = int(version)
    if number < 1 or str(number) != version:
        return None
    rows = tx.instances(case_id)
    if rows[actor]["task_id"] is None:
        if rows[actor]["capability"] != "diagnosis.scoping":
            return None
        senders = {
            rows[msg["sender"]]["task_id"]: msg["sender"]
            for _, event in (*tx.confirmed(case_id, actor), *tx.pending(case_id, actor))
            if "message_id" in event and (msg := tx.message(case_id, event["message_id"]))
            and msg["receiver"] == actor and ref in msg.get("references", ())
        }
        if len(senders) != 1 or None in senders:
            return None
        actor = next(iter(senders.values()))
    state = load_task_graph(tx, case_id, actor)
    node = state.hypothesis_at(identity, number) or state.claim_at(identity, number)
    if node is None:
        return None
    evidence = {edge.source.ref for edge in state.active_relations
                if edge.source.ref.startswith("E") and edge.target.ref == identity
                and edge.target.version == number}
    return node, state.explanation(identity, number), evidence


def resolve_target(tx, case_id, actor, ref):
    return ref if statement_at(tx, case_id, actor, ref) else None
