"""Reusable offline transport fixtures for Chat adapter contract tests."""
import asyncio
import json

import httpx

from core.models import KemoRequest
from core.provider_contract import RequestContext
from gateway.runtime import RuntimeUpstream, freeze
from gateway.transport import Transport


CONTEXT = RequestContext("tenant", "subject", "req_test", "resp_test", "trace_test", "gateway system")
UPSTREAM = RuntimeUpstream(
    "offline", "openai-chat", "https://provider.invalid", 10, True, False,
    "none", freeze({}), freeze({}), (), "{}",
)
TOOL = {"name": "lookup", "description": "Look up a city", "parameters": {
    "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"],
}}


def chat_request(**overrides):
    return KemoRequest.model_validate({
        "protocol_version": "2.0", "request_id": "req_test", "model": "public", "stream": False,
        "input": [{"type": "message", "id": "msg_user", "role": "user",
                   "content": [{"type": "text", "text": "hello"}]}],
        **overrides,
    })


def chat_response(**extra):
    return {
        "id": "remote", "choices": [{
            "index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop",
        }], "usage": {"prompt_tokens": 10, "completion_tokens": 5}, **extra,
    }


def sse(*frames):
    return httpx.Response(
        200, text="".join("data: " + json.dumps(frame) + "\n\n" for frame in frames),
        headers={"content-type": "text/event-stream"},
    )


def invoke(adapter_type, handler, request=None, *, upstream=UPSTREAM, stream=False, context=CONTEXT):
    async def run():
        transport = Transport(http_transport=httpx.MockTransport(handler))
        try:
            adapter = adapter_type(transport)
            arguments = (request or chat_request(), context, "remote-model", upstream, {})
            if stream:
                return [event async for event in adapter.stream(*arguments)]
            return await adapter.execute(*arguments)
        finally:
            await transport.close()
    return asyncio.run(run())
