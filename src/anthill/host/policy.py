"""Narrow the Host CLI grant by deployed devices and explicit user restrictions."""

from __future__ import annotations

from collections.abc import Collection, Iterable

from pydantic import Field, model_validator

from anthill.case.records import CaseRecord, TaskContract, UserTaskConstraints
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.observations import (
    InMemoryObservationStore,
    ObservationRecord,
    OutputStream,
    RawOutputRef,
)
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.history import (
    GENERAL, SCOPING, delivered_requests, material_delivered, recipient_message, source_revision,
)
from anthill.host.instances import ROOT_TASK
from anthill.network.cli_policy import configuration_scope
from anthill.network.errors import UnsupportedRead
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.reasoning.graph import load_task_graph, resolve_target
from anthill.topology.versions import topology_id, topology_ref, topology_version


def _normalize(devices: Iterable[str]) -> frozenset[str]:
    return frozenset(device.strip().upper() for device in devices if device.strip())


class HostPolicy(StrictModel):
    """可信 Host 侧的授权基线。"""

    readable_devices: frozenset[str]
    denied_read_devices: frozenset[str] = frozenset()
    allowed_operations: frozenset[str]
    denied_operations: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    allowed_config_sections: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def no_conflict(self) -> HostPolicy:
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        if self.allowed_operations & self.denied_operations:
            raise ValueError("allowed_operations overlaps denied_operations")
        return self


class EffectivePolicy(HostPolicy):
    """核定后的生效策略，可直接写入 `TaskContract`。"""

    readable_devices: frozenset[str] = Field(min_length=1)
    allowed_operations: frozenset[str] = Field(min_length=1)


def default_read_policy(
    *, deployed_devices: Collection[str],
    config_sections: frozenset[str] = frozenset(),
) -> HostPolicy:
    """Read-only defaults for a caller-provided inventory, with no configuration grant by default."""
    return HostPolicy(
        readable_devices=_normalize(deployed_devices),
        allowed_operations=frozenset({READ_CLI}),
        allowed_config_sections=config_sections,
    )


def resolve_policy(
    *,
    deployed_devices: Collection[str],
    host_policy: HostPolicy,
    user_constraints: UserTaskConstraints,
    cli_requested_devices: Collection[str] = (),
) -> EffectivePolicy:
    """合成生效策略。"""
    deployed = _normalize(deployed_devices)
    readable = deployed & _normalize(host_policy.readable_devices)

    requested = _normalize(cli_requested_devices)
    outside = requested - deployed
    if outside:
        raise PermissionDenied(
            "requested devices are not deployed in this lab: " + ", ".join(sorted(outside))
        )
    if requested:
        readable &= requested

    narrowing = _normalize(user_constraints.requested_devices)
    if narrowing:
        inside = narrowing & deployed
        if not inside:
            raise PermissionDenied(
                "the question restricts investigation to devices outside this lab: "
                + ", ".join(sorted(narrowing))
            )
        readable &= inside

    denied = _normalize(host_policy.denied_read_devices) | _normalize(
        user_constraints.denied_read_devices
    )
    readable -= denied
    if not readable:
        raise PermissionDenied(
            "no readable devices remain after policy resolution; "
            "the task cannot start without authorized read access"
        )

    denied_operations = frozenset(
        op.strip() for op in host_policy.denied_operations | user_constraints.denied_operations
        if op.strip()
    )
    if READ_CLI not in host_policy.allowed_operations or READ_CLI in denied_operations:
        raise PermissionDenied(
            "no authorized read operation remains after policy resolution; "
            "the task cannot start without an executable read capability"
        )

    return EffectivePolicy(
        readable_devices=readable,
        denied_read_devices=denied,
        excluded_fault_targets=(
            _normalize(host_policy.excluded_fault_targets)
            | _normalize(user_constraints.excluded_fault_targets)
        ) & deployed,
        allowed_operations=frozenset({READ_CLI}),
        allowed_config_sections=host_policy.allowed_config_sections,
        denied_operations=denied_operations,
    )


