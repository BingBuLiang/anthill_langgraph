"""One offline presentation of frozen interaction and investigation selections."""

from copy import deepcopy
from dataclasses import dataclass

from anthill.case.tools import saved_action_ref
from anthill.context.decision_history import Delivery, History, Turn, UnprovenHistory, reconstruct
from anthill.context.decision_selection import Selection, classify, select
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.history import delivered_messages, request_execution

_HISTORY = (
    "以下是当时的判断和未知条件，可能已被修订或解决。旧判断不是当前事实或证据，"
    "旧问题不是当前待办。请结合后续观测和当前有效对象重新判断。"
)
_PRIOR = "此前委托仅供复核。按当前 REQUEST 指定的命题和版本独立验证并提交本次 REPORT。"


@dataclass(frozen=True)
class DecisionInputs:
    """Verified facts for one instance, never inferred from presentation indexes.

    Recoverable IDs require a usable locator and sufficient budget for the necessary
    pages. Omit uncertain IDs. Only confirmed input attempts can supply deliveries.
    """

    authorized: frozenset[str]
    recoverable: frozenset[str]
    deliveries: tuple[Delivery, ...]
    revisions: dict[str, str]
    boundaries: frozenset[str] = frozenset()
    forced: frozenset[str] = frozenset()
    allow_absent_content: bool = False


@dataclass(frozen=True)
class Decisions:
    history: History
    selection: Selection
    authorized: frozenset[str]  # Currently authorized private text, including native copies.
    omissions: tuple[tuple[str, str], ...] = ()  # First occurrence and approved capacity step.
    # Only for backends verified to accept tool calls with the content field absent.
    allow_absent_content: bool = False
    inputs: DecisionInputs | None = None


def freeze_decisions(tx, case, actor, inputs: DecisionInputs):
    data = deepcopy(inputs)
    try:
        history = reconstruct(tx, case, actor, deliveries=data.deliveries,
                              boundaries=data.boundaries)
        selection = select(history, authorized=data.authorized, revisions=data.revisions,
                           forced=data.forced)
    except UnprovenHistory as error:
        raise ContractViolation("CONTEXT_CHECKPOINT_INVALID") from error
    return Decisions(history, selection, data.authorized,
                     allow_absent_content=data.allow_absent_content, inputs=data)


@dataclass(frozen=True)
class Coverage:
    covered: frozenset[str]
    omitted: frozenset[str]
    independent: frozenset[str]


def _assistant(turn: Turn, keep_plan: bool, allow_absent: bool):
    message = deepcopy(turn.message)
    if keep_plan or not turn.ready or not turn.jointly_delivered:
        return message
    body = classify(message["content"])
    if not body or not body.plan:
        return message
    before, _, after = message["content"].partition(f"<plan>{body.plan}</plan>")
    # Drop only the separator belonging to the removed paragraph.
    text = before + after if before.strip() and after.strip() else (
        before.rstrip() if before.strip() else after.lstrip()
    )
    if text:
        return {**message, "content": text}
    if allow_absent:
        return {key: value for key, value in message.items() if key != "content"}
    return message


def prepare(tx, scope, decisions: Decisions, folded):
    """Resolve exact identities. Protection takes precedence over a prior fold."""
    history, choice = decisions.history, decisions.selection
    task = history.current
    case, actor = scope
    instance = tx.instances(case)[actor]
    if (task.scope != scope or task.task_id != instance["task_id"]
            or task.hypothesis_id != instance["hypothesis_id"]
            or task.hypothesis_id and tx.active_request(case, actor) != task.request):
        raise PermissionDenied("DECISION_TASK_CHANGED")
    turns = {t.turn: t for t in history.turns}
    protected = set(choice.protected)
    native = (set(choice.h) - set(folded)) | protected
    if ((set(choice.h) | protected) - turns.keys()
            or any(turns[t].task != task for t in choice.h)):
        raise ContractViolation("DECISION_INVALID_SELECTION")
    if not native <= decisions.authorized:
        raise PermissionDenied("DECISION_ACCESS_CHANGED")
    latest = next((t.turn for t in reversed(history.turns) if t.finished), None)
    messages = {}
    blocked = False
    for key, turn in turns.items():
        if turn.task == task and not turn.ready:
            blocked = True
        if (not turn.ready or (turn.task == task and blocked)) and key not in protected:
            raise ContractViolation("DECISION_MISSING_PROTECTION")
        if (turn.task.scope != scope or turn.task.task_id != task.task_id
                or turn.task.hypothesis_id != task.hypothesis_id):
            raise PermissionDenied("DECISION_TASK_CHANGED")
        if task.hypothesis_id:
            request = tx.invocation(case, key).get("bindings", {}).get("report")
            if (not request or request != turn.task.request
                    or tx.message(case, request)["hypothesis"] != turn.task.version):
                raise PermissionDenied("DECISION_TASK_CHANGED")
        if key not in native:
            continue
        if not turn.finished or None in turn.actions:
            raise ContractViolation("DECISION_INCOMPLETE_TURN")
        messages[key] = _assistant(turn, key == latest or key in protected,
                                   decisions.allow_absent_content)
    return messages


def _source(task, ref):
    row = {"turn": ref}
    if task.request:
        row.update(request_id=task.request, hypothesis=task.version)
    return row


