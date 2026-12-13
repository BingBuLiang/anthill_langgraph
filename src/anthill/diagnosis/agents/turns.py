"""Serial Case role activations. Only the current call stack owns execution authority."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from json import JSONDecodeError, loads

from anthill.contracts.communication import CommunicationEnvelope
from anthill.contracts.errors import ContractViolation
from anthill.diagnosis.agents.structured import ModelDelivery, invoke_with_delivery


@dataclass
class RoleSession:
    """Index original private records without copying raw material into the next lease."""

    active: bool = False
    recovered_length: bool = False
    # References to the committed envelopes only. Never transfer an activation's authority.
    messages: dict[str, CommunicationEnvelope] = field(default_factory=dict)
    # Only positions survive a change of execution grant. No text or receipt IDs.
    windows: dict[tuple[str, int, int], str] = field(default_factory=dict)
    interactions: list[dict] = field(default_factory=list)
    previous: tuple[dict, ...] = ()

    def note_message(self, envelope: CommunicationEnvelope) -> None:
        self.messages.setdefault(envelope.message_id, envelope)

    def remember(self, kind: str, invocation: str, message: dict, record: dict) -> None:
        if record.get("status") not in {"SAVED", "SAVED_WITH_OMISSION"}:
            return
        if kind == "assistant_received":
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    continue
                self.interactions.append({
                    "invocation": invocation, "call_id": call.get("id"),
                    "tool": call["function"].get("name"), "assistant": record,
                })
        elif kind == "tool_outcome":
            for row in reversed(self.interactions):
                if (row["invocation"], row["call_id"]) != (invocation, message.get("tool_call_id")):
                    continue
                row["outcome"] = record
                try:
                    result = loads(message["content"])
                except (KeyError, JSONDecodeError, TypeError):
                    return
                if isinstance(result, dict):
                    for key in ("status", "executed", "code", "committed"):
                        if key in result:
                            row[key] = result[key]
                return

    def recover_length(self, code: str) -> bool:
        if code != "MODEL_TOOL_RESPONSE_TRUNCATED" or self.recovered_length:
            return False
        self.recovered_length = True
        return True

    def project(self) -> dict:
        context: dict = {"prior_role_interactions": self.previous} if self.previous else {}
        if self.recovered_length:
            context["response_limit"] = "A response exceeded the output limit and was discarded. Use shorter calls."
        return context


async def run_agent_turns[T](
    session: RoleSession, turn: Callable[[int], Awaitable[T | None]],
    *, limit: int | None = None,
) -> T | None:
    """A turn handles one checked exchange or a pending action in its batch."""
    if session.active:
        raise ContractViolation("ROLE_ALREADY_ACTIVE")
    session.active = True
    session.recovered_length = False
    # Previous authorizations, arguments, raw text and judgments are not receipts
    # for this activation. The full exchanges remain in the private archive.
    session.previous = tuple(
        {k: row[k] for k in ("tool", "status", "executed", "code", "committed") if k in row}
        for row in session.interactions[-16:]
    )
    try:
        revision = 0
        while limit is None or revision < limit:
            result = await turn(revision)
            if result is not None:
                return result
            revision += 1
    finally:
        session.active = False


async def invoke_native(
    delivery: ModelDelivery, messages: list[dict], invoke: Callable[[list[dict]], Awaitable[dict]],
    *, managed: bool, prepare: bool, grouped: bool = True,
    before_dispatch: Callable[[], None] | None = None,
) -> dict:
    """Apply the same wire authorization and acknowledgment to each role."""
    if prepare:
        if grouped:
            messages = delivery.prepare_native_current(messages)
        if delivery.prepare is not None:
            prepared = delivery.prepare(messages, lambda _: True)
            if not isinstance(prepared, list):
                raise ContractViolation("INVALID_NATIVE_MESSAGES")
            messages = prepared
        messages = delivery.render(messages)
        delivery.check_wire_authority(messages)
        delivery.record_wire(messages)
        if before_dispatch:
            before_dispatch()
        delivery.dispatch(messages)
    return await invoke_with_delivery(invoke(messages), delivery, messages, managed=managed, native=True)
