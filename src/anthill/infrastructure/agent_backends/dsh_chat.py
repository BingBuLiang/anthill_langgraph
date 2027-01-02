"""Translate DSH's text and tool blocks to DeepSeek Chat Completions and back."""

import json

from anthill.contracts.errors import ContractViolation


def _text(content):
    if isinstance(content, str):
        return content
    if any(block["type"] != "text" for block in content):
        raise ContractViolation("UNSUPPORTED_DSH_CONTENT")
    return "\n".join(block["text"] for block in content)


def chat_request(body):
    messages = []
    if body.get("system"):
        messages.append(dict(role="system", content=_text(body["system"])))
    for message in body["messages"]:
        role, content = message["role"], message["content"]
        if isinstance(content, str):
            messages.append(dict(role=role, content=content))
            continue
        text, calls = [], []
        for block in content:
            if block["type"] == "text":
                text.append(block["text"])
            elif role == "assistant" and block["type"] == "tool_use":
                calls.append(dict(
                    id=block["id"], type="function",
                    function=dict(name=block["name"], arguments=json.dumps(
                        block["input"], ensure_ascii=False,
                    )),
                ))
            elif role == "user" and block["type"] == "tool_result":
                result = _text(block["content"])
                if block.get("is_error"):
                    result = "Tool error: " + result
                messages.append(dict(
                    role="tool", tool_call_id=block["tool_use_id"], content=result,
                ))
            else:
                raise ContractViolation("UNSUPPORTED_DSH_CONTENT")
        if calls:
            messages.append(dict(role=role, content="\n".join(text) or None, tool_calls=calls))
        elif text:
            messages.append(dict(role=role, content="\n".join(text)))

    request = dict(
        model=body["model"], messages=messages, max_tokens=body["max_tokens"],
        stream=True, stream_options=dict(include_usage=True), thinking=body["thinking"],
    )
    if body.get("tools"):
        request["tools"] = [
            dict(type="function", function=dict(
                name=t["name"], description=t.get("description") or "",
                parameters=t["input_schema"],
            )) for t in body["tools"]
        ]
    return request


def messages_stream(data, model, sequence):
    """Buffer interleaved tool fragments before emitting contiguous Messages blocks."""
    text, calls = [], {}
    usage = finish = None
    for line in data.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        if chunk.get("usage") is not None:
            usage = chunk["usage"]
        if not chunk["choices"]:
            continue
        choice, = chunk["choices"]
        if finish is not None or choice.get("index", 0) != 0:
            raise ContractViolation("INVALID_CHAT_CHOICE")
        finish = choice.get("finish_reason")
        delta = choice["delta"] or {}
        if delta.get("content"):
            text.append(delta["content"])
        for part in delta.get("tool_calls") or []:
            index = part["index"]
            if type(index) is not int or index < 0:
                raise ContractViolation("INVALID_TOOL_INDEX")
            call = calls.setdefault(index, dict(id="", name="", arguments=[]))
            function = part.get("function") or {}
            if part.get("id"):
                if call["id"] and call["id"] != part["id"]:
                    raise ContractViolation("DUPLICATE_TOOL_INDEX")
                call["id"] = part["id"]
            call["name"] += function.get("name") or ""
            call["arguments"].append(function.get("arguments") or "")
    else:
        raise ContractViolation("INCOMPLETE_MODEL_RESPONSE")
    if finish not in ("stop", "tool_calls", "length") or sorted(calls) != list(range(len(calls))):
        raise ContractViolation("INCOMPLETE_MODEL_RESPONSE")
    if not usage:
        raise ContractViolation("MISSING_USAGE")

    events = []

    def emit(kind, **fields):
        events.append(f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n")

    emit("message_start", message=dict(
        id=f"msg_{sequence}", type="message", role="assistant", model=model, content=[],
        stop_reason=None, stop_sequence=None,
        usage=dict(input_tokens=usage["prompt_tokens"], output_tokens=0),
    ))
    if text:
        emit("content_block_start", index=0, content_block=dict(type="text", text=""))
        emit("content_block_delta", index=0, delta=dict(type="text_delta", text="".join(text)))
        emit("content_block_stop", index=0)
    for index in sorted(calls):
        call = calls[index]
        i = index + int(bool(text))
        emit("content_block_start", index=i, content_block=dict(
            type="tool_use", id=call["id"], name=call["name"], input={},
        ))
        emit("content_block_delta", index=i, delta=dict(
            type="input_json_delta", partial_json="".join(call["arguments"]),
        ))
        emit("content_block_stop", index=i)
    reason = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}[finish]
    emit("message_delta", delta=dict(stop_reason=reason, stop_sequence=None),
         usage=dict(output_tokens=usage["completion_tokens"]))
    emit("message_stop")
    return "".join(events)
