"""Case-bound SDK domain tool adapter and checked delivery receipts."""

import json
from hashlib import sha256
from uuid import uuid4

from anthill.context.feedback import STALL_ROUNDS
from anthill.context.messages import message_view, project_message, system_view
from anthill.contracts.errors import ContractViolation
from anthill.evidence.sources import evidence_coordinates
from anthill.host.cognition_refs import public_refs
from anthill.host.dispatch import complete_external, dispatch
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
from anthill.host.legacy_contract import NO_PROGRESS_LIMIT, lookup_key, recovery_progress
from anthill.host.scoping import HANDOFF_ATTEMPTS, handoff_offer
from anthill.host.tools import action_tools, enabled_actions, hidden_actions
from anthill.reasoning.graph import load_task_graph


def assignment(task, role, messages, initial):
    """Keep the full output contract with GDA. Other roles get the reported symptoms."""
    if role == GENERAL:
        return dict(
            question=task.question,
            assignment=(
                "Diagnose the full problem. Check the handoff for gaps, investigate alternatives, "
                "request independent verification and assess remaining coverage before finishing."
            ),
            messages=messages,
        )
    # The CTBench symptom sentence can end with the benchmark reporting instruction.
    symptoms = [
        s.description.removesuffix(
            ", based on the current configuration framework, provide a minimal set of fault root causes."
        )
        for s in task.goal.symptoms
    ]
    if role == SCOPING:
        goal = (
            "Identify both endpoints and the minimal relevant physical connections. "
            "Record supported evidence and topology as you go. Hand off to GDA once sufficient, "
            "leaving protocol behavior and root causes for GDA."
            if initial
            else "Resolve the requested physical topology gaps only. Report supported facts and unknowns."
        )
    elif role == VERIFIER:
        goal = (
            "Independently test only the hypothesis version in the active REQUEST. "
            "Seek supporting and contradicting evidence, REPORT the verdict and gaps. "
            "Use INFORM for unrelated anomalies."
        )
    else:
        raise ContractViolation("UNKNOWN_ASSIGNMENT")
    return dict(symptoms=symptoms, assignment=goal, messages=messages)


