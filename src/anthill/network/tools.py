"""CLI tool parameters, command discovery and execution feedback."""

import logging
from difflib import SequenceMatcher
from json import loads
from sqlite3 import DatabaseError
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, JsonValue, ValidationError

from anthill.case.records import current_epochs
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES, RawOutputError
from anthill.host.budget import BudgetResource, charge, reservation_key, reserve_tool, settle_tool
from anthill.host.history import delivered_requests
from anthill.host.policy import authorize_observation, require_current_basis
from anthill.network.acquisition import AcquisitionResult
from anthill.network.errors import CliCommandDenied
from anthill.network.reads import ReadRequest
from anthill.network.static_reads import static_facts
from anthill.reasoning.records import Text as HypothesisRef
from anthill.tools import ToolContext
from anthill.tools.feedback import FeedbackError, ToolFeedback

Text = Annotated[str, Field(min_length=1, max_length=1600, pattern=r"\S")]

_Device = Annotated[Text, Field(description="Device ID in the readable scope.")]
_RefreshReason = Annotated[
    Text | None,
    Field(description="Explain why the prior observation is insufficient. Omit to allow reuse."),
]
_READ_PURPOSE = "What this read should clarify and why it matters."


class ListCommands(StrictModel):
    """Discover exact authorized static replay commands for one readable device.
    No command is run. A catalog entry does not guarantee usable output."""

    device: _Device


class CliReadProposal(StrictModel):
    """Read authorized CLI output. Check raw_delivery if text is missing. Command errors
    and empty responses leave network state unknown. Select citable lines with record_evidence."""

    device: _Device
    command: Text = Field(description="One permitted read-only command for this device.")
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: _RefreshReason = None


def list_commands(case, device: str, gateway) -> list[str]:
    """Return the authorized static replay catalog for one admitted device."""
    commands = gateway.replay_commands(
        device,
        case_id=case.case_id,
        authorized=(device in case.task.readable_devices),
        permits=None,
    )
    if commands is None:
        raise ContractViolation("STATIC_REPLAY_CATALOG_UNAVAILABLE")
    return list(commands)


_HypothesisRefs = Annotated[
    tuple[HypothesisRef, ...],
    Field(max_length=4, description="Use current delivered versions (H1@1). "
          "For verification use exact versions assigned by open requests."),
]


_CLI_OUTPUT = (
    f"Return full command output up to {MAX_WINDOW_BYTES} bytes, otherwise the first window. "
    "If output_complete is false, check guidance. For the next page pass continuation "
    "to read_observation with a purpose, keeping the explicit range unchanged. "
    "Repeating read_cli does not advance. Failed, empty or incomplete output cannot prove absence."
)

STATIC_CLI_DESCRIPTION = (
    "Retrieve the specified device's previously captured output for an exact command "
    "in the authorized static replay catalog. Only device state captured for this experiment "
    "is available. "
    "Repeating a command on that device returns the same captured state even if purpose changes. "
    f"{_CLI_OUTPUT} Use record_evidence to save relevant lines by observation ID."
)


class AttributedRead(CliReadProposal):
    __doc__ = (
        "Read or reuse authorized CLI output. Check status and cli_status. "
        "If text is missing, check raw_delivery. "
        + _CLI_OUTPUT
    )

    hypothesis_refs: _HypothesisRefs = ()


class ReadCliInput(StrictModel):
    """Execute one authorized read-only CLI command."""

    device: _Device
    command: Text = Field(description="One permitted read-only command for this device.")
    purpose: Text = Field(description=_READ_PURPOSE)


class CliFeedbackError(FeedbackError):
    allowed_commands: list[str] | None = None


class ReadCliFeedback(ToolFeedback):
    errors: list[CliFeedbackError] | None = None
    observation_id: str | None = None
    command_status: Literal["SUCCEEDED", "FAILED", "TIMED_OUT", "PERMISSION_DENIED", "UNSUPPORTED"] | None = None
    collected_at: str | None = None
    total_lines: int | None = None
    lines_read: tuple[int, int] | None = None
    text: str | None = None
    truncated: bool | None = None
    note: str | None = None


