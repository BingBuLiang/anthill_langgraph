"""Case-bound SDK domain tool adapter and checked delivery receipts."""

import asyncio
import json
import re
from hashlib import sha256
from uuid import uuid4

from anthill.context.feedback import STALL_ROUNDS
from anthill.context.messages import message_view, project_message, system_view
from anthill.context.wink_guidance import harness_guidance
from anthill.contracts.errors import ContractViolation, ToolCallbackTimeout
from anthill.evidence.anchors import capture_for
from anthill.evidence.sources import evidence_coordinates, evidence_source
from anthill.host.budget import BudgetResource
from anthill.host.cognition_refs import public_refs
from anthill.host.dispatch import complete_external, dispatch
from anthill.host.grounding import received_content
from anthill.host.harness_wink import HarnessWink
from anthill.host.history import (
    GENERAL,
    SCOPING,
    VERIFIER,
    confirm_delivery,
    recipient_message,
    record_reply,
    source_revision,
)
from anthill.host.instances import Agent
from anthill.host.knowledge_files import evidence_review
from anthill.host.legacy_contract import NO_PROGRESS_LIMIT, lookup_key, recovery_progress
from anthill.host.scoping import HANDOFF_ATTEMPTS, handoff_offer, scoping_reminder
from anthill.host.time_budget import DiagnosisPhase
from anthill.host.tools import action_tools, enabled_actions, hidden_actions
from anthill.reasoning.graph import load_task_graph
from anthill.topology.versions import entity_ref, topology_version

IDLE_RETRIES = 2


def assignment(task, role, messages, initial, brief=None):
    """Always use the stored question for GDA. Accept brief for older callers."""
    symptoms = [s.description for s in task.goal.symptoms] if hasattr(task, "goal") else []
    report = dict(symptoms=symptoms, messages=messages)
    if role in (SCOPING, GENERAL) and symptoms:
        report["source_quotes"] = [s.source_quote for s in task.goal.symptoms]
        report["scope_seeds"] = task.scope_seeds
    conditions = getattr(task, "diagnostic_conditions", ())
    if conditions:
        report["diagnostic_conditions"] = list(conditions)
    report["hint_usage"] = (
        "Extracted symptoms, conditions and object hints may be incomplete or misclassified. "
        "Use the original question for task requirements. User reports are not network evidence "
        "and do not grant access."
    )
    if role == GENERAL:
        return dict(
            question=task.question,
            assignment=(
                "Read the full question for symptoms, technical constraints, delivery goals and "
                "output requirements. Include relevant conditions in each verification request. "
                "Explain the reported symptoms and identify their configuration-level causes. "
                "Use the handoff, logical topology, ledger and existing evidence as needed to identify what the service depends on. "
                "Once a mechanism is testable, create a hypothesis and request HVA verification. "
                "Delegate one hypothesis version per request. Include only checks that could "
                "change its verdict or coverage. Investigate independent faults yourself. "
                "Meanwhile investigate relevant alternatives, dependencies and masked faults. "
                "Check coverage against the reported problem before finishing."
            ),
            **report,
        )
    if role == SCOPING:
        goal = (
            "Select the smallest supported physical scope for the symptoms. "
            "Reuse existing IDs without rewriting them. "
            "Hand off confirmed IDs immediately once GDA can begin. "
            "Continue only to resolve a specific physical gap blocking handoff. "
            "GDA investigates logical behavior and can request more physical details later."
            if initial
            else "Resolve the requested physical topology gaps only. Report supported facts and unknowns."
        )
    elif role == VERIFIER:
        goal = (
            "Independently test only the hypothesis version in the active REQUEST. "
            "Seek supporting and contradicting evidence, REPORT the verdict and gaps. "
            "Even if the request includes extra tasks, keep only necessary dependencies and "
            "counterchecks. Use INFORM for unrelated anomalies."
        )
    else:
        raise ContractViolation("UNKNOWN_ASSIGNMENT")
    return dict(assignment=goal, **report)


def _written_rows(tx, case, event):
    """Freeze changed entities inside the write transaction, including partial successes."""
    feedback = event.get("feedback", {})
    if event["outcome"] != "EXECUTED" or feedback.get("status") not in ("UPDATED", "PARTIAL"):
        return None
    rows = tx.topology(case).citation_basis()
    pins = {}
    for kind, field in (("node", "nodes"), ("edge", "relations")):
        for name in feedback.get(field) or []:
            key = entity_ref(kind, name)
            if row := rows.get(key):
                pins[f"{key}@{topology_version(row)}"] = row
    return pins or None


def ledger_candidates(entries, hypothesis):
    """Suggest open questions by device and feature without changing their status."""
    devices = {name.upper() for name in hypothesis.fault_targets}
    features = set(re.findall(r"[A-Z][A-Z0-9_-]*", hypothesis.mechanism.upper()))
    return [
        row["item_id"] for row in entries
        if row["status"] in {"PENDING", "INVESTIGATING", "UNRESOLVED"}
        and row.get("question") and row["device"].upper() in devices
        and row["feature"] in features
    ]