class ReadPermissionPolicy:
    """Host grants for CLI reads, including restricted daemon configuration."""

    def __init__(
        self,
        supported_operations: set[str],
        denied_operations: set[str] | None = None,
        allowed_config_sections: set[str] | None = None,
        denied_config_sections: set[str] | None = None,
    ) -> None:
        """初始化只读授权策略。"""
        self._supported = frozenset(supported_operations)
        self._denied = frozenset(denied_operations or ())
        self._allowed_sections = frozenset(allowed_config_sections or ())
        self._denied_sections = frozenset(denied_config_sections or ())

    @classmethod
    def for_task(cls, task: TaskContract) -> "ReadPermissionPolicy":
        return cls(
            set(task.allowed_operations), set(task.denied_operations),
            set(task.allowed_config_sections), set(task.denied_config_sections),
        )

    @property
    def supported_operations(self) -> frozenset[str]:
        """返回构造时冻结的只读能力集合。"""
        return self._supported

    @property
    def denied_operations(self) -> frozenset[str]:
        """返回构造时冻结的显式拒绝操作集合。"""
        return self._denied

    def check(self, task: TaskContract, request: ReadRequest) -> None:
        if request.device in task.denied_read_devices:
            raise PermissionDenied(f"device read denied: {request.device}")
        if request.device not in task.readable_devices:
            raise PermissionDenied(f"device not readable: {request.device}")
        if READ_CLI in self._denied or READ_CLI in task.denied_operations:
            raise PermissionDenied("CLI read denied")
        if READ_CLI not in self._supported or READ_CLI not in task.allowed_operations:
            raise UnsupportedRead(READ_CLI)
        configuration, section = configuration_scope(request.command)
        if not configuration:
            return
        denied = task.denied_config_sections | self._denied_sections
        if "all" in denied:
            raise PermissionDenied("configuration denied")
        if section is None:
            if denied:
                raise PermissionDenied("configuration includes restricted sections")
            return
        if section in task.denied_config_sections:
            raise PermissionDenied(f"config section denied by task: {section}")
        if section not in task.allowed_config_sections:
            raise PermissionDenied(f"config section not allowed by task: {section}")
        if section in self._denied_sections:
            raise PermissionDenied(f"config section denied by policy: {section}")
        if section not in self._allowed_sections:
            raise PermissionDenied(f"config section not allowed by policy: {section}")


def authorize_raw_stream(
    case: CaseRecord, current: CaseRecord, observation: ObservationRecord | None,
    stream: OutputStream,
) -> tuple[ObservationRecord, RawOutputRef]:
    """Bind the committed observation to the current task before disclosing a raw stream."""
    if case.case_id != current.case_id or current.task != case.task:
        raise RawOutputError("RAW_OUTPUT_CASE_CONTEXT_MISMATCH")
    if observation is None:
        raise RawOutputError("RAW_OUTPUT_OBSERVATION_NOT_COMMITTED")
    if observation.case_id != current.case_id or not authorize_observation(current.task, observation):
        raise RawOutputError("RAW_OUTPUT_UNAVAILABLE")
    ref = next((item for item in observation.outputs if item.stream == stream), None)
    if ref is None:
        raise RawOutputError("RAW_OUTPUT_STREAM_UNAVAILABLE")
    return observation, ref


def authorize_observation(task, observation):
    if observation is None:
        return False
    try:
        request = ReadRequest(request_id=observation.observation_id, case_id=observation.case_id,
                              device=observation.device, command=observation.command)
        ReadPermissionPolicy.for_task(task).check(task, request)
    except DomainError:
        return False
    return True


def authorized_observation_stdout(case, observation) -> bool:
    """Authorize a captured observation independently of command success."""
    return (
        observation is not None
        and observation.case_id == case.case_id
        and any(ref.stream == "stdout" for ref in observation.outputs)
        and authorize_observation(case.task, observation)
    )


def authorized_stdout(case, observation) -> bool:
    """Check both the requested scope and the physical capture, including historical reads."""
    return (
        observation is not None
        and observation.case_id == case.case_id
        and observation.status == "SUCCEEDED"
        and any(ref.stream == "stdout" for ref in observation.outputs)
        and authorize_observation(case.task, observation)
    )


