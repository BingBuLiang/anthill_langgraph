"""Fixed offline scenario using real Case state, authorization and tool dispatch."""

import json
from hashlib import sha256
from time import time
from types import SimpleNamespace
from uuid import uuid4

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import WorkspaceConfig
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.context.history import message_view, project_message
from anthill.evidence.observations import ContextEpochs
from anthill.evidence.sources import evidence_coordinates
from anthill.host.budget import ACCESS_LIMITS
from anthill.host.cognition_refs import public_refs
from anthill.host.dispatch import complete_external, dispatch, start
from anthill.host.executor import runtime_hooks
from anthill.host.history import (
    SCOPING,
    confirm_delivery,
    recipient_message,
    record_reply,
    source_revision,
)
from anthill.host.loop import hidden_actions
from anthill.host.tools import action_tools, enabled_actions
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph

CASE = "case:sdk"
QUESTION = "LEFT cannot reach RIGHT."
TOOLS = {
    "bash",
    "record_topology",
    "record_evidence",
    "read_evidence",
    "update_claim",
    "update_hypothesis",
    "request",
    "report",
    "handoff",
    "save_diagnosis",
}


class Scenario:
    def __init__(self, root, workspace):
        self.store = SQLiteDomainStore(root / "case.db")
        options = WorkspaceConfig.load(
            {"ANTHILL_WORKSPACE_ENABLED": "true", "ANTHILL_BASH_ENABLED": "true"}
        )
        self.roles = AgentRoleRegistry.from_package(workspace=options)
        self.hooks = runtime_hooks(
            roles=self.roles,
            store=self.store,
            read_gateway=None,
            allow_model_raw_output=True,
            workspace=workspace,
            options=options.model_dump(),
        )
        task = TaskContract(
            question=QUESTION,
            goal=DiagnosisGoal.single_symptom(QUESTION),
            readable_devices={"LEFT", "RIGHT"},
            allowed_operations={"READ_CLI"},
        )
        catalog = {}
        for device in task.readable_devices:
            folder = root / "2" / device
            folder.mkdir(parents=True)
            (folder / "ip_addr.txt").write_bytes(b"link DOWN\n")
            catalog[device] = ["ip addr"]
        workspace.populate(
            SimpleNamespace(
                capture_root=root / "2",
                question_number=2,
                command_catalog=catalog,
                raw_outputs=self.store.raw_outputs(CASE),
            ),
            task,
        )
        with self.store.transaction() as tx:
            tx.create(CaseRecord(case_id=CASE, task=task))
            tx.record(
                CASE,
                kind="runtime_epochs",
                **ContextEpochs(config_epoch="cfg", state_epoch="state").model_dump(),
            )
            start(
                tx,
                CASE,
                SCOPING,
                self.roles,
                self.hooks["authorize"],
                dict(deadline=time() + 120, token_bound=1200000),
                dict(ACCESS_LIMITS),
            )

    def prepare(self, role):
        with self.store.transaction() as tx:
            (self.actor,) = [
                k
                for k, v in tx.instances(CASE).items()
                if v["capability"] == role and v["status"] == "RUNNING"
            ]
            resolve = self.hooks["resolve"]
            auth = self.hooks["authorize"]
            self.events = []
            self.receipt = None
            for seq, e in tx.pending(CASE, self.actor):
                m = recipient_message(tx, CASE, e["message_id"])
                assert m["receiver"] == self.actor and auth(
                    tx, CASE, self.actor, "receive", m["sender"]
                )
                msg = project_message(
                    tx, CASE, m, lambda ref: resolve(tx, CASE, self.actor, ref), resolve
                )
                self.events.append(dict(sequence=seq, message=msg))
            tags = self.roles.get(role).tool_tags
            tools = self.hooks["tools"]
            choices = enabled_actions(tags) | (tools.keys() & set(tags))
            hidden = hidden_actions(
                tags,
                role,
                owner=self.actor == tx.execution(CASE)[0],
                inbound=tx.active_request(CASE, self.actor),
                outbound=False,
            )
            choices -= hidden
            schemas = [v[0] for v in tools.values()] + action_tools(role)
            self.menu = {
                f["name"]: f
                for t in schemas
                if (f := t["function"])["name"] in choices & TOOLS
                and auth(tx, CASE, self.actor, "menu", f["name"])
            }
            graph = load_task_graph(tx, CASE, self.actor)
            aliases = {v: k for k, v in graph.communication_ids().items()} if graph else {}
            messages = []
            for e in self.events:
                msg = message_view(e["message"])
                if pin := msg.get("hypothesis"):
                    key, version = pin.split("@")
                    msg["mechanism"] = graph.hypothesis_at(key, int(version)).mechanism
                messages.append(public_refs(msg, aliases))
            self.prompt = json.dumps(dict(question=QUESTION, messages=messages))
            return self.prompt

    async def invoke(self, name, args, call_id, wire):
        turn = uuid4().hex
        with self.store.transaction() as tx:
            tx.claim_turn(CASE, self.actor, turn)
            selected = [e["sequence"] for e in self.events]
            basis = source_revision(tx, CASE) | dict(
                presentation=dict(resident=[], ws_protected_before=[])
            )
            content = json.loads(wire)["messages"][-1]["content"][0]
            if self.events:
                assert self.prompt == content["text"]
            refs = []
            bodies = []
            if self.receipt:
                pin, expected = self.receipt
                assert expected == json.loads(content["content"][0]["text"])
                refs.append(pin)
                if pin.startswith("E"):
                    source, span, raw, left, right = evidence_coordinates(tx, CASE, pin)
                    original = (
                        tx.raw_outputs(CASE)
                        .read_range(raw.digest, raw.captured_bytes, left, right)
                        .data
                    )
                    assert original == expected["text"].encode()
                    bodies.append(dict(expected, material_ref=pin, byte_range=[left, right]))
                    basis["presentation"]["resident"].append(
                        [source.observation_id, span.stream, left, right, pin]
                    )
                self.receipt = None
            tx.record(
                CASE,
                kind="invoked",
                turn=turn,
                actor=self.actor,
                selected=selected,
                visible=[],
                basis=basis,
                menu=list(self.menu),
            )
            attempt = dict(
                actor=self.actor, turn=turn, attempt=1, wire_sha256=sha256(wire).hexdigest()
            )
            tx.record(
                CASE,
                kind="provider_request",
                payload=dict(attempt, presentation=basis["presentation"]),
            )
            tx.record(
                CASE, kind="provider_response", payload=dict(attempt, acknowledged_feedback=[])
            )
            projection = dict(material_refs=refs, evidence_bodies=bodies)
            assert confirm_delivery(
                tx,
                CASE,
                self.actor,
                turn,
                dict(events=self.events, projection=projection),
                selected,
                refs,
            )
            self.events = []
            record_reply(
                tx,
                CASE,
                self.actor,
                turn,
                dict(
                    role="assistant",
                    tool_calls=[
                        dict(
                            type="function",
                            id=call_id,
                            function=dict(name=name, arguments=json.dumps(args)),
                        )
                    ],
                ),
            )
            event = dispatch(
                tx,
                CASE,
                turn,
                0,
                roles=self.roles,
                **{k: self.hooks[k] for k in ("authorize", "resolve", "tools", "validate_report")},
            )
        if isinstance(event, tuple):
            run, commit = event
            value = await run()
            with self.store.transaction() as tx:
                event = complete_external(
                    tx, CASE, turn, 0, commit, value, None, registry=self.hooks["tools"]
                )
        with self.store.transaction() as tx:
            tx.end_turn(CASE, turn)
            feedback = event.get("feedback", {})
            if name == "read_evidence" and "text" in feedback:
                self.receipt = (feedback["evidence_id"], feedback)
            if name in ("update_hypothesis", "update_claim") and feedback.get("status") in (
                "UPDATED",
                "RECORDED",
            ):
                graph = load_task_graph(tx, CASE, self.actor)
                field = "hypotheses" if name == "update_hypothesis" else "claims"
                ref = feedback[field][0]
                short, version = (ref if isinstance(ref, str) else ref["ref"]).split("@")
                key = graph.communication_ids()[short]
                row = graph.hypothesis(key) or graph.claims[key]
                assert row.version == int(version)
                feedback = dict(
                    feedback, statement=getattr(row, "statement", None) or row.mechanism
                )
                self.receipt = (key + "@" + version, feedback)
            if name in ("request", "report", "handoff") and event["outcome"] == "ACCEPTED":
                tx.change_status(CASE, self.actor, "RUNNING", "SUSPENDED")
        print(self.actor, name, event["outcome"], feedback.get("status", ""), flush=True)
        if name == "bash":
            assert feedback["exit_code"] == 0

        assert (
            event["outcome"] in ("EXECUTED", "ACCEPTED")
            and event.get("feedback", {}).get("status") != "FAILED"
        ), event
        return feedback or {
            k: v
            for k, v in event.items()
            if k in ("outcome", "request_id", "delivery_status", "transferred")
        }
