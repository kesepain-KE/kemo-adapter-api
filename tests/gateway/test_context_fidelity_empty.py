"""Empty/absent/null native reasoning are distinct under the DeepSeek profile."""
from dataclasses import replace

import asyncio
import json

import httpx
import pytest

from core.provider_contract import ProviderEventKind as Kind, ProviderException
from gateway.adapters.builtin import deepseek_replay
from gateway.adapters.builtin.openai_chat import OpenAIChat
from gateway.adapters.builtin.common import tool_call_id
from gateway.runtime import freeze
from gateway.transport import Transport
from tests.support.chat_adapters import CONTEXT, TOOL, UPSTREAM, chat_request, chat_response, invoke, sse


KEY = deepseek_replay.KEY
SCOPE = "test-empty-reasoning-scope"
UPSTREAM = replace(UPSTREAM, profile=freeze({"thinking_mode": True, "native_replay": True}))
CONTEXT = replace(CONTEXT, native_replay_scope=SCOPE)
NATIVE_CALL = {"id": "native_empty_A", "type": "function",
               "function": {"name": "lookup", "arguments": '{ "city": "A" }'}}
USER = chat_request().input[0].model_dump(mode="json")
CALL_ID = tool_call_id(NATIVE_CALL["id"])
CALL = {"type": "tool_call", "id": "call_A", "call_id": CALL_ID, "name": "lookup",
        "arguments": {"city": "A"}, "arguments_raw": NATIVE_CALL["function"]["arguments"]}
TOOL_RESULT = {"type": "tool_result", "id": "result_A", "call_id": CALL_ID, "name": "lookup",
               "content": [{"type": "text", "text": "A verified"}]}


def request_for(envelope=None, items=None):
    envelope = {"version": 1, "turns": []} if envelope is None else envelope
    return chat_request(reasoning={"enabled": True, "effort": "high"}, tools=[TOOL],
                        input=[USER] if items is None else [USER, *items], extensions={KEY: envelope})


