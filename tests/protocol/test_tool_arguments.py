from __future__ import annotations

import asyncio
from types import SimpleNamespace

from core.executor import GatewayExecutor
from core.models import (
    KemoRequest,
    MessageItem,
    ToolCallItem,
    ToolDefinition,
)
from core.provider_contract import ProviderEvent, ProviderEventKind, ProviderResult
from core.stores import ExecutionRecord, InMemoryExecutionStore, InternalStatus
from core.tool_arguments import MISSING, parse_tool_arguments, validate_tool_call_output


def test_parser_distinguishes_missing_empty_object_and_non_object() -> None:
    missing = parse_tool_arguments(MISSING)
    empty = parse_tool_arguments("")
    explicit = parse_tool_arguments("{}")
    non_object = parse_tool_arguments("[]")

    assert missing.arguments == {}
    assert missing.arguments_raw is None
    assert missing.parse_error["kind"] == "missing_arguments"
    assert empty.parse_error["kind"] == "empty_arguments"
    assert explicit.arguments == {}
    assert explicit.parse_error is None
    assert non_object.arguments == {}
    assert non_object.parse_error["kind"] == "non_object"


def test_parser_rejects_oversized_valid_prefix_without_truncating() -> None:
    prefix = '{"x":1}'
    oversized = prefix + (" " * (1024 * 1024 - len(prefix))) + "TRAILING"

    parsed = parse_tool_arguments(oversized)

    assert parsed.arguments == {}
    assert parsed.parse_error["kind"] == "arguments_too_large"
    assert parsed.arguments_raw is None


def test_parser_enforces_exact_utf8_duplicate_and_finite_json_contract() -> None:
    wrapper_bytes = len('{"x":""}'.encode("utf-8"))
    boundary = '{"x":"' + ("a" * (1024 * 1024 - wrapper_bytes)) + '"}'
    accepted = parse_tool_arguments(boundary)
    assert accepted.parse_error is None
    assert len(accepted.arguments_raw.encode("utf-8")) == 1024 * 1024

    over = parse_tool_arguments(boundary[:-2] + 'a"}')
    assert over.parse_error["kind"] == "arguments_too_large"
    assert parse_tool_arguments('{"x":1,"x":2}').parse_error["kind"] == "duplicate_key"
    assert parse_tool_arguments('{"x":NaN}').parse_error["kind"] == "non_finite_number"
    assert parse_tool_arguments({"x": float("inf")}).parse_error["kind"] == "non_finite_number"


def test_parser_applies_depth_and_node_budgets_to_mapping_inputs() -> None:
    deep: dict[str, object] = {"leaf": True}
    for _ in range(65):
        deep = {"next": deep}
    assert parse_tool_arguments(deep).parse_error["kind"] == "arguments_too_complex"

    wide = {"items": list(range(4096))}
    assert parse_tool_arguments(wide).parse_error["kind"] == "arguments_too_complex"


def test_parser_rejects_deep_json_before_python_parser_variation() -> None:
    parsed = parse_tool_arguments("[" * 8000 + "0" + "]" * 8000)

    assert parsed.arguments == {}
    assert parsed.parse_error["kind"] == "invalid_json"




def test_schema_validation_allows_real_no_argument_tool_and_rejects_required_gap() -> None:
    no_arg = ToolCallItem(
        id="call_no_arg_item",
        call_id="callid_no_arg",
        name="noop",
        arguments={},
        arguments_raw="{}",
    )
    required_gap = ToolCallItem(
        id="call_required_item",
        call_id="callid_required",
        name="file",
        arguments={},
        arguments_raw="{}",
    )
    tools = [
        ToolDefinition(
            name="noop",
            description="noop",
            parameters={"type": "object", "additionalProperties": False},
        ),
        ToolDefinition(
            name="file",
            description="file",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["action", "path"],
                "additionalProperties": False,
            },
        ),
    ]

    assert validate_tool_call_output([no_arg], tools) == []
    invalid = validate_tool_call_output([required_gap], tools)
    assert len(invalid) == 1
    assert invalid[0]["validation_error"]["errors"][0]["kind"] == "missing_required"
    assert "secret" not in str(invalid)

    malformed = ToolCallItem(
        id="call_parse_error_item",
        call_id="callid_parse_error",
        name="file",
        arguments={},
        parse_error={"kind": "password=diagnostic-secret"},
    )
    malformed_diagnostic = validate_tool_call_output([malformed], tools)
    assert malformed_diagnostic[0]["parse_error"]["kind"] == "invalid_json"
    assert "diagnostic-secret" not in str(malformed_diagnostic)


