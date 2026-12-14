"""Three-request synthetic upstream; checks the adapter, not Agent orchestration."""
from dataclasses import replace
import json

import httpx
import pytest

from gateway.adapters.builtin.openai_chat import OpenAIChat
from gateway.runtime import freeze
from tests.gateway.test_builtin_adapters import CONTEXT, TOOL, UPSTREAM, chat_request, invoke, sse

KEY = "kemo_context_fidelity"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("final_reasoning", [False, True])
def test_three_request_gateway_native_task_verifier(monkeypatch, stream, final_reasoning):
    # Existing common harness uses an offline synthetic deployment.
    import tests.gateway.test_builtin_adapters as hooks
    scope = "synthetic-route-credential-scope"
    monkeypatch.setattr(hooks, "CONTEXT", replace(CONTEXT, native_replay_scope=scope))
    upstream = replace(UPSTREAM, profile=freeze({"thinking_mode": True, "native_replay": True}))
    history = [{"type": "message", "id": "msg_ask", "role": "user",
                "content": [{"type": "text", "text": "Complete A and B independently"}]}]
    turns = []
    executed = []
    payloads = ['{ "city": "A" }', '{ "city": "B" }']

    for attempt in range(3):
        def handler(request):
            body = json.loads(request.content)
            messages = body["messages"]
            for index in range(attempt):
                label = "AB"[index]
                call_id = f"call_NATIVE_{label}"
                assistant = next(m for m in messages if any(
                    t["id"] == call_id for t in m.get("tool_calls", [])))
                assert assistant["reasoning_content"] == f"SYNTHETIC_{label}"
                assert assistant["tool_calls"][0]["function"]["arguments"] == payloads[index]
                assert any(m["role"] == "tool" and m["tool_call_id"] == call_id
                           and m["content"] == f"verified:{label}" for m in messages)
            if attempt < 2:
                label = "AB"[attempt]
                content = {"reasoning_content": f"SYNTHETIC_{label}", "tool_calls": [{
                    "id": f"call_NATIVE_{label}", "index": 0, "type": "function",
                    "function": {"name": "lookup", "arguments": payloads[attempt]},
                }]}
                finish = "tool_calls"
            else:
                content = {"content": "Both steps are done."}
                if final_reasoning:
                    content["reasoning_content"] = "SYNTHETIC_FINAL"
                finish = "stop"
            if stream:
                return sse({"id": f"remote-{attempt}", "choices": [{
                    "index": 0, "delta": content, "finish_reason": finish,
                }]})
            return httpx.Response(200, json={"id": f"remote-{attempt}", "choices": [{
                "index": 0, "message": content, "finish_reason": finish,
            }]})

        envelope = {"version": 1, "turns": turns}
        if turns:
            envelope["scope"] = scope
        response = invoke(OpenAIChat, handler, chat_request(
            input=history, tools=[TOOL], reasoning={"enabled": True, "effort": "high"},
            stream=stream, extensions={KEY: envelope},
        ), upstream=upstream, stream=stream)
        result = response[-1].result if stream else response
        assert result.extensions[KEY]["scope"] == scope
        if attempt == 2:
            assert result.status == "completed"
            assert bool(result.extensions[KEY]["turns"]) == final_reasoning
            assert executed == ["A", "B"]  # independent fixture, not a model self-report
            break
        assert result.status == "requires_action"
        # Output identities are request-local; keep historical identities unique
        # before building the next canonical input. Keep native IDs unmodified.
        mapping = {item["id"]: f'{item["id"]}_{attempt}' for item in result.output}
        turn = result.extensions[KEY]["turns"][0].copy()
        turn["reasoning_item_id"] = mapping[turn["reasoning_item_id"]]
        if "message_item_id" in turn:
            turn["message_item_id"] = mapping[turn["message_item_id"]]
        turns.append(turn)
        history.extend({**item, "id": mapping[item["id"]]} for item in result.output)
        call = next(item for item in result.output if item["type"] == "tool_call")
        executed.append(call["arguments"]["city"])
        history.append({"type": "tool_result", "id": f"result_{attempt}", "call_id": call["call_id"],
                        "name": "lookup", "content": [{"type": "text",
                                                      "text": f"verified:{executed[-1]}"}]})