def reassigned_investigation(tx, case, actor, rid, pin, execution):
    """Only the failed executor's work for this exact assignment, never its receipts."""
    binding = request_execution(tx, case, rid)
    previous = binding.recovered_from
    observations, evidence, hints = set(), set(), {}
    if (not previous or binding.executor() != actor
            or pin not in dict(delivered_messages(tx, case, previous)).get(rid, ())):
        return observations, evidence, hints
    try:
        history = reconstruct(tx, case, previous)
    except UnprovenHistory:
        return observations, evidence, hints
    for turn in history.turns:
        if (not turn.finished or turn.task.request != rid or turn.task.version != pin
                or turn.execution != execution):
            continue
        for action in turn.actions:
            result = action.get("feedback") or action.get("result")
            if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
                continue
            if oid := result.get("observation_id"):
                observations.add(oid)
            evidence.update(item["ref"] for item in result.get("evidence_refs", ()))
            if ref := result.get("evidence_id"):
                evidence.add(ref)
            if action["name"] == "search_evidence":
                evidence.update(item["evidence_id"] for item in result.get("matches", ()))
        # Keep just the latest unambiguous pair. Local turn aliases and plans stay private.
        body = classify(turn.message.get("content"))
        if body and (body.assessment or body.gap):
            note = {"request_id": rid, "hypothesis": pin}
            if body.assessment:
                note["assessment"] = body.assessment
            if body.gap:
                note["gap"] = body.gap
            hints = {"prior_investigation": [note], "investigation_guidance": _HISTORY}
    return observations, evidence, hints


def investigation_sources(history):
    turns = {t.turn: t for t in history.turns}
    return turns, {key: f"T{i}" for i, key in enumerate(turns, 1)}


def investigation(decisions: Decisions, messages, sources=None):
    """Rebind complete groups by original occurrences, never by searching for text."""
    history, choice = decisions.history, decisions.selection
    task = history.current
    turns, refs = sources or investigation_sources(history)
    current = tuple(g for g in choice.m if g.task == task)
    if (current != choice.current or choice.latest != (current[-1] if current else None)
            or choice.prior != tuple(g for g in choice.m if g.task != task)):
        raise ContractViolation("DECISION_INVALID_PARTITION")
    cuts = dict(decisions.omissions)
    if len(cuts) != len(decisions.omissions):
        raise ContractViolation("DECISION_INVALID_OMISSION")
    covered, omitted, independent = set(), set(), set()
    fields = {}
    first = {key: g.occurrences[0] for g in choice.prior for key in g.occurrences}
    prior_native = [
        {**_source(turns[key].task, refs[key]), "assistant_position": i,
         **({"first_turn": refs[first[key]]} if key in first and first[key] != key else {})}
        for i, key in enumerate(messages, 1) if turns[key].task != task
    ]
    if prior_native:
        fields["prior_interactions"] = prior_native

    last_sequence = -1
    for group in choice.m:
        if not group.occurrences:
            raise ContractViolation("DECISION_SOURCE_MISMATCH")
        origin = group.occurrences[0]
        prior = group.task != task
        if (group.task.scope != task.scope or not set(group.occurrences) <= decisions.authorized
                or prior and not (task.request and group.task.request and task.hypothesis_id
                                  and group.task.hypothesis_id == task.hypothesis_id
                                  and group.task.task_id == task.task_id)):
            raise PermissionDenied("DECISION_ACCESS_CHANGED")
        for key in group.occurrences:
            turn = turns.get(key)
            if not turn or turn.task != group.task or turn.sequence <= last_sequence:
                raise ContractViolation("DECISION_SOURCE_MISMATCH")
            last_sequence = turn.sequence
            body = classify(messages.get(key, turn.message).get("content"))
            if (not body or not (body.assessment or body.gap)
                    or (body.assessment, body.gap) != (group.assessment, group.gap)):
                raise ContractViolation("DECISION_PARTIAL_GROUP")
        step = cuts.pop(origin, None)
        if any(key in messages for key in group.occurrences):
            covered.add(origin)
        elif step is not None:
            expected = "6A-1" if prior else "6C" if group == choice.latest else "6A-2"
            if step != expected:
                raise ContractViolation("DECISION_INVALID_OMISSION")
            omitted.add(origin)
        else:
            independent.add(origin)
            row = _source(group.task, refs[origin])
            if group.assessment is not None:
                row["assessment"] = group.assessment
            if group.gap is not None:
                row["gap"] = group.gap
            section = "prior_investigation" if prior else "current_investigation"
            fields.setdefault(section, []).append(row)
    if cuts or len(covered | omitted | independent) != len(choice.m):
        raise ContractViolation("DECISION_INVALID_PARTITION")
    if fields:
        prior = "prior_investigation" in fields or prior_native
        fields["investigation_guidance"] = _HISTORY + (_PRIOR if prior else "")
    return fields, Coverage(frozenset(covered), frozenset(omitted), frozenset(independent))


def check_pending_saves(decisions: Decisions, native, notices):
    """A pending diagnostic result requires its latest matching submission receipt."""
    pending = {item["result_ref"] for item in notices}
    for turn in reversed(decisions.history.turns):
        if not pending:
            return
        for action in turn.actions:
            if action and (ref := saved_action_ref(action)) in pending:
                if turn.turn not in native:
                    raise ContractViolation("DECISION_PENDING_SAVE")
                pending.remove(ref)
    if pending:
        raise ContractViolation("DECISION_PENDING_SAVE")