class HarnessTools:
    """Bind SDK callbacks to an existing active Case. One outstanding call per session."""

    def __init__(self, store, case_id, roles, hooks, admit_finish, subset=None):
        self.store = store
        self.case = case_id
        self.roles = roles
        self.hooks = hooks
        self.finish = admit_finish
        self.subset = subset
        self.seen = set()
        self.stalled = {}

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
            self.events = []
            self.yielded = False
            self.receipt = None
            self.previous = None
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
            self.handoff = None
            contract = tx.get(self.case).task
            task = assignment(contract, role, messages, self.initial)
            if contract.excluded_fault_targets:
                task["excluded_fault_targets"] = sorted(contract.excluded_fault_targets)
            if self.initial:
                task.update(self.scoping_feedback(tx))
            self.prompt = json.dumps(task, ensure_ascii=False)
            return self.prompt

    def scoping_feedback(self, tx):
        notice = {}
        self.handoff = handoff_offer(tx, self.case, self.actor, notice=notice)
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

    def record_decision(self, turn, wire, reply, name=None):
        """Check delivery before committing either a tool call or an idle Scoping reply."""
        with self.store.transaction() as tx:
            if name is not None and name not in self.menu:
                raise ContractViolation("POLICY_DENIED")
            tx.claim_turn(self.case, self.actor, turn)
            selected = [e["sequence"] for e in self.events]
            basis = source_revision(tx, self.case) | dict(
                presentation=dict(resident=[], ws_protected_before=[])
            )
            content = json.loads(wire)["messages"][-1]["content"][0]
            acknowledged = []
            if not self.previous:
                if self.prompt != content.get("text"):
                    raise ContractViolation("MESSAGE_NOT_DELIVERED")
            else:
                previous_turn, previous_call, expected = self.previous
                if (
                    content.get("type") != "tool_result"
                    or content.get("is_error")
                    or content.get("tool_use_id") != previous_call
                    or json.loads(content["content"][0]["text"]) != expected
                ):
                    raise ContractViolation("TOOL_RESULT_NOT_DELIVERED")
                acknowledged.append([previous_turn, 0])
            refs = []
            bodies = []
            if self.receipt:
                pin = self.receipt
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
                self.receipt = None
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
            projection = dict(material_refs=refs, evidence_bodies=bodies)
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
            record_reply(tx, self.case, self.actor, turn, reply)
            if name is None:
                tx.end_turn(self.case, turn)
                return
            event = dispatch(
                tx,
                self.case,
                turn,
                0,
                roles=self.roles,
                admit_finish=self.finish,
                **{k: self.hooks[k] for k in ("authorize", "resolve", "tools", "validate_report")},
            )
            return event, selected, refs

    async def invoke(self, name, args, call_id, wire):
        turn = uuid4().hex
        reply = dict(
            role="assistant",
            tool_calls=[
                dict(
                    type="function",
                    id=call_id,
                    function=dict(name=name, arguments=json.dumps(args)),
                )
            ],
        )
        event, selected, refs = self.record_decision(turn, wire, reply, name)
        if isinstance(event, tuple):
            run, commit = event
            value = await run()
            with self.store.transaction() as tx:
                event = complete_external(
                    tx, self.case, turn, 0, commit, value, None, registry=self.hooks["tools"]
                )
        with self.store.transaction() as tx:
            tx.end_turn(self.case, turn)
            feedback = event.get("feedback", {})
            if name == "read_evidence" and "text" in feedback:
                self.receipt = feedback["evidence_id"]
            if name in ("update_hypothesis", "update_claim") and feedback.get("status") in (
                "UPDATED",
                "RECORDED",
            ):
                graph = load_task_graph(tx, self.case, self.actor)
                field = "hypotheses" if name == "update_hypothesis" else "claims"
                ref = feedback[field][0]
                short, version = (ref if isinstance(ref, str) else ref["ref"]).split("@")
                key = graph.communication_ids()[short]
                row = graph.hypothesis(key) or graph.claims[key]
                if row.version != int(version):
                    raise ContractViolation("VERSION_MISMATCH")
                feedback = dict(
                    feedback, statement=getattr(row, "statement", None) or row.mechanism
                )
                self.receipt = key + "@" + version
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

        if self.initial and not self.yielded:
            with self.store.transaction(write=False) as tx:
                correction = self.scoping_feedback(tx)
        else:
            correction = self.progress_feedback(name, args, event, selected, refs)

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
        output = {**output, **correction}
        self.previous = (turn, call_id, output)
        return output

    def progress_feedback(self, name, args, event, selected, refs):
        key = lookup_key({"function": {"name": name, "arguments": json.dumps(args)}}, event)
        fresh = key and (self.actor, key) not in self.seen
        if key:
            self.seen.add((self.actor, key))
        if name == "bash" and not event.get("runtime_facts", {}).get("nonempty"):
            fresh = False
        new_refs = {(self.actor, "ref", pin) for pin in refs} - self.seen
        self.seen.update(new_refs)
        progressed = selected or new_refs or fresh or recovery_progress(event)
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
    import asyncio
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
            async with asyncio.timeout(max(0, limits["deadline"] - time())):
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
                    result = await model.run_session(tools, prompt, charge)
                    with store.transaction(write=False) as tx:
                        running = tx.instances(case_id)[tools.actor]["status"] == "RUNNING"
                    if running:
                        if not tools.initial or not model.idle_request:
                            raise ContractViolation("SDK_IDLE_WITHOUT_TRANSFER")
                        tools.record_decision(
                            uuid4().hex,
                            model.idle_request,
                            dict(role="assistant", content=result.final_response),
                        )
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
        except TimeoutError:
            reason = "CASE_DEADLINE_REACHED"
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
