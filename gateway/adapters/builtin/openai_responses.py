from __future__ import annotations

from core.provider_contract import ProviderEvent as Event, ProviderEventKind as Kind
from gateway.adapters.builtin.common import (
    DiscoverableAdapter, identifier, message, openai_messages, selected_tools, text_result,
    tool_choice, tool_delta, tool_item,
)
from gateway.adapters.contract import AdapterManifest
from gateway.metering import normalize_usage
from gateway.transport import upstream_error


class OpenAIResponses(DiscoverableAdapter):
    default_reasoning_effort_map = {effort: effort for effort in ("minimal", "low", "medium", "high", "xhigh", "max")}
    reasoning_styles = ("effort", "thinking_adaptive", "thinking_between_tools")
    manifest = AdapterManifest(
        id="openai-responses", name="OpenAI Responses", operations=("llm",), streaming=True,
        usage_semantics="input includes cache; output includes reasoning",
        endpoints={"llm": "/responses", "discovery": "/models"},
        version="1.2.1", media={"input": ("text", "image", "file")}, structured_output=True,
        reasoning_returns=("none", "summary", "auto"),
        reasoning_levels=tuple(default_reasoning_effort_map),
        body_fields=("model", "input", "stream", "store", "max_output_tokens", "temperature", "top_p",
                     "tools", "tool_choice", "parallel_tool_calls", "text", "reasoning", "thinking"),
        config_schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "reasoning_effort_map": {"type": "object", "additionalProperties": {"type": "string"}},
                "reasoning_style": {"enum": list(reasoning_styles)},
                "assistant_text_part": {"enum": ["output_text", "input_text"]},
            },
        },
    )

    @classmethod
    def reasoning_efforts(cls, upstream):
        return upstream.profile.get("reasoning_effort_map", cls.default_reasoning_effort_map)

    def encode(self, request, context, model, upstream, stream=False):
        body = {"model": model, "input": openai_messages(
                    request, context, responses=True, media_inputs=True,
                    assistant_text_part=upstream.profile.get("assistant_text_part", "output_text")),
                "stream": stream, "store": False}
        for name in ("max_output_tokens", "temperature", "top_p"):
            value = getattr(request.generation, name)
            if value is not None:
                body[name] = value
        if request.tools:
            body["tools"] = [{"type": "function", "name": t.name, "description": t.description,
                              "parameters": t.parameters, "strict": t.strict} for t in selected_tools(request)]
            body["tool_choice"] = tool_choice(request, responses=True)
            body["parallel_tool_calls"] = request.parallel_tool_calls
        if request.structured_output:
            config = request.structured_output
            body["text"] = {"format": {"type": config.type}}
            if config.type == "json_schema":
                body["text"]["format"].update(name=config.schema_name, schema=config.schema_, strict=config.strict)
        if request.reasoning and request.reasoning.enabled:
            effort = self.reasoning_efforts(upstream)[request.reasoning.effort]
            style = upstream.profile.get("reasoning_style", "effort")
            if style == "effort":
                body["reasoning"] = {"effort": effort}
            else:
                body["thinking"] = {
                    "type": "adaptive" if style == "thinking_adaptive" else "between_tools",
                    "effort": effort,
                }
            if request.reasoning.return_mode in {"summary", "auto"}:
                body.setdefault("reasoning", {})["summary"] = "auto"
        return body

    @staticmethod
    def result(raw, ids=None):
        ids = ids or {}
        output, seen = [], set()
        incomplete = None
        if raw.get("status") == "incomplete":
            reason = (raw.get("incomplete_details") or {}).get("reason")
            incomplete = {"max_output_tokens": "output_truncated", "content_filter": "content_filtered"}.get(
                reason, "upstream_stopped",
            )
        default_phase = "commentary" if any(
            item["type"] == "function_call" for item in raw.get("output", [])
        ) else "final_answer"
        for item in raw.get("output", []):
            item_id = ids.get(item.get("id"))
            if item["type"] == "message":
                text = "".join(c["text"] for c in item.get("content", []) if c["type"] == "output_text")
                refusal = next((c["refusal"] for c in item.get("content", []) if c["type"] == "refusal"), None)
                phase = item.get("phase") or default_phase
                if text:
                    output.append(message(text, item_id=item_id, phase=phase))
                    if refusal:
                        output[-1]["refusal"] = refusal
                elif refusal:
                    output.append({"type": "message", "id": item_id or identifier("msg"), "role": "assistant",
                                   "phase": phase, "refusal": refusal})
            elif item["type"] == "function_call":
                if incomplete is not None:
                    continue
                if item.get("status", "completed") != "completed":
                    incomplete = "upstream_stopped"
                    continue
                output.append(tool_item(item.get("name"), item.get("arguments"), item.get("call_id"),
                                        item_id=item_id, seen=seen))
            elif item["type"] == "reasoning":
                summary = "\n".join(s["text"] for s in item.get("summary", []) if s.get("text"))
                if summary:
                    output.append({"type": "reasoning", "id": item_id or identifier("rs"), "summary": summary})
        usage = normalize_usage(raw.get("usage"), input_field="input_tokens", output_field="output_tokens",
                                cache_field="input_tokens_details.cached_tokens", reasoning_field="output_tokens_details.reasoning_tokens")
        return text_result(output, usage, raw.get("id"), incomplete_reason=incomplete)

    async def execute(self, request, context, model, upstream, headers):
        raw = await self.transport.json(upstream, "/responses", headers, body=self.encode(request, context, model, upstream))
        if raw.get("status") not in {"completed", "incomplete"}:
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
        return self.result(raw)

    async def stream(self, request, context, model, upstream, headers):
        ids, items, result = {}, {}, None
        deferred, emitted = set(), {}
        async for event in self.transport.events(upstream, "/responses", headers, self.encode(request, context, model, upstream, True)):
            kind = event.get("type")
            if result is not None:
                raise upstream_error(code="UPSTREAM_TERMINAL_MISMATCH", retryable=False)
            raw_id = event.get("item_id")
            if kind in {"response.output_item.added", "response.output_item.done"}:
                item = event["item"]
                raw_id = item["id"]
                items[raw_id] = item
                ids.setdefault(raw_id, identifier({
                    "function_call": "call", "reasoning": "rs",
                }.get(item["type"], "msg")))
                if kind == "response.output_item.added" and item["type"] == "function_call":
                    if item.get("call_id") in (None, "") or item.get("name") in (None, ""):
                        # The terminal snapshot can supply the identity and complete arguments.
                        deferred.add(ids[raw_id])
                    elif item.get("arguments"):
                        fragment = tool_delta(ids[raw_id], item["name"], item["call_id"], item["arguments"])
                        emitted[fragment.item_id] = (fragment.call_id, fragment.name)
                        yield fragment
            elif kind == "response.output_text.delta":
                item_id = ids.setdefault(raw_id, identifier("msg"))
                phase = items.get(raw_id, {}).get("phase")
                yield Event(Kind.TEXT_DELTA, item_id=item_id, content_index=0, delta=event["delta"],
                            item={"phase": phase} if phase else None)
            elif kind == "response.function_call_arguments.delta":
                item = items.get(raw_id)
                if not item or item.get("type") != "function_call":
                    raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
                if ids[raw_id] not in deferred:
                    fragment = tool_delta(ids[raw_id], item.get("name"), item.get("call_id"), event["delta"])
                    emitted[fragment.item_id] = (fragment.call_id, fragment.name)
                    yield fragment
            elif kind == "response.refusal.delta":
                item_id = ids.setdefault(raw_id, identifier("msg"))
                phase = items.get(raw_id, {}).get("phase")
                yield Event(Kind.REFUSAL_DELTA, item_id=item_id, delta=event["delta"],
                            item={"phase": phase} if phase else None)
            elif kind == "response.refusal.done":
                yield Event(Kind.REFUSAL_DONE, item_id=ids.setdefault(raw_id, identifier("msg")), text=event["refusal"])
            elif kind == "response.reasoning_summary_text.delta":
                item_id = ids.setdefault(raw_id, identifier("rs"))
                yield Event(Kind.REASONING_SUMMARY_DELTA, item_id=item_id, delta=event["delta"])
            elif kind in {"response.completed", "response.incomplete"}:
                status = kind.removeprefix("response.")
                raw = event.get("response")
                if not isinstance(raw, dict) or raw.get("status", status) != status:
                    raise upstream_error(code="UPSTREAM_TERMINAL_MISMATCH", retryable=False)
                result = self.result({**raw, "status": status}, ids)
            elif kind in {"error", "response.failed"}:
                raise upstream_error(code="UPSTREAM_STREAM_ERROR")
        if result is None:
            raise upstream_error(code="UPSTREAM_TRUNCATED_STREAM")
        calls = {item["id"]: item for item in result.output if item["type"] == "tool_call"}
        if result.status != "incomplete" and (deferred | emitted.keys()) - calls.keys():
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
        for item in calls.values():
            identity = emitted.get(item["id"])
            if identity is not None and identity != (item["call_id"], item["name"]):
                raise upstream_error(code="UPSTREAM_INVALID_RESPONSE", retryable=False)
            if item["id"] in deferred and item["arguments_raw"]:
                yield Event(Kind.TOOL_ARGUMENTS_DELTA, item_id=item["id"], call_id=item["call_id"],
                            name=item["name"], delta=item["arguments_raw"])
        if result.status == "requires_action":
            for item in calls.values():
                yield Event(Kind.TOOL_COMPLETED, item_id=item["id"], call_id=item["call_id"], name=item["name"], item=item)
        yield Event(Kind.USAGE, usage=result.usage)
        yield Event(Kind.INCOMPLETE if result.status == "incomplete" else Kind.COMPLETED, result=result)