class ReadCliTool:
    name = "read_cli"
    description = (
        "Execute a permitted read-only CLI command on a device and save its observation. "
        "Output is limited to the first 50 complete lines; use read_observation for more. "
        "Failed, empty, or truncated output does not establish absence."
    )
    input_model = ReadCliInput
    resident_fields = ("text",)
    foldable = True

    def execute(self, arguments, context: ToolContext):
        try:
            request = self.input_model.model_validate(arguments)
        except ValidationError as exc:
            errors = [CliFeedbackError(path=".".join(map(str, issue["loc"])) or None,
                                    message=issue["msg"]) for issue in exc.errors()]
            async def invalid():
                return None
            def reject(_tx, _value, _error):
                return ReadCliFeedback(status="FAILED", errors=errors)
            return invalid, reject
        if not context.cli:
            async def unavailable():
                return None
            def reject_unavailable(_tx, _value, _error):
                return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                    message="CLI access is unavailable for this instance.")])
            return unavailable, reject_unavailable
        try:
            return context.cli.prepare(request)
        except CliCommandDenied as exc:
            allowed = list(exc.allowed_commands or ())
            async def denied():
                return None
            def reject_denied(_tx, _value, _error):
                return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                    path="command", allowed_commands=allowed or None,
                    message="The command is not authorized for this device. "
                            "Choose an exact permitted command." if allowed else
                            "The command is not authorized. Choose a permitted read-only command."
                )])
            return denied, reject_denied