def require_current_basis(tx, case_id, actor, *, topology=True, topology_chain=False):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn)
    current = source_revision(tx, case_id)
    if not basis or basis.get("case") != current["case"]:
        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
    if not topology:
        return
    expected = basis.get("topology")
    # Only this invocation's own confirmed windows may advance its topology basis.
    if expected != current["topology"]:
        for _, receipt in tx.actor_events(case_id, actor, kinds=("material_delivered",)):
            if receipt["turn"] == turn and (change := receipt.get("feature_transition")):
                if change[0] == expected:
                    expected = change[1]
    if topology_chain:
        for action in tx.actions(case_id, turn):
            if action["name"] not in {"record_topology", "correct_topology"} or action["outcome"] != "EXECUTED":
                continue
            transition = (action.get("runtime_facts") or {}).get("topology_transition")
            if transition is None:
                transition = action.get("result", {}).get("_topology_transition")
            if transition:
                before, after = transition
                if before != expected:
                    raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
                expected = after
    if expected != current["topology"]:
        raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")


def resolve(tx, case_id, actor, ref, *, snapshot, material, handoff=False):
    if candidate := tx.saved_result(case_id, ref):
        return ref if candidate["actor"] == actor else None
    if target := resolve_target(tx, case_id, actor, ref):
        if target in material_delivered(tx, case_id, actor):
            return target
        # The recipient's first wire can carry an authorized INFORM or open REQUEST.
        # A queued reference alone does not authorize recall or onward disclosure.
        for _, event in tx.pending(case_id, actor):
            if "message_id" not in event:
                continue
            message = recipient_message(tx, case_id, event["message_id"])
            if message["receiver"] != actor or target not in (
                *message.get("references", ()), message.get("hypothesis"),
            ):
                continue
            if message["primitive"] in {"INFORM", "REPORT", "HANDOFF"} or event["message_id"] in tx.relations(case_id):
                return target
        return None
    if ref.startswith("topology:"):
        key, _, version = ref.rpartition("@")
        basis = snapshot(tx, case_id)[1].citation_basis().get(key)
        if not basis or topology_version(basis) != version:
            return None
        if handoff:
            return ref if tx.instances(case_id)[actor]["capability"] == SCOPING and ref in _overview_pins(tx, case_id, actor) else None
        pin = ref
    else:
        pin = material(tx, case_id, ref)
        if ref.startswith("E"):
            return pin if pin == ref else None
    if pin is None or pin in material_delivered(tx, case_id, actor):
        return pin
    for _, event in tx.pending(case_id, actor):
        if "message_id" in event:
            message = recipient_message(tx, case_id, event["message_id"])
            if message["receiver"] == actor and pin in (
                *message.get("references", ()), *message.get("targets", ()),
            ):
                return pin
    return None


def read_access(tx, case_id, actor, *, gateway=None, read_gateway, command_catalog):
    case = tx.get(case_id)
    if gateway is None and read_gateway:
        gateway = read_gateway(case, InMemoryObservationStore(), actor)
    if gateway is None:
        return False, False
    cli = cli_allowed(case.task) and getattr(
        gateway, "supports_cli", callable(getattr(gateway, "admit_cli_request", None)),
    )
    refresh = getattr(gateway, "supports_refresh", command_catalog is None)
    return cli, refresh


def owns_diagnostic_task(tx, case_id, actor):
    rows = tx.instances(case_id)
    row = rows.get(actor)
    if not row or row["hypothesis_id"] is not None or row["status"] == "DONE":
        return False
    task_id = row["task_id"]
    if task_id == ROOT_TASK:
        return tx.execution(case_id)[0] == actor
    return task_id is not None and not any(
        key != actor and other["task_id"] == task_id and other["hypothesis_id"] is None
        and other["status"] != "DONE" for key, other in rows.items()
    )


