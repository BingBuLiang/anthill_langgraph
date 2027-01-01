"""Local Messages API streaming responses. No upstream transport."""

import json


def completion(n, action, tokens):
    def event(kind, **fields):
        return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n"

    yield event(
        "message_start",
        message=dict(
            id=f"msg_{n}",
            type="message",
            role="assistant",
            model="deepseek-v4-flash",
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage=dict(input_tokens=tokens, output_tokens=0),
        ),
    )
    if isinstance(action, str):
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=action)
        reason = "end_turn"
    else:
        name, args = action
        block = dict(type="tool_use", name=name, id=f"tool_{n}", input={})
        delta = dict(type="input_json_delta", partial_json=json.dumps(args))
        reason = "tool_use"
    yield event("content_block_start", index=0, content_block=block)
    yield event("content_block_delta", index=0, delta=delta)
    yield event("content_block_stop", index=0)
    yield event(
        "message_delta",
        delta=dict(stop_reason=reason, stop_sequence=None),
        usage=dict(output_tokens=20),
    )
    yield event("message_stop")