class ReadCliCapability:
    """Case-scoped execution and archive publication, without exposing Host to the tool."""

    def __init__(self, tx, case_id, actor, *, read_gateway, read_access, read_seconds,
                 associate, store, material, allow_model_raw_output, visible=None,
                 coordinator=None):
        self.coordinator = coordinator
        self.visible = visible
        self.tx, self.case_id, self.actor = tx, case_id, actor
        self.read_gateway, self.read_access, self.read_seconds = read_gateway, read_access, read_seconds
        self.associate, self.store, self.material = associate, store, material
        self.allow_model_raw_output = allow_model_raw_output

    def prepare(self, proposal: ReadCliInput):
        tx, case_id, actor = self.tx, self.case_id, self.actor
        require_current_basis(tx, case_id, actor, topology=False)
        case = tx.get(case_id)
        request_id = f"read:{uuid4().hex}"
        gateway = self.read_gateway(case, InMemoryObservationStore(), actor)
        _, refresh = self.read_access(tx, case_id, actor, gateway=gateway)
        requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
        binding = next(iter(requests)) if len(requests) == 1 else None
        try:
            request, _ = gateway.admit_cli_request(ReadRequest(
                case_id=case_id, request_id=request_id, device=proposal.device,
                command=proposal.command, task_ref=binding,
            ))
        except CliCommandDenied as exc:
            if exc.code == "COMMAND_FAMILY_DENIED" and not refresh:
                exc.allowed_commands = gateway.replay_commands(
                    proposal.device, case_id=case_id,
                    authorized=proposal.device in case.task.readable_devices, permits=None,
                ) or ()
            raise
        instance = tx.instances(case_id)[actor]
        attribution = self.associate(tx, case_id, actor, AttributedRead(
            device=proposal.device, command=proposal.command, purpose=proposal.purpose,
        ), instance["capability"], binding)
        snapshot = None
        if refresh is False and self.store is not None:
            epochs = current_epochs(tx, case_id)
            if epochs.config_epoch and epochs.state_epoch:
                snapshot = epochs.model_dump()
                reused = self._reuse(tx, request, case, snapshot, instance["turn"])
                if reused is not None:
                    feedback, facts = reused
                    if not attribution(tx, feedback.observation_id):
                        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
                    return feedback, facts
                if self.coordinator:
                    join = self.coordinator.shared(request, snapshot)
                    if join:
                        def publish_shared(fresh, completed, error):
                            if (completed and not error and fresh.get(case_id) == case
                                    and current_epochs(fresh, case_id).model_dump() == snapshot):
                                reused = self._reuse(fresh, request, case, snapshot, instance["turn"])
                                if reused and attribution(fresh, reused[0].observation_id):
                                    return reused
                            return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                                message="共享读取未获得可复用的完整回显，请核对采集状态。")])
                        return join, publish_shared
        seconds = max(0, tx.execution(case_id)[1]["deadline"] - time())
        if self.read_seconds is not None:
            seconds = min(seconds, self.read_seconds)
        reservation = reservation_key(case_id, request_id)
        reserve_tool(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)

        async def read():
            return await gateway.read(request, timeout_seconds=seconds)

        async def run():
            if snapshot and self.coordinator:
                return await self.coordinator.foreground(request.device, read)
            return await read()

        def commit(fresh, value, error):
            if value is None and gateway.was_dispatched(request_id):
                fresh.record(case_id, kind="read_unconfirmed", actor=actor,
                             turn=fresh.instances(case_id)[actor]["turn"], reservation=reservation)
                return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                    message="读取已下发但结果未确认；不要直接重试，也不能推断网络状态。")])
            if value is not None and (not isinstance(value, AcquisitionResult)
                                      or value.request_id != request_id):
                raise ContractViolation("OBSERVATION_REQUEST_MISMATCH")
            count = (int(value.dispatched) if value.dispatched is not None
                     else int(value.executor is not None)) if value is not None else 0
            settle_tool(fresh, case_id, reservation, {BudgetResource.NETWORK_READ: count})
            if error or value is None:
                return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                    message="读取未完成；请检查设备或稍后重试，不能据此推断网络状态。")])
            try:
                with fresh.savepoint():
                    current = fresh.get(case_id)
                    if current.revision != case.revision or current.task != case.task:
                        fresh.record(case_id, kind="read_context_changed", actor=actor,
                                     acquisition_id=value.acquisition_id,
                                     reason_code="MODEL_CASE_CONTEXT_CHANGED")
                        return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                            message="案件上下文已变更；请在当前上下文重新检查读取需求。")])
                    observation = fresh.register_acquisition(request, value)
                    if not attribution(fresh, observation.observation_id):
                        return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                            message="读取上下文已变更；请重新检查当前诊断任务。")])
                    return self._feedback(fresh, observation, value, snapshot)
            except DatabaseError:
                logging.exception("Storage failure publishing read %s", request_id)
                return ReadCliFeedback(status="FAILED", errors=[CliFeedbackError(
                    message="保存观测失败；请检查存储状态后再试。")])

        return run, commit

    def _reuse(self, tx, request, case, snapshot, turn):
        """Only reuse an authorized, successful acquisition from this exact static snapshot."""
        case_id = self.case_id
        candidates = {o.observation_id: o for o in tx.observations(case_id)
                      if o.device == request.device and o.command == request.command}
        if not candidates:
            return None
        archive = self.store.raw_outputs(case_id)
        for event in reversed(tx.diagnosis_events(case_id)):
            facts = static_facts(event, snapshot)
            if not facts:
                continue
            oid = facts["observation_id"]
            observation = candidates.get(oid)
            if not observation or not authorize_observation(case.task, observation):
                continue
            raw = next(ref for ref in observation.outputs if ref.stream == "stdout")
            try:
                stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
                if list(stamp) != facts["_archive_stamp"]:
                    return None
                end = facts.get("end_byte")
                same_batch = event.get("turn") == turn and event.get("actor") == self.actor
                if end and (same_batch or self.visible and self.visible.covers(
                        oid, raw, [(0, end)], stamp)):
                    if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
                        return None
                    location = "本批次已有该回显" if same_batch else "首屏原文仍在当前上下文"
                    feedback = ReadCliFeedback(**{
                        **event["feedback"], "text": None, "status": "UNCHANGED",
                        "message": (f"静态快照已采集，复用 {oid}。{location}。"
                                    "可用 read_observation 查看其他行。"),
                    })
                    reuse = {"observation_id": oid, "_archive_digest": raw.digest,
                             "stream": "stdout", "start_byte": 0, "end_byte": end,
                             "_slice_digest": facts["_slice_digest"]}
                    # A prepared sibling is not proof of delivery to this model input.
                    proof = {"same_batch": True} if same_batch else {"reuse_ranges": [reuse]}
                    return feedback, dict(observation_id=oid, physical_reads=False,
                                          adapter_calls=0, reused=True, **proof)
                acquisition = tx.acquisition(case_id, oid)
                if acquisition is None:
                    return None
                feedback, restored = self._feedback(tx, observation, acquisition, snapshot)
            except RawOutputError:
                return None
            restored.update(adapter_calls=0, physical_reads=False, reused=True)
            message = f"复用静态观测 {oid}，未重新采集。"
            return feedback.model_copy(update={"message": message}), restored
        return None

    def _feedback(self, tx, observation, acquisition, snapshot):
        from anthill.evidence.windows import first_window

        raw = next((ref for ref in observation.outputs if ref.stream == "stdout"), None)
        status = observation.status.value
        if status == "SUCCEEDED" and acquisition.cli_status not in (None, "OUTPUT_PRESENT"):
            status = "FAILED"
        truncated = acquisition.truncated or bool(raw and (raw.truncated or raw.capture_complete is False))
        notes = []
        if status != "SUCCEEDED":
            notes.append("命令未成功完成；请更换命令或设备、确认权限，不能据此推断目标状态不存在。")
        if raw is None or raw.total_lines == 0:
            notes.append("没有可用输出；请尝试其他命令或观测，空输出不能证明目标状态不存在。")
        if truncated:
            notes.append("采集不完整；未采集部分不能证明不存在。")
        window = {}
        if raw and raw.total_lines and self.allow_model_raw_output and self.store is not None:
            archive = self.store.raw_outputs(self.case_id)
            last = min(50, raw.total_lines)
            # Find the largest complete line range that fits the existing material window.
            while last:
                _, end = archive.line_range(raw.digest, raw.captured_bytes, 1, last,
                                            index_digest=raw.index_digest, total_lines=raw.total_lines)
                if end <= MAX_WINDOW_BYTES:
                    break
                last -= 1
            if last:
                window = first_window(tx, self.case_id, self.actor, observation.observation_id,
                                      raw, end, self.store, self.material)
        if raw and raw.total_lines and "text" not in window:
            notes.append("正文未展示；可用 read_observation 查看。")
        elif raw and window.get("lines_read", [0, 0])[1] < raw.total_lines:
            notes.append("仅展示部分回显；可用 read_observation 查看其余行。")
        feedback = ReadCliFeedback(
            status="SUCCEEDED", observation_id=observation.observation_id,
            command_status=status, collected_at=observation.collected_at.isoformat(),
            total_lines=raw.total_lines if raw else 0,
            lines_read=tuple(window["lines_read"]) if "text" in window else None,
            text=window.get("text"), truncated=truncated, note=" ".join(notes) or None,
        )
        # Runtime material metadata is not part of the agent-facing feedback.
        facts = {key: value for key, value in window.items() if key != "text"}
        facts.update(observation_id=observation.observation_id, command_status=status,
                     adapter_calls=int(acquisition.executor is not None), physical_reads=acquisition.dispatched)
        if snapshot and status == "SUCCEEDED" and raw and raw.total_lines:
            if "_archive_stamp" not in facts:
                try:
                    archive = self.store.raw_outputs(self.case_id)
                    stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
                    facts["_archive_stamp"] = list(stamp)
                except RawOutputError:
                    return feedback, facts
            facts["static_epochs"] = snapshot
        return feedback, facts


