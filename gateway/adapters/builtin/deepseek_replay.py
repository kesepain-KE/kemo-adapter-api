"""Explicit DeepSeek Chat replay; generic Chat history retains its old projection."""
from __future__ import annotations

from dataclasses import replace
import hmac
import json

from core.tool_arguments import parse_tool_arguments

from core.models import ErrorObject
from core.provider_contract import ProviderException
from gateway.adapters.builtin.common import openai_messages, system_text, text_blocks


KEY = "kemo_context_fidelity"
VERSION = 1
MAX_NATIVE_ID_LENGTH = 512


def replay_error(code):
    return ProviderException(ErrorObject(
        type="unsupported_operation", code="CAPABILITY_ERROR",
        message="DeepSeek 原生续接不可用，已拒绝不受支持的原生状态", details={"reason": code},
    ))


def capability_enabled(value):
    return (isinstance(value, dict) and set(value) == {"version"}
            and type(value["version"]) is int and value["version"] == VERSION)


def profile_enabled(upstream):
    return (upstream.adapter_id == "openai-chat" and upstream.profile.get("thinking_mode") is True
            and upstream.profile.get("native_replay") is True)


def request_envelope(request):
    extensions = getattr(request, "extensions", {})
    if KEY not in extensions:
        return None
    value = extensions[KEY]
    if (not isinstance(value, dict) or set(value) - {"version", "scope", "turns"}
            or type(value.get("version")) is not int or value["version"] != VERSION
            or not isinstance(value.get("turns"), list)):
        raise replay_error("NATIVE_REPLAY_INVALID_ENVELOPE")
    scope = value.get("scope")
    if (value["turns"] or "scope" in value) and (
        not isinstance(scope, str) or not scope.isascii() or not scope or len(scope) > 128
    ):
        raise replay_error("NATIVE_REPLAY_SCOPE_MISSING")
    return value


def active_envelope(request, context, upstream):
    value = request_envelope(request)
    if value is None:
        return None
    if (not profile_enabled(upstream) or request.reasoning is None or not request.reasoning.enabled
            or request.generation.n != 1 or not context.native_replay_scope):
        raise replay_error("NATIVE_REPLAY_UNSUPPORTED")
    if "scope" in value and not hmac.compare_digest(value["scope"], context.native_replay_scope):
        raise replay_error("NATIVE_REPLAY_SCOPE_MISMATCH")
    return value


def _original_arguments(item):
    if item.parse_error or not isinstance(item.arguments_raw, str):
        raise replay_error("NATIVE_REPLAY_ARGUMENTS_UNAVAILABLE")
    parsed = parse_tool_arguments(item.arguments_raw)
    if parsed.parse_error or (
        json.dumps(parsed.arguments, sort_keys=True) != json.dumps(item.arguments, sort_keys=True)
    ):
        raise replay_error("NATIVE_REPLAY_ARGUMENTS_UNAVAILABLE")
    return item.arguments_raw