def authorize(
    tx, case_id, actor, op, target, *, read_access, registered, allow_model_raw_output,
    store, command_catalog, read_gateway, material, resolve, logical_updates=False,
):
    if op in {"menu", "dispatch"}:
        if target == "update_logical_topology":
            if not logical_updates:
                return False
            if owns_diagnostic_task(tx, case_id, actor):
                return True
            request = tx.active_request(case_id, actor)
            row = tx.instances(case_id).get(actor)
            return bool(request and row and row["hypothesis_id"] and row["status"] != "DONE"
                        and (op == "menu" or request in delivered_requests(tx, case_id, actor)))
        if target == "update_ledger":
            return owns_diagnostic_task(tx, case_id, actor)
        if target == "read_cli":
            return read_access(tx, case_id, actor)[0]
        if target in {"bash", "read_observation", "search_observations", "search_evidence",
                      "record_evidence", "read_evidence"}:
            if not allow_model_raw_output or store is None:
                if op == "dispatch":
                    raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
                return False
        if target != "list_commands" or op == "dispatch":
            return True
        task = tx.get(case_id).task
        if not command_catalog or not read_gateway or not cli_allowed(task):
            return False
        gateway = read_gateway(tx.get(case_id), InMemoryObservationStore(), actor)
        if getattr(gateway, "supports_refresh", False):
            return False
        return any(gateway.replay_commands(
            device, case_id=case_id, authorized=(device in task.readable_devices), permits=None,
        ) for device in task.readable_devices if device in command_catalog)
    if op in {"start", "discover", "invoke", "request", "handoff", "inform", "report", "cancel"}:
        return target in registered
    if op == "disclose":
        ref = target[1]
        if ref.startswith("E"):
            return material(tx, case_id, ref) == ref
        if ref.startswith("topology:"):
            if tx.instances(case_id)[actor]["capability"] == SCOPING and target == (GENERAL, ref, "handoff"):
                return resolve(tx, case_id, actor, ref, handoff=True) == ref
            return ref in material_delivered(tx, case_id, actor) and resolve(tx, case_id, actor, ref) == ref
        # Resolution can expose the next inbox item; disclosure needs a receipt, not a queue entry.
        if ref.startswith(("hyp:", "claim:")):
            return ref in material_delivered(tx, case_id, actor)
        return False
    if op in {"receive", "accept_handoff"}:
        return target in tx.instances(case_id)
    return op == "finish" and actor == tx.execution(case_id)[0]


def _overview_pins(tx, case_id, actor):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn) if turn else None
    return set((basis or {}).get("handoff_pins", ()))


def device_id(name, devices):
    """Inventory names are uppercase. Never normalize arbitrary topology or Evidence IDs."""
    if name.isascii() and name.upper() in devices:
        return name.upper()
    return name


def _device_node(tx, case_id, ref):
    devices = tx.get(case_id).task.readable_devices
    device = device_id(ref, devices)
    if device not in devices:
        return ref
    nodes = [n for n in tx.topology(case_id).nodes.values()
             if not n.retracted and device_id(n.id, devices) == device]
    if len(nodes) == 1 and nodes[0].type.lower() == "device":
        return nodes[0].id
    return ref


def bind_topology(tx, case_id, actor, ref, delivered, *, overview=(), field="references"):
    """Select an exact receipt before the caller checks currency and operation permissions."""
    matches = {p for p in (*delivered, *overview) if topology_ref(p) and topology_id(p) == ref}
    if not matches:
        return None
    # A turn may disambiguate versions of one entity, never two entities with the same ID.
    if len(matches) > 1 and len({p.rpartition("@")[0] for p in matches}) == 1:
        turn = tx.instances(case_id)[actor]["turn"]
        shown = set(overview)
        for _, event in tx.actor_events(case_id, actor, kinds=("material_delivered", "delivery")):
            if event["turn"] == turn:
                shown.update(event.get("refs", ()))
                for refs in event.get("references", {}).values():
                    shown.update(refs)
        matches &= shown
    if len(matches) == 1 and ref not in delivered:
        return matches.pop()
    raise ReferenceIssue("TOPOLOGY", "AMBIGUOUS", field, ref,
                         guidance="Use a unique delivered node or edge ID or query the current item.")


def handoff_pins(tx, case_id, actor, target, refs, authorize):
    """Only the selected, currently disclosable Scoping references may cross ownership."""
    overview = _overview_pins(tx, case_id, actor)
    candidates = material_delivered(tx, case_id, actor)
    pins, excluded = [], []
    for i, ref in enumerate(refs):
        if (ref.startswith("E") and ref[1:].isdigit()
                and authorize(tx, case_id, actor, "disclose", (target, ref))):
            pins.append(ref)
            continue
        try:
            pin = bind_topology(tx, case_id, actor, ref, candidates, overview=overview)
            if not pin and (name := _device_node(tx, case_id, ref)) != ref:
                pin = bind_topology(tx, case_id, actor, name, candidates, overview=overview)
        except ReferenceIssue:
            problem = "AMBIGUOUS_REFERENCE"
        else:
            problem = "NOT_IN_VISIBLE_OR_DELIVERED_TOPOLOGY"
            if pin:
                recipient = (target, pin, "handoff") if pin in overview else (target, pin)
                if authorize(tx, case_id, actor, "disclose", recipient):
                    pins.append(pin)
                    continue
                problem = "STALE_OR_DISCLOSURE_DENIED"
        reason = {
            "AMBIGUOUS_REFERENCE": "More than one entity or version matches this ID.",
            "NOT_IN_VISIBLE_OR_DELIVERED_TOPOLOGY": "No confirmed topology version for this ID.",
            "STALE_OR_DISCLOSURE_DENIED": "The version changed or sharing is not authorized.",
        }[problem]
        excluded.append({
            "field_path": f"references[{i}]", "invalid_refs": [ref], "code": problem,
            "reason": reason,
            "next_step": "Select a unique current node or edge ID from the visible topology "
                         "or query_topology, or omit this reference.",
        })
    return pins, excluded