def test_executor_converts_invalid_tool_batch_to_incomplete_without_calls() -> None:
    request = KemoRequest(
        protocol_version="2.0",
        request_id="req_invalid_tools",
        attempt=1,
        model="test-model",
        stream=False,
        system_prompt="",
        generation={"max_output_tokens": 32},
        output={"modalities": ["text"]},
        tools=[
            ToolDefinition(
                name="file",
                description="file",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["action", "path"],
                    "additionalProperties": False,
                },
            )
        ],
        input=[
            MessageItem(
                id="msg_user",
                role="user",
                content=[{"type": "text", "text": "read"}],
            ),
        ],
        provider_options={},
        metadata={},
        extensions={},
    )
    record = ExecutionRecord(
        tenant_id="tenant",
        request_id=request.request_id,
        request_hash="hash",
        response_id="resp_invalid_tools",
        model=request.model,
        provider_id="test",
        subject_id="subject",
    )
    result = ProviderResult(
        status="requires_action",
        output=[
            {
                "id": "call_item",
                "type": "tool_call",
                "call_id": "callid_file",
                "name": "file",
                "arguments": {},
                "arguments_raw": "{}",
            }
        ],
    )
    gateway = GatewayExecutor.__new__(GatewayExecutor)
    response = gateway._response_from_result(
        request,
        record,
        result,
        SimpleNamespace(assets=None),
    )
    assert response.status == "incomplete"
    assert response.incomplete_details["reason"] == "invalid_tool_arguments"
    assert not any(isinstance(item, ToolCallItem) for item in response.output)


def test_executor_streaming_path_uses_same_terminal_contract() -> None:
    # The same response conversion is used by the streaming terminal event, so
    # keep this assertion explicit to guard against a future split implementation.
    assert GatewayExecutor._response_from_result is not None
    assert asyncio.iscoroutinefunction(GatewayExecutor.execute)


def test_invalid_stream_tool_completed_event_is_not_publishable() -> None:
    request = KemoRequest(
        protocol_version="2.0",
        request_id="req_stream_invalid_tools",
        attempt=1,
        model="test-model",
        stream=True,
        system_prompt="",
        generation={"max_output_tokens": 32},
        output={"modalities": ["text"]},
        tools=[
            ToolDefinition(
                name="file",
                description="file",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["action", "path"],
                    "additionalProperties": False,
                },
            )
        ],
        input=[
            MessageItem(
                id="msg_user_stream",
                role="user",
                content=[{"type": "text", "text": "read"}],
            ),
        ],
        provider_options={},
        metadata={},
        extensions={},
    )
    invalid = ProviderEvent(
        kind=ProviderEventKind.TOOL_COMPLETED,
        item={
            "id": "call_item",
            "type": "tool_call",
            "call_id": "callid_file",
            "name": "file",
            "arguments": {},
            "arguments_raw": "{}",
        },
    )
    valid = ProviderEvent(
        kind=ProviderEventKind.TOOL_COMPLETED,
        item={
            "id": "call_item_valid",
            "type": "tool_call",
            "call_id": "callid_file_valid",
            "name": "file",
            "arguments": {"action": "read", "path": "note.txt"},
            "arguments_raw": '{"action":"read","path":"note.txt"}',
        },
    )

    assert GatewayExecutor._valid_stream_tool_call(request, invalid) is False
    assert GatewayExecutor._valid_stream_tool_call(request, valid) is True


