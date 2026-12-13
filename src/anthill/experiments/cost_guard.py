"""Opt-in fail-closed DeepSeek experiment budget guard (existing CTBench contract)."""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


@contextmanager
def guard_case_model_cost(directory: Path, config):
    """Fail closed before every CTBench send, using provider peak no-cache ceilings."""
    from decimal import Decimal, InvalidOperation

    import openai
    from openai import _base_client

    http = getattr(_base_client, "httpx2", None)
    if http is None:
        import httpx as http

    def positive(name: str, floor: str = "0") -> Decimal:
        try:
            value = Decimal(config.get(name) or "")
        except InvalidOperation:
            value = Decimal(0)
        if not value.is_finite() or value <= 0 or value < Decimal(floor):
            raise ValueError(f"{name} must be a positive USD amount (minimum {floor}).")
        return value

    ceiling = positive("CTBENCH_MAX_MODEL_COST_USD")
    # Operator must explicitly verify peak rates against the current provider price card.
    input_rate = positive("CTBENCH_INPUT_USD_PER_MTOK", "0.30")
    output_rate = positive("CTBENCH_OUTPUT_USD_PER_MTOK", "1.20")
    base_url = (config.get("OPENAI_BASE_URL") or "").rstrip("/")
    if base_url not in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
        raise ValueError("CTBench open Case limits require the official DeepSeek endpoint.")
    # The production httpx client and the SDK default may use different URL classes.
    endpoint = base_url + "/chat/completions"
    token_ceiling = 1_048_576  # Conservative upper bound for the documented 1M Flash context.
    million = Decimal(1_000_000)
    spent = Decimal(0)
    pending = None
    frozen = False
    attempts = 0
    constructor = openai.AsyncOpenAI

    def audit(log, event: str, **fields) -> None:
        log.write(json.dumps({"event": event, **fields}) + "\n")
        log.flush()
        os.fsync(log.fileno())

    with os.fdopen(os.open(directory / "case-cost.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as log:
        audit(log, "configured", ceiling_usd=str(ceiling), model="deepseek-flash",
              input_rate=str(input_rate), output_rate=str(output_rate), token_ceiling=token_ceiling)

        def refuse(request, code: str):
            nonlocal frozen
            frozen = True
            audit(log, "blocked", code=code, spent_usd=str(spent), attempts=attempts)
            raise http.ProtocolError(code, request=request)

        async def before_send(request):
            nonlocal attempts, pending
            if frozen or pending is not None:
                refuse(request, "CTBENCH_COST_ACCOUNTING_UNAVAILABLE")
            if request.method != "POST" or str(request.url) != endpoint:
                refuse(request, "CTBENCH_COST_ENDPOINT_MISMATCH")
            try:
                body = json.loads(request.content)
                output = body["max_tokens"]
                if (body["model"] != "deepseek-flash" or body.get("stream", False)
                        or body.get("n", 1) != 1 or type(output) is not int
                        or not 0 < output <= 384_000):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                refuse(request, "CTBENCH_COST_REQUEST_UNVERIFIED")
            upper = (input_rate * token_ceiling + output_rate * output) / million
            if spent + upper > ceiling:
                refuse(request, "CTBENCH_CASE_COST_LIMIT")
            attempts += 1
            pending = (request, output)
            audit(log, "reserved", attempt=attempts, spent_usd=str(spent), upper_usd=str(upper))

        async def after_receive(response):
            nonlocal pending, spent
            request = response.request
            if pending is None or request is not pending[0]:
                refuse(request, "CTBENCH_COST_RESPONSE_UNCORRELATED")
            await response.aread()
            try:
                body = response.json()
                usage = body["usage"]
                n_in, n_out = usage["prompt_tokens"], usage["completion_tokens"]
                if (not 200 <= response.status_code < 300 or type(n_in) is not int
                        or type(n_out) is not int or not 0 <= n_in <= token_ceiling
                        or not 0 <= n_out <= pending[1]):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                refuse(request, "CTBENCH_COST_USAGE_UNVERIFIED")
            spent += (n_in * input_rate + n_out * output_rate) / million
            audit(log, "settled", attempt=attempts, prompt_tokens=n_in,
                  completion_tokens=n_out, spent_uncached_usd=str(spent))
            pending = None

        def guarded_client(**kwargs):
            client = constructor(**kwargs)
            client._client.event_hooks["request"].append(before_send)
            client._client.event_hooks["response"].append(after_receive)
            return client

        with patch.object(openai, "AsyncOpenAI", guarded_client):
            yield
