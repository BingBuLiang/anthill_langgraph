"""Run serial role activations with a single native delivery boundary."""

from collections.abc import Awaitable, Callable

from anthill.contracts.errors import ContractViolation
from anthill.host.structured import ModelDelivery, invoke_with_delivery
from anthill.host.session import RoleSession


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