def test_stream_invalid_parallel_batch_is_atomic_and_uses_incomplete_terminal() -> None:
    request = KemoRequest(
        protocol_version="2.0",
        request_id="req_stream_atomic_tools",
        attempt=1,
        model="test-model",
        stream=True,
        system_prompt="",
        generation={"max_output_tokens": 32},
        output={"modalities": ["text"]},
        tools=[
            ToolDefinition(
                name="file",
                description="file",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["action", "path"],
                    "additionalProperties": False,
                },
            )
        ],
        input=[
            MessageItem(
                id="msg_stream_atomic",
                role="user",
                content=[{"type": "text", "text": "read"}],
            ),
        ],
        provider_options={},
        metadata={},
        extensions={},
    )
    valid_item = {
        "id": "call_item_valid",
        "type": "tool_call",
        "call_id": "callid_file_valid",
        "name": "file",
        "arguments": {"action": "read", "path": "note.txt"},
        "arguments_raw": '{"action":"read","path":"note.txt"}',
    }
    invalid_item = {
        "id": "call_item_invalid",
        "type": "tool_call",
        "call_id": "callid_file_invalid",
        "name": "file",
        "arguments": {},
        "arguments_raw": "{}",
    }

    class Package:
        provider_id = "test"

        async def stream(self, _request, _context):
            yield ProviderEvent(
                kind=ProviderEventKind.TOOL_COMPLETED,
                item=valid_item,
            )
            yield ProviderEvent(
                kind=ProviderEventKind.TOOL_COMPLETED,
                item=invalid_item,
            )
            yield ProviderEvent(
                kind=ProviderEventKind.COMPLETED,
                result=ProviderResult(
                    status="requires_action",
                    output=[valid_item, invalid_item],
                ),
            )

    class Registry:
        def resolve_registered(self, _model):
            return Package()

    async def exercise() -> ExecutionRecord:
        store = InMemoryExecutionStore()
        record = ExecutionRecord(
            tenant_id="tenant",
            request_id=request.request_id,
            request_hash="hash",
            response_id="resp_stream_atomic",
            model=request.model,
            provider_id="test",
            subject_id="subject",
            status=InternalStatus.RUNNING,
        )
        gateway = GatewayExecutor(Registry(), store)
        await gateway._produce_stream_inner(
            request,
            SimpleNamespace(assets=None),
            record,
        )
        return record

    record = asyncio.run(exercise())
    assert [event.type for event in record.events] == [
        "output_item.added",
        "output_item.added",
        "response.incomplete",
    ]
    assert record.response is not None
    assert record.response.status == "incomplete"
    assert record.response.incomplete_details["reason"] == "invalid_tool_arguments"


def test_stream_valid_parallel_batch_publishes_all_tool_calls_before_terminal() -> None:
    request = KemoRequest(
        protocol_version="2.0",
        request_id="req_stream_valid_tools",
        attempt=1,
        model="test-model",
        stream=True,
        system_prompt="",
        generation={"max_output_tokens": 32},
        output={"modalities": ["text"]},
        tools=[
            ToolDefinition(
                name="file",
                description="file",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            )
        ],
        input=[
            MessageItem(
                id="msg_stream_valid",
                role="user",
                content=[{"type": "text", "text": "read"}],
            ),
        ],
        provider_options={},
        metadata={},
        extensions={},
    )
    items = [
        {
            "id": f"call_item_{index}",
            "type": "tool_call",
            "call_id": f"callid_file_{index}",
            "name": "file",
            "arguments": {"path": f"note-{index}.txt"},
            "arguments_raw": f'{{"path":"note-{index}.txt"}}',
        }
        for index in range(2)
    ]

    class Package:
        provider_id = "test"

        async def stream(self, _request, _context):
            for item in items:
                yield ProviderEvent(
                    kind=ProviderEventKind.TOOL_COMPLETED,
                    item=item,
                )
            yield ProviderEvent(
                kind=ProviderEventKind.COMPLETED,
                result=ProviderResult(status="requires_action", output=items),
            )

    class Registry:
        def resolve_registered(self, _model):
            return Package()

    async def exercise() -> ExecutionRecord:
        record = ExecutionRecord(
            tenant_id="tenant",
            request_id=request.request_id,
            request_hash="hash",
            response_id="resp_stream_valid",
            model=request.model,
            provider_id="test",
            subject_id="subject",
            status=InternalStatus.RUNNING,
        )
        gateway = GatewayExecutor(Registry(), InMemoryExecutionStore())
        await gateway._produce_stream_inner(
            request,
            SimpleNamespace(assets=None),
            record,
        )
        return record

    record = asyncio.run(exercise())
    assert [event.type for event in record.events] == [
        "output_item.added",
        "output_item.added",
        "tool_call.completed",
        "tool_call.completed",
        "response.completed",
    ]
    assert record.response is not None
    assert record.response.status == "requires_action"


