from __future__ import annotations

from contextlib import aclosing
from dataclasses import replace
import logging

from core.models import Usage
from core.provider_contract import (
    ProviderBatchResult, ProviderChoiceResult, ProviderEvent as Event,
    ProviderEventKind as Kind, ProviderException, ProviderResult,
)
from gateway.adapters.builtin import deepseek_replay
from gateway.adapters.builtin.common import (
    DiscoverableAdapter, append_function_fragment, has_answer, identifier, is_function_call, message, openai_messages,
    selected_tools, tool_choice, tool_item,
)
from gateway.adapters.contract import AdapterManifest
from gateway.metering import normalize_usage
from gateway.transport import upstream_error


logger = logging.getLogger(__name__)
_TOKEN_FIELD_ERROR_HINTS = ("unknown", "unrecognized", "unsupported", "not supported", "not permitted", "not allowed")


def _read_reasoning(content, *, native):
    for field in ("reasoning_content", "reasoning", "content", "refusal"):
        if content.get(field) is not None and not isinstance(content[field], str):
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
    # An explicit empty string is authoritative. Native replay needs the original field.
    value = content.get("reasoning_content")
    return value if native or value is not None else content.get("reasoning")


class OpenAIChat(DiscoverableAdapter):
    default_reasoning_effort_map = {effort: effort for effort in ("minimal", "low", "medium", "high", "xhigh", "max")}
    endpoint = "/chat/completions"
    manifest = AdapterManifest(
        id="openai-chat", name="OpenAI Chat Completions", operations=("llm",), version="1.1.1",
        streaming=True, usage_semantics="prompt includes cache; completion includes reasoning",
        endpoints={"llm": "/chat/completions", "discovery": "/models"},
        media={"input": ("text", "image", "audio", "video", "file")},
        multiple_choices=True, structured_output=True,
        reasoning_returns=("none", "content", "auto"),
        reasoning_levels=tuple(default_reasoning_effort_map),
        config_schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "reasoning_effort_map": {"type": "object", "additionalProperties": {"type": "string"}},
                "thinking_mode": {"type": "boolean"},
                "native_replay": {"type": "boolean"},
                "max_tokens_field": {"enum": ["max_tokens", "max_completion_tokens"]},
            },
        },
    )

    @classmethod
    def reasoning_efforts(cls, upstream):
        return upstream.profile.get("reasoning_effort_map", cls.default_reasoning_effort_map)

    async def describe_model(self, upstream, model, headers):
        value = await self.transport.json(upstream, self.manifest.endpoints["discovery"], headers, method="GET")
        raw = next((item for item in value.get("data", [])
                    if isinstance(item, dict) and item.get("id") == model), {})
        top = raw.get("top_provider") or {}
        limits = {"context_window": raw.get("context_length", raw.get("context_window")),
                  "max_input_tokens": raw.get("max_input_tokens"),
                  "max_output_tokens": raw.get("max_output_tokens", top.get("max_completion_tokens"))}
        effort = raw.get("effort")
        levels = effort.get("supported_levels", []) if isinstance(effort, dict) else []
        return {
            "limits": {key: value for key, value in limits.items()
                       if isinstance(value, int) and not isinstance(value, bool) and value > 0},
            "reasoning_efforts": [effort for effort, value in self.reasoning_efforts(upstream).items()
                                  if value in levels],
        }

    def encode(self, request, context, model, upstream, stream=False):
        envelope = deepseek_replay.active_envelope(request, context, upstream)
        options = {
            "media_inputs": bool(set(self.manifest.media.input) - {"text", "image"}),
            "chat_video_input": "video" in self.manifest.media.input,
        }
        messages = (deepseek_replay.messages(request, context, envelope, **options)
                    if envelope is not None else openai_messages(
                        request, context, **options, replay_reasoning=bool(
                            upstream.profile.get("thinking_mode") and request.reasoning and request.reasoning.enabled
                        )))
        body = {"model": model, "messages": messages, "stream": stream}
        for name in ("temperature", "top_p", "stop", "seed", "presence_penalty", "frequency_penalty", "logit_bias"):
            value = getattr(request.generation, name)
            if value is not None:
                body[name] = value
        if request.generation.n > 1:
            body["n"] = request.generation.n
        if request.generation.max_output_tokens:
            body[upstream.profile.get("max_tokens_field", "max_tokens")] = request.generation.max_output_tokens
        if request.tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters, "strict": t.strict,
            }} for t in selected_tools(request)]
            body["tool_choice"] = tool_choice(request)
            body["parallel_tool_calls"] = request.parallel_tool_calls
        if request.structured_output:
            structured = request.structured_output
            body["response_format"] = {"type": structured.type}
            if structured.type == "json_schema":
                body["response_format"]["json_schema"] = {
                    "name": structured.schema_name, "schema": structured.schema_, "strict": structured.strict,
                }
        if request.reasoning is not None:
            if upstream.profile.get("thinking_mode"):
                body["thinking"] = {"type": "enabled" if request.reasoning.enabled else "disabled"}
            if request.reasoning.enabled:
                body["reasoning_effort"] = self.reasoning_efforts(upstream)[request.reasoning.effort]
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    @staticmethod
    def usage(raw):
        return normalize_usage(
            raw, input_field="prompt_tokens", output_field="completion_tokens",
            cache_field=("prompt_tokens_details.cached_tokens"
                         if ((raw or {}).get("prompt_tokens_details") or {}).get("cached_tokens") is not None
                         else "prompt_cache_hit_tokens"),
            reasoning_field="completion_tokens_details.reasoning_tokens",
        )

    @staticmethod
    def result(choice, usage, provider_id, *, msg_id=None, reasoning_id=None, replay_scope=None):
        content = choice.get("message")
        if not isinstance(content, dict):
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
        calls = content.get("tool_calls")
        calls = [] if calls is None else calls
        valid_calls = isinstance(calls, list) and all(
            is_function_call(call) and isinstance(call.get("id"), str) and bool(call["id"].strip())
            and isinstance(call.get("function"), dict) and isinstance(call["function"].get("name"), str)
            and bool(call["function"]["name"].strip())
            for call in calls
        )
        if valid_calls and calls:
            valid_calls = len({call["id"] for call in calls}) == len(calls)
        reason = choice.get("finish_reason")
        incomplete = None
        if reason == "length":
            status, incomplete = "incomplete", {"reason": "output_truncated"}
        elif reason == "content_filter":
            status, incomplete = "incomplete", {"reason": "content_filtered"}
        elif reason == "tool_calls" and calls and valid_calls:
            status = "requires_action"
        elif reason == "stop" and valid_calls and not calls:
            status = "completed"
        else:
            status, incomplete = "incomplete", {
                "reason": "other", "details": {
                    "kind": "upstream_terminal_mismatch" if reason is not None else "upstream_terminal_missing",
                },
            }

        phase = "commentary" if status == "requires_action" else "final_answer"
        output = []
        reasoning = _read_reasoning(content, native=replay_scope is not None)
        if reasoning:
            output.append({"type": "reasoning", "id": reasoning_id or identifier("rs"),
                           "content": reasoning})
        if content.get("content"):
            output.append(message(content["content"], item_id=msg_id, phase=phase))
        if content.get("refusal"):
            if output and output[-1]["type"] == "message":
                output[-1]["refusal"] = content["refusal"]
            else:
                output.append({"type": "message", "id": msg_id or identifier("msg"), "role": "assistant",
                               "phase": phase, "refusal": content["refusal"]})
        if status == "requires_action":
            output.extend(tool_item(t["function"]["name"], t["function"].get("arguments"), t["id"],
                                    item_id=t.get("_item_id")) for t in calls)
        if status == "completed" and not has_answer(output):
            status, incomplete = "incomplete", {"reason": "empty_output"}
        extensions = {}
        if replay_scope and status in {"completed", "requires_action"}:
            if content.get("refusal"):
                # Preserve the refusal but it cannot be used as a native replay turn.
                status, incomplete = "incomplete", {"reason": "upstream_stopped"}
                output = [item for item in output if item["type"] != "tool_call"]
            else:
                extensions = deepseek_replay.result_extension(
                    replay_scope, output, calls,
                    reasoning_empty="reasoning_content" in content and content["reasoning_content"] == "",
                )
        return ProviderResult(status=status, output=output, usage=usage, provider_response_id=provider_id,
                              incomplete_details=incomplete, extensions=extensions)

    async def execute(self, request, context, model, upstream, headers):
        replay = deepseek_replay.active_envelope(request, context, upstream)
        try:
            raw = await self.transport.json(upstream, self.manifest.endpoints["llm"], headers,
                                            body=self.encode(request, context, model, upstream))
        except ProviderException as exc:
            retry_upstream = self._token_field_retry(exc, request, upstream)
            if retry_upstream is None:
                raise
            raw = await self.transport.json(retry_upstream, self.manifest.endpoints["llm"], headers,
                                            body=self.encode(request, context, model, retry_upstream))
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or (
            replay is not None and (len(choices) != 1 or not isinstance(choices[0], dict)
                                        or choices[0].get("index", 0) != 0)
        ):
            raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
        usage = self.usage(raw.get("usage"))
        if request.generation.n > 1:
            return ProviderBatchResult(
                [ProviderChoiceResult(c["index"], self.result(c, usage, raw.get("id"))) for c in choices], usage,
            )
        return self.result(choices[0], usage, raw.get("id"),
                           replay_scope=context.native_replay_scope if replay is not None else None)

    @staticmethod
    def _token_field_retry(exc, request, upstream):
        if exc.error.provider_status != 400 or not request.generation.max_output_tokens:
            return None
        body = (exc.error.details or {}).get("upstream_body", "").strip().lower()
        current = upstream.profile.get("max_tokens_field", "max_tokens")
        alternative = "max_completion_tokens" if current == "max_tokens" else "max_tokens"
        # Older relays may send only the error code. Descriptive errors must identify the field.
        if body != "unknown_parameter" and not (
            current in body and (alternative in body or any(hint in body for hint in _TOKEN_FIELD_ERROR_HINTS))
        ):
            return None
        logger.warning(
            "max_tokens 字段被上游拒绝，回退重试: upstream=%s, from=%s, to=%s",
            upstream.id, current, alternative,
        )
        return replace(upstream, profile={**upstream.profile, "max_tokens_field": alternative})

    async def _events(self, request, context, model, upstream, headers):
        events = self.transport.events(
            upstream, self.manifest.endpoints["llm"], headers, self.encode(request, context, model, upstream, True),
        )
        try:
            try:
                first = await anext(events)
            except ProviderException as exc:
                await events.aclose()
                retry_upstream = self._token_field_retry(exc, request, upstream)
                if retry_upstream is None:
                    raise
                events = self.transport.events(
                    retry_upstream, self.manifest.endpoints["llm"], headers,
                    self.encode(request, context, model, retry_upstream, True),
                )
                first = await anext(events)
            yield first
            async for raw in events:
                yield raw
        except StopAsyncIteration:
            raise upstream_error(code="UPSTREAM_TRUNCATED_STREAM") from None
        finally:
            await events.aclose()

    async def stream(self, request, context, model, upstream, headers):
        replay = deepseek_replay.active_envelope(request, context, upstream)
        msg_id, reasoning_id = identifier("msg"), identifier("rs")
        text, reasoning, refusal, calls = "", None, "", {}
        usage, finished, provider_id = None, None, None
        async with aclosing(self._events(request, context, model, upstream, headers)) as events:
            async for raw in events:
                provider_id = raw.get("id", provider_id)
                if raw.get("error"):
                    raise upstream_error(code="UPSTREAM_STREAM_ERROR")
                if raw.get("usage"):
                    usage = self.usage(raw["usage"])
                for choice in raw.get("choices", []):
                    if choice.get("index", 0) != 0:
                        raise upstream_error(code="UPSTREAM_UNEXPECTED_CHOICE")
                    delta = choice.get("delta") or {}
                    reason = choice.get("finish_reason")
                    if finished is not None:
                        if delta or (reason is not None and reason != finished):
                            raise upstream_error(code="UPSTREAM_TERMINAL_MISMATCH")
                        continue
                    if not isinstance(delta, dict):
                        raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
                    fragment = _read_reasoning(delta, native=replay is not None)
                    if delta.get("content"):
                        text += delta["content"]
                        yield Event(Kind.TEXT_DELTA, item_id=msg_id, content_index=0, delta=delta["content"],
                                    provider_response_id=provider_id,
                                    item={"phase": "commentary"} if calls or delta.get("tool_calls") else None)
                    if fragment is not None:
                        reasoning = (reasoning or "") + fragment
                        if fragment:
                            yield Event(Kind.REASONING_CONTENT_DELTA, item_id=reasoning_id, delta=fragment)
                    if delta.get("refusal"):
                        refusal += delta["refusal"]
                        yield Event(Kind.REFUSAL_DELTA, item_id=msg_id, delta=delta["refusal"])
                    fragments = delta.get("tool_calls")
                    if fragments is not None and not isinstance(fragments, list):
                        raise upstream_error(code="UPSTREAM_INVALID_RESPONSE")
                    for call in fragments or []:
                        index = call.get("index") if isinstance(call, dict) else None
                        event = append_function_fragment(calls, index, call, emit=replay is None)
                        if event is not None:
                            yield event
                    if reason is not None:
                        finished = reason
        if finished is None:
            raise upstream_error(code="UPSTREAM_TRUNCATED_STREAM")
        if refusal:
            yield Event(Kind.REFUSAL_DONE, item_id=msg_id, text=refusal)
        # Some compatible upstreams attach cumulative usage to every chunk.
        # Publish the latest snapshot after content ends: usage closes text
        # blocks in the unified protocol, so an early update cuts off deltas.
        if usage is not None:
            yield Event(Kind.USAGE, usage=usage)
        result = self.result({"message": {
            "content": text, "refusal": refusal,
            **({"reasoning_content": reasoning} if reasoning is not None else {}),
            "tool_calls": [calls[index] for index in sorted(calls)],
        }, "finish_reason": finished}, usage or Usage(), provider_id, msg_id=msg_id,
            reasoning_id=reasoning_id, replay_scope=context.native_replay_scope if replay is not None else None)
        for item in result.output:
            if item["type"] == "tool_call":
                yield Event(Kind.TOOL_COMPLETED, item_id=item["id"], item=item,
                            call_id=item["call_id"], name=item["name"])
        yield Event(Kind.INCOMPLETE if result.status == "incomplete" else Kind.COMPLETED, result=result)