def response_for(stream, choice, finish_reason):
    if stream:
        choice = dict(choice)
        if "tool_calls" in choice:
            choice["tool_calls"] = [dict(tool, index=i) for i, tool in enumerate(choice["tool_calls"])]
        return sse({"choices": [{"index": 0, "delta": choice, "finish_reason": None}]},
                   {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
    return httpx.Response(200, json=chat_response(
        choices=[{"index": 0, "message": choice, "finish_reason": finish_reason}],
    ))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("with_message", [False, True])
def test_explicit_empty_reasoning_replays_without_fake_item(stream, with_message):
    assistant = {"reasoning_content": "", "tool_calls": [NATIVE_CALL]}
    if with_message:
        assistant["content"] = "Checking"
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return response_for(stream, assistant, "tool_calls")
        assert body["messages"][-2] == {
            "role": "assistant", "content": assistant.get("content"),
            "reasoning_content": "", "tool_calls": [NATIVE_CALL],
        }
        assert body["messages"][-1] == {
            "role": "tool", "tool_call_id": "native_empty_A", "content": "A verified",
        }
        return response_for(stream, {"content": "A complete"}, "stop")

    async def run():
        transport = Transport(http_transport=httpx.MockTransport(handler))
        adapter = OpenAIChat(transport)

        async def call(req):
            args = (req, CONTEXT, "remote", UPSTREAM, {})
            if stream:
                return [event async for event in adapter.stream(*args)][-1].result
            return await adapter.execute(*args)

        try:
            first = await call(request_for())
            assert first.status == "requires_action"
            assert not any(item["type"] == "reasoning" for item in first.output)
            envelope = first.extensions[KEY]
            turn = envelope["turns"][0]
            assert turn["reasoning_empty"] is True and "reasoning_item_id" not in turn
            assert ("message_item_id" in turn) == with_message
            second = await call(request_for(envelope, [*first.output, TOOL_RESULT]))
            assert second.status == "completed"
            assert second.extensions[KEY]["turns"] == []
        finally:
            await transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("choice", [{}, {"reasoning_content": None}, {"reasoning": "alias only"}])
def test_null_or_missing_reasoning_does_not_dispatch(stream, choice):
    async def run():
        transport = Transport(http_transport=httpx.MockTransport(
            lambda _: response_for(stream, {**choice, "tool_calls": [NATIVE_CALL]}, "tool_calls")))
        adapter = OpenAIChat(transport)
        args = (request_for(), CONTEXT, "remote", UPSTREAM, {})
        try:
            with pytest.raises(ProviderException) as exc:
                if stream:
                    async for event in adapter.stream(*args):
                        assert event.kind != Kind.TOOL_COMPLETED
                else:
                    await adapter.execute(*args)
            assert exc.value.error.details["reason"] == "NATIVE_REPLAY_REASONING_MISSING"
        finally:
            await transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_missing_native_call_id_never_becomes_a_replay_mapping(stream):
    message = {"reasoning_content": "", "tool_calls": [dict(NATIVE_CALL, id="", type="")]}
    response = invoke(OpenAIChat, lambda _: response_for(stream, message, "tool_calls"), request_for(),
                      context=CONTEXT, upstream=UPSTREAM, stream=stream)
    if stream:
        assert not any(event.kind in {Kind.TOOL_ARGUMENTS_DELTA, Kind.TOOL_COMPLETED} for event in response)
        response = response[-1].result
    assert response.status == "incomplete" and KEY not in response.extensions
    assert not any(item["type"] == "tool_call" for item in response.output)


@pytest.mark.parametrize("turns", [
    [{"reasoning_empty": True, "reasoning_item_id": "rs_fake", "tool_ids": {CALL_ID: "native_empty_A"}}],
    [{"reasoning_empty": False, "tool_ids": {CALL_ID: "native_empty_A"}}],
    [{"tool_ids": {CALL_ID: "native_empty_A"}}],
    [{"reasoning_empty": True, "tool_ids": {}}],
    [{"reasoning_empty": True, "tool_ids": {"callid_wrong": "native_empty_A"}}],
    [{"reasoning_empty": True, "tool_ids": {CALL_ID: "native_empty_A"}},
     {"reasoning_empty": True, "tool_ids": {CALL_ID: "native_empty_A"}}],
    [{"reasoning_empty": True, "message_item_id": "msg_wrong", "tool_ids": {CALL_ID: "native_empty_A"}}],
])
def test_malformed_empty_replay_is_rejected_before_transport(turns):
    request = request_for({"version": 1, "scope": SCOPE, "turns": turns}, [CALL, TOOL_RESULT])
    adapter = OpenAIChat(None)
    with pytest.raises(ProviderException):
        adapter.encode(request, CONTEXT, "remote", UPSTREAM)


def test_gateway_replay_survives_same_vault_restart_but_rejects_catalog_change(tmp_path, monkeypatch):
    from tests.support.gateway import add_upstream, instance, key, mutate, register

    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return response_for(False, {"reasoning_content": "", "tool_calls": [NATIVE_CALL]}, "tool_calls") \
            if len(bodies) == 1 else response_for(False, {"content": "A verified"}, "stop")

    def send(client, token, request_id, request):
        value = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        value.update(model="stable", request_id=request_id)
        return client.post("/model/responses", headers={
            "Authorization": f"Bearer {token}", "X-Kemo-Protocol-Version": "2.0",
            "Idempotency-Key": request_id,
        }, json=value)

    with instance(tmp_path, monkeypatch, handler) as (client, _):
        add_upstream(client)
        assert mutate(client, "/upstreams/local", {
            "profile": {"native_replay": True, "thinking_mode": True},
        }, method="PATCH").status_code == 200
        register(client, capabilities={
            "streaming": True, "tools": {"function_calling": True, "parallel_calls": True},
            "reasoning": {"supported": True, "efforts": ["high"], "returns": ["none", "content", "auto"]},
            "extensions": {KEY: {"version": 1}},
        })
        token = key(client)["token"]
        caps = client.get("/model/capabilities?model=stable", headers={
            "Authorization": f"Bearer {token}", "X-Kemo-Protocol-Version": "2.0",
        }).json()
        marker = caps["extensions"]["tool_reasoning_replay"]
        assert marker.startswith("reasoning_content:")
        first = send(client, token, "req_before_restart", request_for()).json()
        assert first.get("status") == "requires_action", first

    # New RuntimeRegistry/Router, same persistent catalog, user key and master key.
    envelope = first["extensions"][KEY]
    replay = request_for(envelope, [*first["output"], TOOL_RESULT])
    with instance(tmp_path, monkeypatch, handler) as (client, _):
        second = send(client, token, "req_after_restart", replay).json()
        assert second["status"] == "completed", second
        assert bodies[-1]["messages"][-2]["reasoning_content"] == ""
        assert mutate(client, "/upstreams/local", {"timeout": 17}, method="PATCH").status_code == 200
        mismatch = send(client, token, "req_after_catalog_change", replay).json()
        assert mismatch["status"] == "failed", mismatch
        assert mismatch["error"]["details"]["reason"] == "NATIVE_REPLAY_SCOPE_MISMATCH", mismatch
        ordinary = chat_request(input=[USER], reasoning={"enabled": True, "effort": "high"},
                                extensions={"tool_reasoning_replay": marker})
        stale = send(client, token, "req_stale_profile", ordinary).json()
        assert stale["status"] == "failed", stale
        assert len(bodies) == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_ordinary_tool_reasoning_only_with_thinking_profile(enabled):
    items = [USER, {"type": "reasoning", "id": "rs_check", "content": "lookup first"},
             {"type": "message", "role": "assistant", "id": "msg_check",
              "content": [{"type": "text", "text": "checking"}]}, CALL, TOOL_RESULT]
    request = chat_request(input=items, tools=[TOOL], reasoning={"enabled": True, "effort": "high"})
    upstream = replace(UPSTREAM, profile=freeze({"thinking_mode": enabled}))
    messages = OpenAIChat(None).encode(request, CONTEXT, "remote", upstream)["messages"]
    assert messages[-1]["tool_call_id"] == messages[-2]["tool_calls"][0]["id"]
    if enabled:
        assert messages[-2]["reasoning_content"] == "lookup first"
        assert messages[-2]["content"][0]["text"] == "checking"
    else:
        assert "lookup first" not in str(messages)


def test_thinking_alone_is_not_an_answer():
    from gateway.adapters.builtin.anthropic import Anthropic
    from gateway.adapters.builtin.cohere_chat import CohereChat
    blocks = [{"type": "thinking", "thinking": "checking"}, {"type": "text", "text": "  "}]
    for result in (Anthropic.result({"content": blocks, "stop_reason": "end_turn"}),
                   CohereChat.result({"message": {"content": blocks}, "finish_reason": "COMPLETE"})):
        assert result.status == "incomplete"
        assert result.incomplete_details == {"reason": "empty_output"}