def new_observation(result):
    """A new usable network read, independent of transport or archive success."""
    return bool(
        result.get("observation_id") and result.get("status") == "SUCCEEDED"
        and result.get("cli_status") in {None, "OUTPUT_PRESENT"}
        and not result.get("error_code") and not result.get("reused")
        and result.get("raw_delivery") != "ALREADY_VISIBLE"
        and (result.get("adapter_calls") if result.get("physical_reads") is None
             else result["physical_reads"])
    )


def denied_cli_key(event, calls):
    """Compare deterministic admission failures, not failed output or network facts."""
    if (event["name"], event["outcome"], event.get("reason_code")) != (
        "read_cli", "REJECTED", "COMMAND_FAMILY_DENIED",
    ):
        return None
    try:
        args = loads(calls[event["turn"], event["ordinal"]]["function"]["arguments"])
        detail = event["detail"][0]
        command = " ".join(args["command"].split())
        return (detail["device"], command, tuple(detail["allowed_commands"]))
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def catalog(tx, case_id, actor, device, *, read_gateway):
    case = tx.get(case_id)
    if device not in case.task.readable_devices:
        raise PermissionDenied("DEVICE_OUTSIDE_SCOPE")
    gateway = read_gateway(case, InMemoryObservationStore(), actor)
    return list_commands(case, device, gateway)


