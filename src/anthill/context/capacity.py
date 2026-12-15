"""Request limits only. No eviction, summarization or automatic segmentation."""

from collections.abc import Callable

from anthill.host.exceptions import ModelCallFailed

MAX_INPUT_BYTES = 2_000_000


def output_budget(messages: list[dict], tools: list[dict], *, capacity: int, maximum: int,
                  count_input: Callable[[list[dict], list[dict]], int] | None) -> int:
    """Apply the configured provider counter to all messages and tool definitions."""
    if count_input is None:
        return min(capacity, maximum)
    count = count_input(messages, tools)
    if type(count) is not int or not 0 <= count < capacity:
        raise ModelCallFailed("LLM_INPUT_LIMIT", code="LLM_INPUT_LIMIT", stage="BEFORE_DISPATCH")
    return min(maximum, capacity - count)


def check_wire_size(body: bytes, limit: int) -> None:
    """Check the complete serialized SDK body independently of token accounting."""
    if len(body) > limit:
        raise ModelCallFailed("LLM_INPUT_LIMIT", code="LLM_INPUT_LIMIT", stage="BEFORE_DISPATCH")