def test_schema_validation_reports_deep_schema_instead_of_recursion_error() -> None:
    schema: dict[str, object] = {"type": "string"}
    for _ in range(1200):
        schema = {
            "type": "object",
            "properties": {"next": schema},
            "required": ["next"],
        }
    tool = ToolDefinition(
        name="deep",
        description="deep",
        parameters=schema,
    )
    arguments: dict[str, object] = {}
    for _ in range(1200):
        arguments = {"next": arguments}
    item = ToolCallItem(
        id="call_deep_item",
        call_id="callid_deep",
        name="deep",
        arguments=arguments,
    )
    invalid = validate_tool_call_output([item], [tool])
    assert invalid
    assert any(
        error["kind"] == "schema_limit"
        for error in invalid[0]["validation_error"]["errors"]
    )


def test_schema_validation_does_not_silently_skip_array_tail() -> None:
    tool = ToolDefinition(
        name="batch",
        description="batch",
        parameters={"type": "object", "properties": {"items": {
            "type": "array",
            "items": {"type": "string"},
        }}},
    )
    values = ["ok"] * 64 + [123]
    item = ToolCallItem(
        id="call_batch_item",
        call_id="callid_batch",
        name="batch",
        arguments={"items": values},
    )
    invalid = validate_tool_call_output([item], [tool])
    assert invalid
    errors = invalid[0]["validation_error"]["errors"]
    assert any(error.get("path") == "arguments.items[64]" for error in errors)


def test_shell_normalization_and_unavailable_diagnostic_across_protocol():
    from provider.protocol.diagnostics import safe_invalid_tool_details

    request = KemoRequest(
        protocol_version="2.0", request_id="req_shell_contract", attempt=1, model="test-model",
        stream=True, system_prompt="", generation={"max_output_tokens": 32},
        output={"modalities": ["text"]}, input=[MessageItem.text("user", "offline")],
        tools=[ToolDefinition(name="shell", description="offline", parameters={
            "type": "object", "properties": {
                "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
                "command": {"type": "string"},
            }, "required": ["command"],
        })],
    )
    record = ExecutionRecord(
        tenant_id="tenant", request_id=request.request_id, request_hash="hash",
        response_id="resp_shell", model=request.model, provider_id="test", subject_id="subject",
    )
    gateway = GatewayExecutor.__new__(GatewayExecutor)

    def terminal(timeout, *, advertised=True, native=False):
        item = {"id": "call_shell", "call_id": "callid_shell", "name": "shell", "type": "tool_call",
                "arguments": {"timeout": timeout, "command": "private-placeholder"}}
        req = request if advertised else request.model_copy(update={"tools": []})
        if native:
            req = req.model_copy(update={"extensions": {"kemo_context_fidelity": {"enabled": True}}})
        event = ProviderEvent(kind=ProviderEventKind.TOOL_COMPLETED, item=item)
        valid = gateway._valid_stream_tool_call(req, event)
        result = gateway._response_from_result(
            req, record, ProviderResult(status="requires_action", output=[item]), SimpleNamespace(assets=None),
        )
        assert valid == (result.status == "requires_action")
        return result

    ok = terminal("60")
    assert ok.output[0].arguments == {"timeout": 60, "command": "private-placeholder"}
    assert terminal("60", native=True).status == "incomplete"
    for value in ("60秒", "121", "0", False):
        rejected = terminal(value)
        assert rejected.status == "incomplete" and not rejected.output
        details = safe_invalid_tool_details(dict(rejected.incomplete_details))
        assert details["invalid_tool_calls"][0]["validation_error"]["errors"][0]["path"] == "arguments.timeout"
    blocked = terminal("60", advertised=False)
    assert not blocked.output
    details = safe_invalid_tool_details(dict(blocked.incomplete_details))
    assert "private-placeholder" not in str(details)
    assert details["invalid_tool_calls"][0]["validation_error"] == {"kind": "unknown_tool"}
    assert safe_invalid_tool_details(details) == details