def commands(tx, case_id, actor, query: ListCommands, *, catalog):
    device = query.device.upper()
    commands = catalog(tx, case_id, actor, device)
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    return {"device": device, "commands": commands, "coverage": "AUTHORIZED_STATIC_REPLAY_CATALOG"}


def cli_admission_issue(
    exc: Exception, *, requested: str | None = None,
) -> dict[str, JsonValue] | None:
    """Return only the command choices already admitted by the read-only gateway."""
    if not isinstance(exc, CliCommandDenied):
        return None
    reason = exc.reason
    if requested is not None and exc.allowed_commands:
        # Only surface a wider capture when this exact device lists the base command.
        base, pipe, _ = requested.partition("|")
        wider = next((cmd for cmd in exc.allowed_commands
                      if pipe and cmd.casefold() == base.strip().casefold()), None)
        reason = (
            f"The filtered command is unavailable on {exc.device}. The catalog lists '{wider}' "
            "without the filter. You can locate captured text with search_observations when available."
            if wider else f"Choose an exact command listed for {exc.device}."
        )
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }


def cli_rejection(error, args):
    asked = args.get("command")
    issue = cli_admission_issue(error, requested=asked)
    assert issue is not None
    available = issue["allowed_commands"]
    issue["field_path"] = "command"
    guidance = "Choose a permitted read-only query or investigate through another available source."
    result = {"status": "REJECTED", "code": "COMMAND_NOT_SUPPORTED"}
    if available and asked:
        base = asked.partition("|")[0].casefold().split()

        def proximity(command):
            tokens = command.casefold().split()
            prefix = 0
            for a, b in zip(base, tokens, strict=False):
                if a != b:
                    break
                prefix += 1
            return prefix, tokens == base[:len(tokens)], SequenceMatcher(None, base, tokens).ratio()

        ranked = sorted(available, key=proximity, reverse=True)[:4]
        issue["allowed_commands"] = ranked
        best = proximity(ranked[0])
        closest = [cmd for cmd in ranked if proximity(cmd) == best]
        result.update(requested_command=asked, closest_authorized_commands=closest)
        guidance = "Use an exact command from the authorized replay catalog."
        prefix, complete, _ = best
        if complete and prefix < len(base):
            suffix = " ".join(asked.partition("|")[0].split()[prefix:])
            guidance += f" The suffix {suffix!r} is unavailable for this capture."
        elif complete and "|" in asked:
            guidance += " The filter is unavailable. The unfiltered capture is listed."
        elif len(available) > len(ranked):
            guidance += " list_commands shows the full catalog for this device."
    result["guidance"] = guidance
    issue["guidance"] = ("Compare the requested command with closest_authorized_commands "
                         "in the replay result." if available else guidance)
    return {"outcome": "REJECTED", "reason_code": error.code, "detail": [issue], "result": result}


PERMISSION_GUIDANCE = {
    "DEVICE_OUTSIDE_SCOPE": "Choose a device in readable_devices and an authorized operation.",
}