def message_pins(tx, case_id, actor, refs, resolve, *, kind=None, field="references"):
    """Resolve only current knowledge. A short ID cannot upgrade an old receipt."""
    if not refs:
        return []
    bind = message_pin_resolver(tx, case_id, actor, resolve, kind=kind, field=field)
    return [bind(i, ref) for i, ref in enumerate(refs)]


def message_pin_resolver(tx, case_id, actor, resolve, *, kind, field="references"):
    state = load_task_graph(tx, case_id, actor)
    aliases = state.communication_ids() if state else {}
    delivered = material_delivered(tx, case_id, actor)

    def bind(index, ref):
        path = "hypothesis" if kind == "hyp" else f"{field}[{index}]"
        key = aliases.get(ref, ref.rpartition("@")[0] or ref)
        subject = (state.hypothesis(key) or state.claims.get(key)) if state else None
        if subject and kind != "topology":
            pin = f"{key}@{subject.version}"
            wrong_version = ref not in {pin, key} and ref not in aliases
            if wrong_version or pin not in delivered:
                if kind == "claim":
                    raise ReferenceIssue(
                        "REPORT", "EVIDENCE_DENIED", path, ref,
                        guidance=(
                            "This version is not current. Copy the exact current Claim version."
                            if pin in delivered else
                            "The current Claim version was not delivered. Use a Claim returned "
                            "to you in this investigation."
                        ),
                    )
                raise ReferenceIssue("REQUEST_TARGET", "UNAVAILABLE", path, ref,
                                     guidance="Use a current delivered version of this item.")
        elif kind in {"hyp", "claim"}:
            if kind == "claim":
                raise ReferenceIssue(
                    "REPORT", "EVIDENCE_DENIED", path, ref,
                    guidance="Choose a delivered Claim from this investigation.",
                )
            raise ReferenceIssue("REQUEST_TARGET", "UNAVAILABLE", path, ref,
                                 guidance="Select the exact current delivered hypothesis version.")
        else:
            try:
                pin = bind_topology(tx, case_id, actor, ref, delivered)
                if not pin and field == "targets":
                    name = _device_node(tx, case_id, ref)
                    if name != ref:
                        pin = bind_topology(tx, case_id, actor, name, delivered)
                pin = pin or ref
            except ReferenceIssue as exc:
                raise ReferenceIssue(
                    "AMBIGUOUS", "REFERENCE", path, ref, guidance=exc.guidance,
                ) from exc
        if kind == "claim" and not pin.startswith("claim:"):
            raise ReferenceIssue(
                "REPORT", "EVIDENCE_DENIED", path, ref,
                guidance="A verification report requires a Claim, not a Hypothesis.",
            )
        matches = not kind or pin.startswith(kind + ":")
        resolved = resolve(tx, case_id, actor, pin) if matches else None
        if not resolved or (kind and resolved != pin):
            guidance = "Use a current delivered reference authorized for sharing."
            if kind == "topology":
                guidance = ("Use query_topology for a current delivered topology node or edge ID. "
                            "Alternatively omit targets and provide an instruction.")
            elif kind == "hyp":
                guidance = "Select a current delivered hypothesis with its exact version."
            elif field == "references" and ref.startswith("E"):
                guidance = "Use a current Evidence ID authorized for sharing."
            raise ReferenceIssue("REFERENCE", "DENIED", path, ref, guidance=guidance)
        return resolved

    return bind


class ReportReferencesDenied(ContractViolation):
    def __init__(self, issues):
        self.issues = issues
        self.code = issues[0].code
        super().__init__(self.code)


def cli_allowed(task):
    return READ_CLI in task.allowed_operations and READ_CLI not in task.denied_operations