def messages(request, context, envelope, **projection_options):
    """Project contiguous accepted batches, never repair malformed native history."""
    result = []
    system = system_text(request, context)
    if system:
        result.append({"role": "system", "content": system})
    active_context = replace(context, gateway_system_prompt="")

    def ordinary(item):
        # Reuse the generic content encoder, but not its tool or reasoning fallback.
        return openai_messages(
            request.model_copy(update={"input": [item], "system_prompt": None}),
            active_context, **projection_options,
        )[0]

    remaining = {}
    anchors = {}
    claimed = set()
    used_native_ids = set()
    for ordinal, turn in enumerate(envelope["turns"]):
        if (not isinstance(turn, dict)
                or set(turn) - {"reasoning_item_id", "reasoning_empty", "message_item_id", "tool_ids"}
                or "message_item_id" in turn
                and (not isinstance(turn["message_item_id"], str) or not turn["message_item_id"])
                or not isinstance(turn.get("tool_ids"), dict)):
            raise replay_error("NATIVE_REPLAY_INVALID_ENVELOPE")
        message_id = turn.get("message_item_id")
        tool_ids = turn["tool_ids"]
        empty = "reasoning_empty" in turn
        if empty:
            if turn["reasoning_empty"] is not True or "reasoning_item_id" in turn or not (message_id or tool_ids):
                raise replay_error("NATIVE_REPLAY_INVALID_ENVELOPE")
        elif not isinstance(turn.get("reasoning_item_id"), str) or not turn["reasoning_item_id"]:
            raise replay_error("NATIVE_REPLAY_INVALID_ENVELOPE")
        if any(not isinstance(call_id, str) or not call_id for call_id in tool_ids):
            raise replay_error("NATIVE_REPLAY_INVALID_ENVELOPE")
        tool_refs = [("tool_call", call_id) for call_id in tool_ids]
        message_refs = [("message", message_id)] if message_id else []
        reasoning_refs = [] if empty else [("reasoning", turn["reasoning_item_id"])]
        references = [*tool_refs, *message_refs, *reasoning_refs]
        if claimed.intersection(references):
            raise replay_error("NATIVE_REPLAY_DUPLICATE_ID")
        claimed.update(references)
        for ref in reasoning_refs or message_refs or tool_refs:
            anchors[ref] = ordinal
        remaining[ordinal] = turn

    items = request.input
    index = 0
    while index < len(items):
        item = items[index]
        if item.type == "message" and item.role != "assistant":
            result.append(ordinary(item))
            index += 1
            continue
        item_ref = item.call_id if item.type == "tool_call" else item.id
        turn = remaining.pop(anchors.get((item.type, item_ref)), None)
        if turn is None:
            raise replay_error("NATIVE_REPLAY_UNMAPPED_HISTORY")
        if turn.get("reasoning_empty") is True:
            reasoning = ""
        else:
            if item.type != "reasoning" or item.provider_state is not None or not item.content:
                raise replay_error("NATIVE_REPLAY_REASONING_MISSING")
            reasoning = item.content
            index += 1
        assistant = {"role": "assistant", "content": None, "reasoning_content": reasoning}
        if "message_item_id" in turn:
            if (index >= len(items) or items[index].type != "message"
                    or items[index].role != "assistant" or items[index].id != turn["message_item_id"]):
                raise replay_error("NATIVE_REPLAY_BATCH_MISMATCH")
            content = ordinary(items[index])["content"]
            if not all(block.get("type") == "text" for block in content):
                raise replay_error("NATIVE_REPLAY_UNSUPPORTED_ASSISTANT")
            if items[index].refusal:
                raise replay_error("NATIVE_REPLAY_UNSUPPORTED_ASSISTANT")
            assistant["content"] = "".join(block["text"] for block in content)
            index += 1
        pending = dict(turn["tool_ids"])
        native_calls = []
        while index < len(items) and items[index].type == "tool_call":
            call = items[index]
            native_id = pending.pop(call.call_id, None)
            if not isinstance(native_id, str) or not native_id or len(native_id) > MAX_NATIVE_ID_LENGTH:
                raise replay_error("NATIVE_REPLAY_BATCH_MISMATCH")
            if native_id in used_native_ids:
                raise replay_error("NATIVE_REPLAY_DUPLICATE_ID")
            used_native_ids.add(native_id)
            native_calls.append((call, native_id))
            index += 1
        if pending or not (native_calls or "message_item_id" in turn):
            raise replay_error("NATIVE_REPLAY_BATCH_MISMATCH")
        if native_calls:
            assistant["tool_calls"] = [
                {"id": native_id, "type": "function", "function": {
                    "name": call.name, "arguments": _original_arguments(call),
                }} for call, native_id in native_calls
            ]
        result.append(assistant)
        tool_results = {}
        for _ in native_calls:
            if index >= len(items) or items[index].type != "tool_result":
                raise replay_error("NATIVE_REPLAY_TOOL_RESULT_MISSING")
            tool_result = items[index]
            if tool_result.call_id in tool_results:
                raise replay_error("NATIVE_REPLAY_DUPLICATE_ID")
            if not all(block.type in {"text", "json"} for block in tool_result.content):
                raise replay_error("NATIVE_REPLAY_UNSUPPORTED_TOOL_RESULT")
            tool_results[tool_result.call_id] = tool_result
            index += 1
        for call, native_id in native_calls:
            tool_result = tool_results.get(call.call_id)
            if tool_result is None or tool_result.name != call.name:
                raise replay_error("NATIVE_REPLAY_BATCH_MISMATCH")
            result.append({"role": "tool", "tool_call_id": native_id, "content": text_blocks(tool_result)})
    if remaining:
        raise replay_error("NATIVE_REPLAY_BATCH_MISMATCH")
    return result


def result_extension(scope, output, native_calls, *, reasoning_empty=False):
    reasoning = next((item for item in output if item["type"] == "reasoning"), None)
    message = next((item for item in output if item["type"] == "message"), None)
    tools = [item for item in output if item["type"] == "tool_call"]
    if reasoning is None and not reasoning_empty and message is not None and not tools and not native_calls:
        # A valid final message need not be reusable. Emit a scoped handshake
        # without a turn reference. If a caller actually wants to continue from
        # this assistant message, messages() will reject unmapped history.
        return {KEY: {"version": VERSION, "scope": scope, "turns": []}}
    if not reasoning_empty and (not reasoning or not reasoning.get("content")):
        raise replay_error("NATIVE_REPLAY_REASONING_MISSING")
    if (message and message.get("refusal") or len(tools) != len(native_calls)
            or any(tool.get("parse_error") for tool in tools)
            or any(len(call["id"]) > MAX_NATIVE_ID_LENGTH for call in native_calls)):
        raise replay_error("NATIVE_REPLAY_INVALID_RESPONSE")
    turn = {"tool_ids": {
        item["call_id"]: native["id"] for item, native in zip(tools, native_calls, strict=True)
    }}
    if reasoning_empty:
        turn["reasoning_empty"] = True
    else:
        turn["reasoning_item_id"] = reasoning["id"]
    if message:
        turn["message_item_id"] = message["id"]
    return {KEY: {"version": VERSION, "scope": scope, "turns": [turn]}}