def ledger_json(entries, symptoms, graph, topology):
    """Order the private reading view only. Equal priorities retain storage order."""
    mentions = set()
    for symptom in symptoms:
        mentions.update(hint.upper() for hint in symptom.object_hints)
        if not getattr(symptom, "source_quote", None):
            mentions.update(re.findall(
                r"[A-Z0-9_]+(?:[.-][A-Z0-9_]+)*", symptom.description.upper(),
            ))
    targets = {
        device.upper() for ref in graph.hypothesis_refs
        for device in graph.hypothesis(ref).fault_targets
    }
    owners, dependencies = topology.ledger_hints(mentions, targets) if topology else (set(), set())
    dependencies.update(
        row["device"] for row in entries
        if row.get("scope", {}).keys() >= {"src_ip", "dst_ip"}
    )

    def priority(row):
        if row["status"] in {"INVESTIGATED", "IRRELEVANT"}:
            return 7
        if row["status"] in {"UNRESOLVED", "INVESTIGATING"}:
            return 0
        # Generic collection gaps share their device priority.
        if row.get("question") and row["feature"] != "TOPOLOGY":
            return 1
        for rank, devices in enumerate((targets, mentions, owners, dependencies), start=2):
            if row["device"] in devices:
                return rank
        return 6

    rows = (
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        for row in sorted(entries, key=priority)
    )
    return "[\n" + ",\n".join(rows) + "\n]\n"


