from __future__ import annotations

from contextlib import aclosing
from urllib.parse import urlencode

from core.provider_contract import ProviderEvent as Event, ProviderEventKind as Kind
from gateway.adapters.builtin.common import (
    DiscoverableAdapter, append_function_fragment, identifier, is_function_call, message, openai_messages,
    selected_tools, text_result, tool_item,
)
from gateway.adapters.contract import AdapterManifest
from gateway.auth import BEARER, NO_AUTH
from gateway.metering import normalize_usage
from gateway.transport import upstream_error


class CohereChat(DiscoverableAdapter):
    manifest = AdapterManifest(
        id="cohere-chat", name="Cohere Chat v2", version="1.0.1", operations=("llm",),
        streaming=True, auth_schemes=(BEARER, NO_AUTH),
        endpoints={"llm": "/v2/chat", "discovery": "/v1/models"},
        body_fields=("model", "messages", "stream", "max_tokens", "temperature", "p", "k",
                     "stop_sequences", "seed", "tools", "tool_choice"),
        usage_semantics="usage.billed_units; input excludes cache",
    )
    discovery_path = "/v1/models"

    def encode(self, request, context, model, stream=False):
        messages = openai_messages(request, context)
        for item in messages:
            content = item.get("content")
            if isinstance(content, list) and all(block["type"] == "text" for block in content):
                item["content"] = "\n".join(block["text"] for block in content)
        body = {"model": model, "messages": messages, "stream": stream}
        for source, target in (
            ("max_output_tokens", "max_tokens"), ("temperature", "temperature"),
            ("top_p", "p"), ("top_k", "k"), ("stop", "stop_sequences"), ("seed", "seed"),
        ):
            value = getattr(request.generation, source)
            if value is not None:
                body[target] = value
        if request.tools:
            tools = selected_tools(request)
            mode = request.tool_choice.mode
            if mode == "named":
                # Cohere accepts REQUIRED/NONE, not an OpenAI named-tool object.
                tools = [tool for tool in tools if tool.name == request.tool_choice.name]
            body["tools"] = [{"type": "function", "function": {
                "name": tool.name, "description": tool.description, "parameters": tool.parameters,
            }} for tool in tools]
            if mode == "none":
                body["tool_choice"] = "NONE"
            elif mode in {"required", "named"} or (
                mode == "allowed" and request.tool_choice.allowed_mode == "required"
            ):
                body["tool_choice"] = "REQUIRED"
        return body

    @staticmethod
    def usage(raw):
        raw = raw or {}
        # TODO(verify): confirm the HTTP/SDK usage envelope with real responses.
        source = (raw.get("billed_units") or (raw.get("meta") or {}).get("billed_units")
                  or (raw.get("usage") or {}).get("billed_units") or {})
        billed = dict(source)
        # The official schema uses numbers; integral floats are exact token counts.
        for field in ("input_tokens", "output_tokens"):
            value = billed.get(field)
            if isinstance(value, float) and value.is_integer():
                billed[field] = int(value)
        return normalize_usage(
            billed, input_field="input_tokens", output_field="output_tokens", input_includes_cache=False,
        )

    @classmethod
    def result(cls, raw, *, msg_id=None, reasoning_id=None, calls=None):
        content = raw["message"]
        blocks = content.get("content") or []
        text = "".join(block.get("text", "") for block in blocks if block["type"] == "text")
        thinking = "".join(block.get("thinking", "") for block in blocks if block["type"] == "thinking")
        output = []
        if thinking:
            output.append({"type": "reasoning", "id": reasoning_id or identifier("rs"), "content": thinking})
        if calls is None:
            calls, seen = [], set()
            for call in content.get("tool_calls") or []:
                if not is_function_call(call) or not isinstance(call.get("function"), dict):
                    raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
                function = call["function"]
                calls.append(tool_item(function.get("name"), function.get("arguments"), call.get("id"), seen=seen))
        if text:
            output.append(message(
                text, item_id=msg_id,
                phase="commentary" if calls or raw.get("finish_reason") == "TOOL_CALL" else "final_answer",
            ))
        output.extend(calls)
        reason = raw.get("finish_reason")
        incomplete = None
        if reason == "MAX_TOKENS":
            incomplete = "output_truncated"
        elif reason in {"ERROR", "ERROR_TOXIC"}:
            incomplete = "content_filtered"
        elif reason == "TOOL_CALL" and not calls:
            incomplete = "missing_tool_call"
        elif reason not in {"COMPLETE", "STOP_SEQUENCE", "TOOL_CALL"}:
            incomplete = "upstream_stopped"
        return text_result(output, cls.usage(raw), raw.get("id"), incomplete_reason=incomplete)

    async def execute(self, request, context, model, upstream, headers):
        raw = await self.transport.json(upstream, "/v2/chat", headers, body=self.encode(request, context, model))
        if not isinstance(raw.get("message"), dict) or not raw.get("finish_reason"):
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
        return self.result(raw)

    async def stream(self, request, context, model, upstream, headers):
        msg_id, reasoning_id = identifier("msg"), identifier("rs")
        provider_id, text, thinking = None, "", ""
        calls, items, seen = {}, {}, set()
        async with aclosing(self.transport.events(
            upstream, "/v2/chat", headers, self.encode(request, context, model, True),
        )) as events:
            async for event in events:
                kind = event.get("type")
                delta = event.get("delta") or {}
                if kind == "message-start":
                    provider_id = event.get("id")
                elif kind == "content-delta":
                    content = delta["message"]["content"]
                    if content.get("text"):
                        text += content["text"]
                        yield Event(Kind.TEXT_DELTA, item_id=msg_id, content_index=0, delta=content["text"],
                                    provider_response_id=provider_id, item={"phase": "commentary"} if calls else None)
                    if content.get("thinking"):
                        thinking += content["thinking"]
                        yield Event(Kind.REASONING_CONTENT_DELTA, item_id=reasoning_id, delta=content["thinking"])
                elif kind in {"tool-call-start", "tool-call-delta"}:
                    index = event.get("index")
                    if (type(index) is not int or index in items
                            or (index in calls) != (kind == "tool-call-delta")):
                        raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
                    fragment = append_function_fragment(calls, index, delta["message"]["tool_calls"])
                    if fragment is not None:
                        yield fragment
                elif kind == "tool-call-end":
                    index = event.get("index")
                    if type(index) is not int or index not in calls or index in items:
                        raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
                    call = calls[index]
                    function = call["function"]
                    items[index] = tool_item(function["name"], function["arguments"], call["id"],
                                             item_id=call["_item_id"], seen=seen)
                elif kind == "message-end":
                    if not delta.get("finish_reason") or len(items) != len(calls):
                        raise upstream_error(code="UPSTREAM_TRUNCATED_STREAM")
                    result = self.result({
                        "id": provider_id, "message": {"content": [
                            {"type": "text", "text": text}, {"type": "thinking", "thinking": thinking},
                        ]}, "finish_reason": delta["finish_reason"], "usage": delta.get("usage"),
                        "meta": delta.get("meta") or event.get("meta"),
                    }, msg_id=msg_id, reasoning_id=reasoning_id, calls=[items[i] for i in sorted(items)])
                    if result.status == "requires_action":
                        for item in items.values():
                            yield Event(Kind.TOOL_COMPLETED, item_id=item["id"], item=item,
                                        call_id=item["call_id"], name=item["name"])
                    yield Event(Kind.USAGE, usage=result.usage)
                    yield Event(Kind.INCOMPLETE if result.status == "incomplete" else Kind.COMPLETED, result=result)
                    return
                elif kind == "error":
                    raise upstream_error(code="UPSTREAM_STREAM_ERROR")
        raise upstream_error(code="UPSTREAM_TRUNCATED_STREAM")

    async def discover(self, upstream, headers):
        models, page_token = set(), None
        while True:
            params = {"endpoint": "chat", "page_size": 1000}
            if page_token:
                params["page_token"] = page_token
            raw = await self.transport.json(
                upstream, self.discovery_path + "?" + urlencode(params), headers, method="GET",
            )
            if not isinstance(raw.get("models"), list):
                raise ValueError("Cohere 模型发现响应中没有 models 数组；请手动填写模型")
            models.update(item["name"] for item in raw["models"]
                          if isinstance(item, dict) and isinstance(item.get("name"), str))
            page_token = raw.get("next_page_token")
            if not page_token:
                return sorted(models)
