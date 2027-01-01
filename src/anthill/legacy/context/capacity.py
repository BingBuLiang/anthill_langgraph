"""Measure the final request, including protocol framing and the dynamic tool menu."""

from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from math import ceil

from anthill.host.exceptions import ModelCallFailed

MAX_INPUT_BYTES = 2_000_000


@dataclass(frozen=True)
class Measurement:
    tokens: int
    size: int
    hard: int
    work: int
    byte_limit: int
    method: str
    wire_digest: str = ""
    safety: int = 0

    @property
    def blocked(self):
        return self.tokens > self.hard or self.size > self.byte_limit

    def reached(self, percent):
        return self.tokens * 100 >= self.work * percent or self.size > self.byte_limit

    def improves(self, previous, *, rejected=False):
        if (self.hard, self.byte_limit, self.method) != (
            previous.hard, previous.byte_limit, previous.method
        ):
            return False
        if rejected and self.wire_digest and self.wire_digest == previous.wire_digest:
            return False
        if previous.blocked:
            before = (max(0, previous.tokens - self.hard), max(0, previous.size - self.byte_limit))
            after = (max(0, self.tokens - self.hard), max(0, self.size - self.byte_limit))
            return after != before and all(a <= b for a, b in zip(after, before, strict=True))
        if self.size > previous.size or self.tokens > previous.tokens:
            return False
        return self.tokens < previous.tokens or (rejected and self.size < previous.size)


def measure_request(body, capacity, maximum, byte_limit, count_input, *, planning):
    # SDK JSON framing is independently checked at the transport boundary.
    def encode():
        return dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()

    if count_input is not None:
        try:
            tokens = count_input(body["messages"], body["tools"])
        except (ValueError, TypeError, RuntimeError) as exc:
            raise ModelCallFailed(
                "INPUT_COUNT_UNAVAILABLE", stage="BEFORE_DISPATCH", code="CONTEXT_BLOCKED"
            ) from exc
        method = getattr(count_input, "method", None)
        local = method in ("local_chat_template", "tiktoken_estimate")
        if not local:
            method = "provider_counter"
        safety = min(2000, ceil(capacity / 16)) if local else 0
    else:
        # 150 archived Flash requests: max prompt_tokens / wire bytes = 0.317.
        # Leave additional headroom for different content. Never infer an exact count.
        if body["model"] != "deepseek-flash":
            raise ModelCallFailed(
                "INPUT_COUNT_UNAVAILABLE", stage="BEFORE_DISPATCH", code="CONTEXT_BLOCKED"
            )
        tokens = ceil(len(encode()) / 3)
        method = "flash_wire_estimate"
        safety = min(2000, ceil(capacity / 16))
    if type(tokens) is not int or tokens < 0:
        raise ModelCallFailed(
            "INVALID_INPUT_COUNT", stage="BEFORE_DISPATCH", code="CONTEXT_BLOCKED"
        )
    output = min(maximum, max(1, capacity // 4)) if capacity <= maximum else maximum
    if not planning:
        output = min(maximum, max(1, capacity - safety - tokens))
    limit_key = "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
    body[limit_key] = output
    hard = capacity - safety - output
    if hard <= 0:
        raise ModelCallFailed("NO_INPUT_CAPACITY", stage="BEFORE_DISPATCH", code="CONTEXT_BLOCKED")
    work = hard - min(2000, hard // 8)
    wire = encode()
    if count_input is None:
        tokens = ceil(len(wire) / 3)
    return Measurement(
        tokens, len(wire), hard, work, byte_limit, method, sha256(wire).hexdigest(), safety
    )


def check_wire_size(body: bytes, limit: int) -> None:
    if len(body) > limit:
        raise ModelCallFailed("LLM_INPUT_LIMIT", code="LLM_INPUT_LIMIT", stage="BEFORE_DISPATCH")