class HarnessTools:
    """Bind SDK callbacks to an existing active Case. One ordered batch per decision."""

    def __init__(self, store, case_id, roles, hooks, admit_finish, subset=None):
        self.store = store
        self.case = case_id
        self.roles = roles
        self.hooks = hooks
        self.finish = admit_finish
        self.subset = subset
        self.seen = set()
        self.stalled = {}
        self.wink = None
        self.wink_notice = None
        self.rejected_batches = []
        self.written = {}
        self.pending_questions = 0
        self._turn_calls = None

    def sync_ledger(self, tx):
        sync = self.hooks.get("sync_ledger")
        if not sync or self.actor != tx.execution(self.case)[0]:
            return
        row = tx.instances(self.case)[self.actor]
        if row["task_id"] is None:
            return
        sync(tx, self.case, self.actor)
        if self.ledger_path:
            self.publish_ledger(tx, load_task_graph(tx, self.case, self.actor))

    def publish_ledger(self, tx, graph):
        entries = tx.ledger_entries(self.case, graph.task_id)
        symptoms = tx.get(self.case).task.goal.symptoms
        topology = self.hooks.get("topology_files") if "query_topology" in self.menu else None
        self.ledger_path.write_text(ledger_json(entries, symptoms, graph, topology))
        self.ledger_path.chmod(0o644)
        self.pending_questions = sum(
            1 for row in entries if row.get("question") and row["status"] == "PENDING"
        )
        return entries

    def prepare(self, role):
        self.role = role
        with self.store.transaction() as tx:
            (self.actor,) = [
                k
                for k, v in tx.instances(self.case).items()
                if v["capability"] == role and v["status"] == "RUNNING"
            ]
            resolve = self.hooks["resolve"]
            auth = self.hooks["authorize"]
            Agent.load(self.case, tx.instances(self.case)[self.actor], self.roles)
            if not auth(tx, self.case, self.actor, "invoke", role):
                raise ContractViolation("POLICY_DENIED")
            self.wink_mode = tx.execution(self.case)[1].get("pos_wink", "off")
            self.wink = HarnessWink() if self.wink_mode != "off" else None
            self.wink_notice = None
            self.events = []
            self.yielded = False
            self.idle_retries = 0
            self.exploration_rounds = 0
            self.new_spans = 0
            self.previous = []
            self.rejected_batches.clear()
            for seq, e in tx.pending(self.case, self.actor):
                if "message_id" not in e:
                    self.events.append(
                        dict(sequence=seq, system=system_view(tx, self.case, e, authorize=auth))
                    )
                    continue
                m = recipient_message(tx, self.case, e["message_id"])
                if m["receiver"] != self.actor or not auth(
                    tx, self.case, self.actor, "receive", m["sender"]
                ):
                    raise ContractViolation("POLICY_DENIED")
                msg = project_message(
                    tx, self.case, m, lambda ref: resolve(tx, self.case, self.actor, ref), resolve
                )
                self.events.append(dict(sequence=seq, message=msg))
            tags = self.roles.get(role).tool_tags
            tools = self.hooks["tools"]
            choices = enabled_actions(tags) | (tools.keys() & set(tags))
            hidden = hidden_actions(
                tags,
                role,
                owner=self.actor == tx.execution(self.case)[0],
                inbound=tx.active_request(self.case, self.actor),
                outbound=any(
                    caller == self.actor for caller, _ in tx.relations(self.case).values()
                ),
            )
            choices -= hidden
            # Legacy context recall requires a projection checkpoint.
            choices.discard("recall_context")
            if self.subset is not None:
                choices &= self.subset
            schemas = [v[0] for v in tools.values()] + action_tools(role)
            self.menu = {
                f["name"]: f
                for t in schemas
                if (f := t["function"])["name"] in choices
                and auth(tx, self.case, self.actor, "menu", f["name"])
            }
            self.ledger_path = None
            self.pending_questions = 0
            self.sync_ledger(tx)
            if ("topology_files" in self.hooks and {"update_ledger", "bash"} <= self.menu.keys()
                    and self.actor == tx.execution(self.case)[0]):
                folder = self.hooks["workspace"].agent(self.actor).topology
                ledger = folder.parent / "ledger"
                ledger.mkdir(exist_ok=True)
                self.ledger_path = ledger / "ledger.json"
                # Older recorded commands use the private topology mount.
                alias = folder / "ledger.json"
                if not alias.is_symlink():
                    alias.symlink_to("../ledger/ledger.json")
            graph = load_task_graph(tx, self.case, self.actor)
            aliases = {v: k for k, v in graph.communication_ids().items()} if graph else {}
            messages = []
            for e in self.events:
                if "system" in e:
                    messages.append(e["system"])
                    continue
                msg = message_view(e["message"])
                if pin := msg.get("hypothesis"):
                    key, version = pin.split("@")
                    msg["mechanism"] = graph.hypothesis_at(key, int(version)).mechanism
                messages.append(public_refs(msg, aliases))
            self.initial = (
                role == SCOPING
                and self.actor == tx.execution(self.case)[0]
                and not tx.handoff_count(self.case)
            )
            self.reminder = None
            self.handoff = None
            contract = tx.get(self.case).task
            task = assignment(contract, role, messages, self.initial)
            if (
                role in (SCOPING, VERIFIER)
                and "workspace" in self.hooks
                and "bash" in self.menu
            ):
                question = self.hooks["workspace"].agent(self.actor).topology / "question.txt"
                question.write_text(contract.question, encoding="utf-8")
                question.chmod(0o644)
                task["question_file"] = (
                    "Consult /workspace/topology/question.txt if physical scope is unclear."
                    if role == SCOPING
                    else "Consult /workspace/topology/question.txt as needed to check the original "
                    "conditions and direction of the requested hypothesis. Stay within the REQUEST."
                )
            files = self.hooks.get("topology_files")
            self.overview = {}
            if self.initial and files and {"bash", "query_topology"} <= self.menu.keys():
                overview, self.overview = files.initial_scope(tx)
                if self.overview:
                    task["physical_scope"] = overview
            knowledge = self.hooks.get("knowledge_files")
            if knowledge and {"bash", "read_evidence"} <= self.menu.keys():
                knowledge.attach(tx, self.actor)
                task["evidence_index"] = (
                    "Search /workspace/evidence/evidence.json with grep first for one full span per line. "
                    "Inspect the complete record or its unique exact text (jq -r '.evidence[\"E1\"].text') before citing it. "
                    "evidence_index.json only lists locators. Paths are relative to observations. "
                    "Use read_evidence if the original is missing, ambiguous or truncated."
                )
                if graph is not None:
                    task["cognition_files"] = (
                        "Read /workspace/cognition/graph.md or graph.json for this task. "
                        "Visibility grants no citation or editing rights. "
                        "Check original evidence and seek counterevidence independently."
                    )
            if files and {"bash", "query_topology"} <= self.menu.keys():
                files.attach(tx, self.actor)
                task["topology_files"] = (
                    "In /workspace/topology read functional.md for tables and physical.json, "
                    "l2.json, l3.json, functional.json for details. Use as leads only. "
                    "Use observation_index.json → observations[ID].path relative to observations. "
                    "For null paths use read_observation. Verify original lines before citing."
                )
                if "update_logical_topology" in self.menu:
                    task["topology_files"] += (
                        " Optionally batch reusable relations via update_logical_topology "
                        "within this assignment. Updates are never required for completion. "
                        "Never expand a delegation to maintain topology."
                    )
            if self.ledger_path:
                self.publish_ledger(tx, graph)
                task["business_view"] = "Optional private notes in /workspace/work/business.md."
                task["diagnostic_ledger"] = "/workspace/ledger/ledger.json"
                task["ledger_review"] = (
                    "Use update_ledger for relevant questions as work starts or a REPORT arrives. "
                    "Pending verification is INVESTIGATING. Check the evidence before closing."
                )
            if contract.excluded_fault_targets:
                task["excluded_fault_targets"] = sorted(contract.excluded_fault_targets)
            if self.initial:
                task.update(self.scoping_feedback(tx))
            self.prompt = json.dumps(task, ensure_ascii=False)
            return self.prompt

    def scoping_feedback(self, tx, turn=None):
        notice = {}
        progress = {}
        self.handoff = handoff_offer(tx, self.case, self.actor, notice=notice, progress=progress)
        if turn:
            if not self.handoff and not notice:
                self.reminder = scoping_reminder(tx, self.case, progress)
            tx.record(
                self.case,
                kind="scoping_progress",
                turn=turn,
                actor=self.actor,
                **progress,
                reminder=self.reminder,
            )
        if not self.handoff:
            return {"stall_feedback": notice} if notice else {}
        if self.handoff["attempt"] > HANDOFF_ATTEMPTS:
            raise ContractViolation("HANDOFF_ATTEMPTS_EXHAUSTED")
        if "handoff" not in self.menu:
            raise ContractViolation("POLICY_DENIED")
        self.menu = {"handoff": self.menu["handoff"]}
        return dict(
            handoff=dict(
                **self.handoff,
                receiver="GDA",
                remaining_corrections=HANDOFF_ATTEMPTS - self.handoff["attempt"],
                guidance="Use handoff now with supported physical topology references. "
                "Use references: [] if none. Do not invent links.",
            )
        )

    def record_decision(self, turn, wire, reply):
        """Check delivery before committing either a tool call or an idle reply."""
        with self.store.transaction() as tx:
            if not (self.handoff and set(self.menu) == {"handoff"}) and any(
                c["function"]["name"] not in self.menu for c in reply.get("tool_calls", [])
            ):
                raise ContractViolation("POLICY_DENIED")
            tx.claim_turn(self.case, self.actor, turn)
            selected = [e["sequence"] for e in self.events]
            basis = source_revision(tx, self.case) | dict(
                presentation=dict(resident=[], ws_protected_before=[])
            )
            messages = json.loads(wire)["messages"]
            # Rejected batches have SDK feedback but no committed Host turn.
            # Check their IDs before checking the last real delivery below.
            for ids in reversed(self.rejected_batches):
                results = []
                while messages and messages[-1]["role"] == "user":
                    blocks = messages.pop()["content"]
                    results[:0] = [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"]
                if results != ids or not messages or messages[-1]["role"] != "assistant":
                    raise ContractViolation("TOOL_RESULT_NOT_DELIVERED")
                calls = [b["id"] for b in messages.pop()["content"] if b["type"] == "tool_use"]
                if calls != ids or not messages:
                    raise ContractViolation("TOOL_RESULT_NOT_DELIVERED")
            acknowledged = []
            refs = []
            bodies = []
            topology = {"nodes": [], "edges": []}
            written = self.written.get(self.actor, {}).copy()
            results = []
            delivered = False
            if not self.previous:
                if self.prompt != messages[-1]["content"][0].get("text"):
                    raise ContractViolation("MESSAGE_NOT_DELIVERED")
                if self.overview:
                    tx.record(self.case, kind="topology_archived", entities=self.overview)
                    for version in self.overview:
                        written[version.rpartition("@")[0]] = version
            else:
                for message in reversed(messages):
                    if message["role"] != "user":
                        break
                    results[:0] = [b for b in message["content"] if b["type"] == "tool_result"]
                    if self.wink_notice:
                        delivered |= any(
                            b.get("type") == "text" and b.get("text") == self.wink_notice
                            for b in message["content"]
                        )
                if len(results) != len(self.previous):
                    raise ContractViolation("TOOL_RESULT_NOT_DELIVERED")
            for i, (previous_call, name, expected, pin, denied) in enumerate(self.previous):
                content = results[i]
                text = json.dumps(expected, ensure_ascii=False)
                if denied:
                    text = "Error: " + text
                if (
                    bool(content.get("is_error")) != denied
                    or content.get("tool_use_id") != previous_call
                    or content["content"] != [dict(type="text", text=text)]
                ):
                    raise ContractViolation("TOOL_RESULT_NOT_DELIVERED")
                if (self.wink_notice
                        and expected.get("stall_feedback", {}).get("guidance") == self.wink_notice):
                    delivered = True
                acknowledged.append([self.turn, i])
                if (name == "report" and expected.get("reason_code")
                        == "REPORT_SELF_REFUTATION_CONFLICT"):
                    # Only the exact acknowledged rejection delivers the creator's relation IDs.
                    ids = load_task_graph(tx, self.case, self.actor).relation_ids()
                    refs.extend(ids[row["relation_ref"]] for issue in expected["detail"]
                                for row in issue.get("conflicts", ()))
                    continue
                if name in ("update_claim", "update_hypothesis"):
                    for version in pin or ():
                        if version not in refs:
                            refs.append(version)
                    continue
                if name in ("record_topology", "correct_topology") and pin:
                    # The ID acknowledgement authorizes handoff only. No detail receipt.
                    tx.record(self.case, kind="topology_archived", entities=pin)
                    for version in pin:
                        written[version.rpartition("@")[0]] = version
                    continue
                if name == "bash" and pin:
                    for body in self.hooks["bash_windows"](tx, expected, pin):
                        ref = body["material_ref"]
                        if ref not in refs:
                            refs.append(ref)
                            bodies.append(body)
                            basis["presentation"]["resident"].append([
                                body["observation_id"], body.get("stream", "stdout"), body["start_byte"],
                                body["end_byte"], ref,
                            ])
                    continue
                if name == "query_topology" and expected.get("status") == "SUCCEEDED":
                    # Only exact delivered rows have a version. A write acknowledgement
                    # or an endpoint stub in a truncated query does not establish one.
                    for kind in ("node", "edge"):
                        for row in expected.get(kind + "s") or []:
                            if not row.get("supports"):
                                continue
                            ref = f"{entity_ref(kind, row['id'])}@{topology_version(row)}"
                            if ref not in refs:
                                refs.append(ref)
                                topology[kind + "s"].append(row)
                if not pin or pin in refs:
                    continue
                refs.append(pin)
                if pin.startswith("E"):
                    source, span, raw, left, right = evidence_coordinates(tx, self.case, pin)
                    original = (
                        tx.raw_outputs(self.case)
                        .read_range(raw.digest, raw.captured_bytes, left, right)
                        .data
                    )
                    if original != expected["text"].encode():
                        raise ContractViolation("ARCHIVE_TEXT_MISMATCH")
                    bodies.append(dict(expected, material_ref=pin, byte_range=[left, right]))
                    basis["presentation"]["resident"].append(
                        [source.observation_id, span.stream, left, right, pin]
                    )
            if written:
                basis["handoff_pins"] = sorted(written.values())
            tx.record(
                self.case,
                kind="invoked",
                turn=turn,
                actor=self.actor,
                selected=selected,
                visible=[],
                basis=basis,
                menu=list(self.menu),
                **({"handoff": self.handoff} if self.handoff else {}),
            )
            attempt = dict(
                actor=self.actor, turn=turn, attempt=1, wire_sha256=sha256(wire).hexdigest()
            )
            tx.record(
                self.case,
                kind="provider_request",
                payload=dict(attempt, presentation=basis["presentation"]),
            )
            tx.record(
                self.case,
                kind="provider_response",
                payload=dict(attempt, acknowledged_feedback=acknowledged),
            )
            projection = dict(material_refs=refs, evidence_bodies=bodies, topology=topology)
            if not confirm_delivery(
                tx,
                self.case,
                self.actor,
                turn,
                dict(events=self.events, projection=projection),
                selected,
                refs,
            ):
                raise ContractViolation("DELIVERY_NOT_CONFIRMED")
            self.events = []
            record_reply(
                tx, self.case, self.actor, turn, reply, pos_wink_delivered=delivered,
                pos_wink_suppression="NOT_ON_WIRE" if self.wink_notice and not delivered else None,
            )
            if not reply.get("tool_calls"):
                tx.end_turn(self.case, turn)
        # Acknowledging Bash output can register additional static observations.
        if bodies and (files := self.hooks.get("topology_files")):
            with self.store.transaction(write=False) as tx:
                files.refresh_index(tx)
        self.rejected_batches.clear()
        self.written[self.actor] = written
        return selected, refs

    def callback_status(self, calls, ordinal):
        """Only a batch that entered record_decision can own the current turn."""
        if calls is not self._turn_calls:
            return dict(turn=None, action_recorded=False, delivery_confirmed=False)
        with self.store.transaction(write=False) as tx:
            recorded = any(a["ordinal"] == ordinal for a in tx.actions(self.case, self.turn))
            confirmed = any(
                [self.turn, ordinal] in e["payload"].get("acknowledged_feedback", ())
                for e in tx.diagnosis_events(self.case)
                if e["kind"] == "provider_response" and e["payload"]["actor"] == self.actor
            )
        return dict(turn=self.turn, action_recorded=recorded, delivery_confirmed=confirmed)

    async def invoke(self, calls, ordinal, wire):
        self.reminder = None
        name, args, call_id = calls[ordinal]
        denied = name not in self.menu
        last = ordinal == len(calls) - 1
        if ordinal == 0:
            turn = uuid4().hex
            reply = dict(
                role="assistant",
                tool_calls=[
                    dict(
                        type="function",
                        id=uid,
                        function=dict(name=tool, arguments=json.dumps(params)),
                    )
                    for tool, params, uid in calls
                ],
            )
            selected, refs = self.record_decision(turn, wire, reply)
            self.turn = turn
            self._turn_calls = calls
            self.previous = []
            new_refs = {(self.actor, "ref", pin) for pin in refs} - self.seen
            self.seen.update(new_refs)
            self.progressed = bool(selected or new_refs)
            self.wink_notice = None
            if self.wink and self.progressed:
                self.wink.reset()
            self.diagnosis_advanced = False
        turn = self.turn
        receipt = None
        with self.store.transaction() as tx:
            if name == "finish_diagnosis" and not denied:
                self.sync_ledger(tx)
            if self.handoff and (denied or len(calls) != 1):
                # Never dispatch any part of an invalid forced batch. One model response
                # consumes one handoff attempt, regardless of the number of calls.
                event = dict(
                    kind="action",
                    actor=self.actor,
                    turn=turn,
                    ordinal=ordinal,
                    name=name,
                    outcome="REJECTED",
                    reason_code="HANDOFF_REQUIRED",
                    guidance="No calls in this batch ran. Call only handoff once with "
                    'receiver "GDA" and references: [] if no topology is recorded.',
                )
                tx.record(self.case, **event)
            elif not last and name in ("handoff", "request", "report", "wait", "finish_diagnosis"):
                event = dict(
                    kind="action",
                    actor=self.actor,
                    turn=turn,
                    ordinal=ordinal,
                    name=name,
                    outcome="REJECTED",
                    reason_code="TRANSFER_MUST_BE_LAST",
                    guidance="Put the control transfer last or in a separate turn.",
                )
                tx.record(self.case, **event)
            else:
                event = dispatch(
                    tx,
                    self.case,
                    turn,
                    ordinal,
                    roles=self.roles,
                    admit_finish=self.finish,
                    **{
                        k: self.hooks[k]
                        for k in ("authorize", "resolve", "tools", "validate_report")
                    },
                )
                if name in ("record_topology", "correct_topology"):
                    receipt = _written_rows(tx, self.case, event)
        if isinstance(event, tuple):
            run, commit = event
            try:
                value = await run()
            except asyncio.CancelledError:
                with self.store.transaction() as tx:
                    complete_external(
                        tx, self.case, turn, ordinal, commit, None, "CANCELLED",
                        registry=self.hooks["tools"],
                    )
                raise
            with self.store.transaction() as tx:
                event = complete_external(
                    tx, self.case, turn, ordinal, commit, value, None, registry=self.hooks["tools"]
                )
        with self.store.transaction() as tx:
            if event["outcome"] == "EXECUTED":
                facts = event.get("runtime_facts") or {}
                fresh = name == "read_cli" and not facts.get("reused") and (
                    facts.get("live_epochs") or facts.get("static_epochs")
                )
                if fresh and "expand_topology" in self.hooks:
                    self.hooks["expand_topology"](tx, self.case)
                if files := self.hooks.get("topology_files"):
                    if name in {
                        "read_cli", "record_topology", "correct_topology", "update_logical_topology"
                    }:
                        files.refresh(tx)
                    elif name == "record_evidence":
                        files.refresh_index(tx)
                if fresh or name in {"query_topology", "trace_path", "update_ledger"}:
                    self.sync_ledger(tx)
            entries = {}
            if knowledge := self.hooks.get("knowledge_files"):
                if event["outcome"] == "EXECUTED" and name in {"record_evidence", "read_cli"}:
                    entries = knowledge.refresh_evidence(tx)
                if event["outcome"] in {"EXECUTED", "ACCEPTED"} and name in {
                    "update_claim", "update_hypothesis", "retract_relation", "request", "report",
                    "record_topology", "correct_topology", "handoff",
                }:
                    knowledge.refresh_graph(tx, self.actor)
            if last:
                tx.end_turn(self.case, turn)
            feedback = event.get("feedback", {})
            if (
                name == "record_evidence" and feedback.get("evidence_refs")
                and "read_evidence" in self.menu
            ):
                received = received_content(tx, self.case, self.actor)
                missing = [
                    item["ref"] for item in feedback["evidence_refs"] if not received(item["ref"])
                ]
                feedback = dict(feedback, missing_originals=missing)
                reviews = {}
                for item in feedback["evidence_refs"]:
                    ref = item["ref"]
                    if ref not in entries:
                        continue
                    source, span = evidence_source(tx, self.case, ref)
                    total = capture_for(source, span).total_lines
                    review = evidence_review(entries, ref, args.get("purpose"), total)
                    if review:
                        reviews[ref] = review
                if reviews:
                    feedback["span_review"] = reviews
                if missing:
                    feedback["next_step"] = (
                        "Read each missing original with read_evidence(evidence_id=...). "
                        "Registration alone does not confirm delivery. Do not re-register."
                    )
            if name == "bash" and "bash_windows" in self.hooks and event.get("runtime_facts"):
                receipt = event["runtime_facts"]
            if name == "handoff" and event["outcome"] == "ACCEPTED":
                sent = message_view(tx.message(self.case, event["message_id"]))
                feedback = dict(outcome="ACCEPTED", transferred=True,
                                accepted_references=sent.get("references", []),
                                excluded_references=event.get("detail", []))
            if name == "read_evidence" and "text" in feedback:
                receipt = feedback["evidence_id"]
            if name in ("update_hypothesis", "update_claim") and feedback.get("status") in (
                "UPDATED",
                "RECORDED",
                "PARTIAL_SUCCESS",
                "UNCHANGED",
            ):
                graph = load_task_graph(tx, self.case, self.actor)
                hypothesis = name == "update_hypothesis"
                ledger = self.publish_ledger(tx, graph) if hypothesis and self.ledger_path else []
                candidates = {}
                field = "hypotheses" if hypothesis else "claims"
                ids = graph.communication_ids()
                receipt = []
                statements = {}
                for item in feedback[field]:
                    ref = item if isinstance(item, str) else item["ref"]
                    short, version = ref.split("@")
                    key = ids[short]
                    row = graph.hypothesis(key) if hypothesis else graph.claims[key]
                    if row.version != int(version):
                        raise ContractViolation("VERSION_MISMATCH")
                    statements[ref] = row.mechanism if hypothesis else row.statement
                    receipt.append(key + "@" + version)
                    if ledger and (items := ledger_candidates(ledger, row)):
                        candidates[ref] = items
                if candidates:
                    feedback = dict(
                        feedback, ledger_candidates=candidates,
                        ledger_guidance="Check these device and feature matches in ledger.json. "
                        "Use update_ledger for relevant work in progress (INVESTIGATING). "
                        "A hypothesis or request alone cannot close an item.",
                    )
                if statements:
                    # Keep the original first-row preview and show every version in a batch.
                    feedback = dict(feedback, statement=next(iter(statements.values())))
                    if len(statements) > 1:
                        feedback["statements"] = statements
            if (
                name in ("request", "report", "handoff")
                and event["outcome"] == "ACCEPTED"
                and not tx.pending(self.case, self.actor)
            ):
                tx.change_status(self.case, self.actor, "RUNNING", "SUSPENDED")

            self.yielded = (
                tx.instances(self.case)[self.actor]["status"] != "RUNNING"
                or name == "finish_diagnosis"
                and event["outcome"] == "ACCEPTED"
            )
            if self.role == GENERAL:
                self.diagnosis_feedback(tx, event, last)
            elif self.role == VERIFIER:
                self.verification_feedback(event, last)

        correction = {}
        if self.initial and not self.yielded:
            if last:
                with self.store.transaction() as tx:
                    correction = self.scoping_feedback(tx, turn)
                self.stalled.pop(self.actor, None)
        else:
            correction = self.progress_feedback(name, args, event, last)
            if correction:
                self.reminder = None

        if event["outcome"] == "REJECTED" and not feedback:
            feedback = {
                k: v
                for k, v in event.items()
                if k in ("outcome", "reason_code", "detail", "guidance")
            }
        output = feedback or {
            k: v
            for k, v in event.items()
            if k in ("outcome", "request_id", "delivery_status", "transferred")
        }
        if name == "handoff" and event["outcome"] == "REJECTED":
            output.update(transferred=False, accepted_references=[],
                          excluded_references=event.get("detail", []))
        if last and self.wink and not self.yielded:
            with self.store.transaction() as tx:
                self.wink_feedback(tx, calls, correction, output)
        output = {**output, **correction}
        self.previous.append((call_id, name, output, receipt, denied))
        return output

    def wink_feedback(self, tx, calls, correction, output):
        limits = tx.execution(self.case)[1]
        if (self.handoff or limits.get("phase") == DiagnosisPhase.FINALIZING
                or tx.pending(self.case, self.actor)
                or any(caller == self.actor for caller, _ in tx.relations(self.case).values())):
            self.wink.reset()
            return
        events = tx.actions(self.case, self.turn)
        request = tx.active_request(self.case, self.actor)
        pending = frozenset([request]) if request else frozenset()
        if self.pending_questions:
            task = tx.instances(self.case)[self.actor]["task_id"]
            pending = frozenset(row["item_id"] for row in tx.ledger_entries(self.case, task)
                                if row.get("question") and row["status"] == "PENDING")
        mark = self.wink.evaluate(
            calls, events, pending=pending, verifier=self.role == VERIFIER,
        )
        stall = correction.get("stall_feedback")
        mark["host_triggered"] = bool(stall)
        mark["candidate"] = bool(stall or mark.get("trigger"))
        if mark["candidate"] and self.wink_mode == "shadow":
            mark["suppressed"] = "SHADOW_ONLY"
        elif mark["candidate"] and self.initial and stall:
            mark["suppressed"] = "SCOPING_STALLED"
        elif mark["candidate"]:
            results = [row[2] for row in self.previous] + [output]
            batch = [(name, args, result)
                     for (name, args, _), result in zip(calls, results, strict=True)]
            text = harness_guidance(batch, self.menu, mark.get("trigger"),
                                    scoping=self.role == SCOPING, verifier=self.role == VERIFIER)
            if not text:
                mark["suppressed"] = "NO_SPECIFIC_GUIDANCE"
            elif stall:
                self.wink_notice = stall["guidance"] = text
                mark["channel"] = "stall_feedback"
            else:
                self.wink_notice = self.reminder = text
                mark["channel"] = "deferContext"
        tx.record(self.case, kind="pos_wink", actor=self.actor, turn=self.turn,
                  mode=self.wink_mode, **mark)

    def diagnosis_feedback(self, tx, event, last):
        # A new observation can resolve an execution stall without advancing a hypothesis.
        if event["name"] in {"update_hypothesis", "request", "save_diagnosis"}:
            self.diagnosis_advanced |= recovery_progress(event)
        if not last:
            return
        if self.diagnosis_advanced or self.yielded:
            self.exploration_rounds = 0
            return
        self.exploration_rounds += 1
        rounds = self.exploration_rounds
        # Review early, then space out subsequent notices without restricting tools.
        if rounds != 8 and rounds % 16 != 0:
            return
        if tx.execution(self.case)[1].get("phase") == DiagnosisPhase.FINALIZING:
            return
        if any(caller == self.actor for caller, _ in tx.relations(self.case).values()):
            return
        _, ledger = tx.budget(self.case)
        limit = ledger.limits.get(BudgetResource.LLM_CALL)
        used = ledger.used.get(BudgetResource.LLM_CALL, 0)
        budget = f"Case calls used: {used}/{limit}. " if limit is not None else ""
        focus = (
            "Weigh the evidence for and against each explanation before widening the search."
            if rounds == 8
            else "Check whether earlier results already answer the question. Reserve calls for verification and closure."
        )
        if self.pending_questions:
            focus += (
                f" {self.pending_questions} ledger questions are PENDING. Use update_ledger "
                "to mark only those actively under review as INVESTIGATING."
            )
        self.reminder = (
            f"{budget}Review findings after {rounds} rounds of exploration. {focus} "
            "If a mechanism is testable, create or revise the hypothesis and request independent verification. "
            "Otherwise identify the key uncertainty and how the next check could change your assessment."
        )

    def verification_feedback(self, event, last):
        """Review verification separately from the execution stall counter."""
        if event["name"] in {"update_claim", "report"}:
            self.diagnosis_advanced |= recovery_progress(event)
        if event["name"] == "record_evidence" and event["outcome"] == "EXECUTED":
            self.new_spans += len((event.get("runtime_facts") or {}).get("created_refs", ()))
        if not last:
            return
        if self.diagnosis_advanced or self.yielded:
            self.exploration_rounds = self.new_spans = 0
            return
        self.exploration_rounds += 1
        rounds = self.exploration_rounds
        if rounds != 8 and rounds % 16:
            return
        spans = (
            f"{self.new_spans} new spans may overlap. Check their scope before citing. "
            if self.new_spans else ""
        )
        self.reminder = (
            f"Review the assigned hypothesis after {rounds} rounds without a Claim change. "
            f"{spans}Use update_claim for supported findings or a valid counterexample. "
            "Check that the cited Evidence supports every factual detail of each Claim, "
            "including the device, values and conditions. "
            "If ready, report the verdict, coverage and gaps. Otherwise identify the missing "
            "condition that could change the verdict. Send independent leads via INFORM."
        )

    def progress_feedback(self, name, args, event, last):
        key = lookup_key({"function": {"name": name, "arguments": json.dumps(args)}}, event)
        fresh = key and (self.actor, key) not in self.seen
        if key:
            self.seen.add((self.actor, key))
        if name == "bash" and not event.get("runtime_facts", {}).get("nonempty"):
            fresh = False
        self.progressed |= bool(fresh or recovery_progress(event))
        if not last:
            return {}
        return self._round_feedback(self.progressed)

    def recover_idle(self):
        """Continue the same assignment after record_decision confirmed delivery."""
        if self.previous:
            self.idle_retries = 0
        self._round_feedback(False)
        if self.idle_retries >= IDLE_RETRIES:
            raise ContractViolation("EXECUTION_LOOP_STALLED")
        self.idle_retries += 1
        self.previous = []
        self.wink_notice = self.reminder = None
        self.prompt = (
            "Your last reply was text only. The assignment is still active. "
            "Use an available tool now to continue investigating or formally "
            "submit your findings and gaps. A plan alone does not transfer control."
        )
        return self.prompt

    def reject_arguments(self, call_ids):
        self.reminder = None
        if self.wink:
            self.wink.reset()
        self.rejected_batches.append(call_ids)
        return self._round_feedback(False)

    def _round_feedback(self, progressed):
        self.stalled[self.actor] = 0 if progressed else self.stalled.get(self.actor, 0) + 1
        if self.stalled[self.actor] >= NO_PROGRESS_LIMIT:
            raise ContractViolation("EXECUTION_LOOP_STALLED")
        rounds = self.stalled[self.actor]
        if rounds >= STALL_ROUNDS:
            return dict(
                stall_feedback=dict(
                    reason_code="REPEATED_NO_PROGRESS",
                    repeated_rounds=rounds,
                    remaining_corrections=NO_PROGRESS_LIMIT - rounds,
                    guidance="No new results. Use existing evidence or change the investigation step.",
                )
            )
        return {}


async def run_harness_case(store, case_id, roles, hooks, model, limits, finish):
    """Schedule only at SDK idle boundaries. DSH owns all within-session model steps."""
    from time import time

    from anthill.case.records import CaseStatus
    from anthill.host.budget import reserve, settle
    from anthill.host.dispatch import drain_cleanup, terminate
    from anthill.host.exceptions import BudgetExceeded

    def charge(actor, tokens, cap, compact):
        with store.transaction() as tx:
            key = uuid4().hex
            reserve(tx, case_id, key, tokens + cap, handoff=bool(tools.handoff))
            if model.runtime_id == "dsh":
                return key
            settle(tx, case_id, key, tokens + 20, handoff=bool(tools.handoff))
            tx.record(
                case_id,
                kind="harness_request",
                actor=actor,
                compact=compact,
                input_tokens=tokens,
                output_tokens=20,
                simulated=True,
            )

    def account(key, actor, incoming, outgoing, compact):
        with store.transaction() as tx:
            settle(tx, case_id, key, incoming + outgoing, handoff=bool(tools.handoff))
            tx.record(
                case_id,
                kind="harness_request",
                actor=actor,
                compact=compact,
                input_tokens=incoming,
                output_tokens=outgoing,
                simulated=False,
            )

    model.account = account
    tools = HarnessTools(store, case_id, roles, hooks, finish)
    with store.exclusive_execution(case_id), model:
        reason = "PROVIDER_ERROR"
        try:
            async with asyncio.timeout(max(0, limits["deadline"] - time())) as case_timeout:
                if "capture_topology" in hooks:
                    with store.transaction() as tx:
                        hooks["capture_topology"](tx)
                        hooks["expand_topology"](tx, case_id)
                while True:
                    with store.transaction(write=False) as tx:
                        if tx.get(case_id).status != CaseStatus.RUNNING:
                            return
                        active = [
                            row
                            for row in tx.instances(case_id).values()
                            if row["status"] == "RUNNING"
                        ]
                        if len(active) != 1:
                            raise ContractViolation("SDK_EXPECTED_SINGLE_ACTIVE_ASSIGNMENT")
                    prompt = tools.prepare(active[0]["capability"])
                    while True:
                        result = await model.run_session(tools, prompt, charge)
                        with store.transaction(write=False) as tx:
                            if tx.instances(case_id)[tools.actor]["status"] != "RUNNING":
                                break
                        if not model.idle_request:
                            raise ContractViolation("SDK_IDLE_WITHOUT_TRANSFER")
                        tools.record_decision(
                            uuid4().hex,
                            model.idle_request,
                            dict(role="assistant", content=result.final_response),
                        )
                        if tools.initial:
                            break  # Scoping handles NO_ACTION via its own handoff policy.
                        prompt = tools.recover_idle()
        except ContractViolation as exc:
            if str(exc) in {
                "TOOL_RESULT_NOT_DELIVERED",
                "MESSAGE_NOT_DELIVERED",
                "ARCHIVE_TEXT_MISMATCH",
                "DELIVERY_NOT_CONFIRMED",
                "VERSION_MISMATCH",
            }:
                reason = str(exc)
            if str(exc) not in {"EXECUTION_LOOP_STALLED", "HANDOFF_ATTEMPTS_EXHAUSTED"}:
                raise
            reason = str(exc)
        except BudgetExceeded:
            reason = "BUDGET_EXHAUSTED"
        except TimeoutError as exc:
            if case_timeout.expired():
                reason = "CASE_DEADLINE_REACHED"
            elif isinstance(exc, ToolCallbackTimeout):
                reason = "TOOL_CALLBACK_TIMEOUT"
            else:
                reason = "HARNESS_TIMEOUT"
        except asyncio.CancelledError:
            reason = "CANCELLED"
            raise
        finally:
            with store.transaction() as tx:
                if tx.get(case_id).status == CaseStatus.RUNNING:
                    terminate(tx, case_id, tx.execution(case_id)[0], reason)
                drain_cleanup(tx, case_id)
                for row in tx.instances(case_id).values():
                    if row["turn"]:
                        tx.end_turn(case_id, row["turn"])
            if knowledge := hooks.get("knowledge_files"):
                with store.transaction(write=False) as tx:
                    knowledge.refresh_evidence(tx)
                    knowledge.refresh_graph(tx, tx.execution(case_id)[0])