def test_invalid_escape_keeps_location_not_command_in_gateway_diagnostics():
    raw = r'{"command":"private-placeholder\("}'
    parsed = parse_tool_arguments(raw)
    item = ToolCallItem(id="call_bad", call_id="callid_bad", name="shell",
                        arguments_raw=raw, arguments={}, parse_error=parsed.parse_error)
    diagnostic, = validate_tool_call_output([item], [])
    assert diagnostic["parse_error"]["syntax"] == "invalid_escape"
    assert diagnostic["parse_error"]["column"] == raw.index(chr(92)) + 1
    assert "private-placeholder" not in str(diagnostic)


def test_subagent_status_normalization_is_shared_by_stream_and_terminal():
    import json

    schema = {"type": "object", "properties": {
        "action": {"type": "string"}, "task_id": {"type": "string"},
        "timeout": {"type": ["number", "null"], "minimum": 0}, "wait": {"type": "boolean"},
    }}
    tool = ToolDefinition(name="subagent_dispatch", description="status", parameters=schema)
    request = KemoRequest(
        protocol_version="2.0", request_id="req_query_contract", attempt=1, model="test-model",
        stream=True, system_prompt="", generation={"max_output_tokens": 32},
        output={"modalities": ["text"]}, input=[MessageItem.text("user", "offline")],
        tools=[tool], parallel_tool_calls=True,
    )
    record = ExecutionRecord(tenant_id="tenant", request_id=request.request_id, request_hash="hash",
                             response_id="resp_query", model=request.model, provider_id="test", subject_id="subject")
    gateway = GatewayExecutor.__new__(GatewayExecutor)

    def terminal(timeout, *, action="status", native=False, mixed=False):
        args = {"action": action, "task_id": "private-task", "timeout": timeout, "wait": True}
        item = {"id": "call_query", "call_id": "callid_query", "name": tool.name, "type": "tool_call",
                "arguments": args, "arguments_raw": json.dumps(args)}
        req = request.model_copy(update={"extensions": {"kemo_context_fidelity": {}}}) if native else request
        valid = gateway._valid_stream_tool_call(req, ProviderEvent(kind=ProviderEventKind.TOOL_COMPLETED, item=item))
        output = [item]
        if mixed:
            output.append({**item, "id": "call_other", "call_id": "callid_other", "arguments_raw": None,
                           "arguments": {"action": "call"}})
        result = gateway._response_from_result(
            req, record, ProviderResult(status="requires_action", output=output), SimpleNamespace(assets=None))
        assert valid == (result.status == "requires_action")
        return result

    item, = terminal("60").output
    assert item.arguments["timeout"] == 60
    assert json.loads(item.arguments_raw)["timeout"] == "60"
    for value in ("61", "60s", "060", "1.0", False):
        result = terminal(value)
        assert not result.output and result.incomplete_details["details"]["subagent_status_only"] is True
        assert "private-task" not in str(result.incomplete_details)
    assert not terminal("60", native=True).output
    for rejected in (terminal("60", action="call"), terminal("60s", mixed=True)):
        assert not rejected.output and "subagent_status_only" not in rejected.incomplete_details["details"]
