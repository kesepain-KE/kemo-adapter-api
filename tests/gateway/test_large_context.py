"""Large request boundaries, upstream timeouts and bounded diagnostic storage."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import zlib
import socket
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI

from api.request_limits import RequestBodyLimitMiddleware
from api.server import create_app
from core.config import Settings
from core.provider_contract import ProviderException
from gateway.domain import Upstream
from gateway.tracing import AttemptTrace
from gateway.transport import Transport
from tests.support.gateway import SECRET, add_upstream, chat_response, instance, mutate, register


MIB = 1024 * 1024


@pytest.mark.parametrize("size", [2 * MIB + 10, 32 * MIB, 32 * MIB + 1])
@pytest.mark.parametrize("chunked", [False, True])
def test_request_size_boundary_before_json_parsing(size, chunked):
    app = FastAPI()
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=32 * MIB,
                       paths=frozenset({"/model/responses"}))

    @app.post("/model/responses")
    async def receive(payload: dict):
        return {"length": len(payload["text"])}

    async def scenario():
        body = b'{"text":"' + b"x" * (size - 11) + b'"}'
        assert len(body) == size

        async def chunks():
            for offset in range(0, size, MIB):
                yield body[offset:offset + MIB]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url="http://test") as client:
            response = await client.post("/model/responses", content=chunks() if chunked else body,
                                         headers={"Content-Type": "application/json"})
        if size <= 32 * MIB:
            assert response.status_code == 200
            assert response.json()["length"] == size - 11
        else:
            assert response.status_code == 413
            error = response.json()
            assert error["object"] == "kemo.error"
            assert error["error"]["code"] == "REQUEST_TOO_LARGE"
            assert error["error"]["details"]["limit_bytes"] == 33554432

    asyncio.run(scenario())


@pytest.mark.parametrize(("size", "limit", "accepted"), [
    (9 * MIB, None, True), (32 * MIB, None, True), (32 * MIB + 1, None, False),
    (33 * MIB, 34 * MIB, True), (1025, 1024, False),
])
def test_upstream_json_default_and_configurable_boundary(size, limit, accepted):
    async def scenario():
        body = b'{"text":"' + b"x" * (size - 11) + b'"}'
        transport = Transport(http_transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=body)),
            **({"json_max_bytes": limit} if limit else {}))
        upstream = Upstream(id="local", name="Local", adapter_id="openai-chat", base_url="http://127.0.0.1",
                            auth_scheme="none", allow_private_network=True)
        try:
            if accepted:
                result = await transport.json(upstream, "/chat", {})
                assert len(result["text"]) == size - 11
            else:
                with pytest.raises(ProviderException) as caught:
                    await transport.json(upstream, "/chat", {})
                assert caught.value.error.code == "PROVIDER_BAD_RESPONSE"
                assert caught.value.error.details["reason"] == "UPSTREAM_RESPONSE_TOO_LARGE"
        finally:
            await transport.close()

    asyncio.run(scenario())


def test_http_connect_timeout_is_short_and_read_timeout_is_provider_timeout():
    async def scenario():
        async def handler(request):
            assert request.extensions["timeout"] == {
                "connect": 15.0, "read": 1100, "write": 1100, "pool": 1100,
            }
            raise httpx.ReadTimeout("upstream did not respond", request=request)

        transport = Transport(http_transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(ProviderException) as caught:
                await transport.json(Upstream(id="slow", name="Slow", adapter_id="openai-chat",
                                              base_url="http://127.0.0.1", timeout=1100), "/chat", {})
            assert caught.value.error.code == "PROVIDER_TIMEOUT"
            assert caught.value.error.retryable
        finally:
            await transport.close()

    asyncio.run(scenario())


def test_dns_failure_is_provider_unavailable(monkeypatch):
    async def scenario():
        async def failed_dns(*args, **kwargs):
            raise socket.gaierror("offline DNS failure")

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", failed_dns)
        transport = Transport()
        try:
            with pytest.raises(ProviderException) as caught:
                await transport.json(Upstream(id="dns", name="DNS", adapter_id="openai-chat",
                                              base_url="https://unresolvable.invalid"), "/chat", {})
            assert caught.value.error.code == "PROVIDER_UNAVAILABLE"
            assert caught.value.error.retryable
        finally:
            await transport.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("text", ["a" * 2000, '中文"\\\n' * 1000])
def test_trace_truncation_includes_metadata_escaping_and_utf8_in_budget(text):
    trace = AttemptTrace({"text": SECRET + text}, secrets=(SECRET,))
    complete = trace.payload(64 * 1024)
    assert complete["request"]["text"] == "[REDACTED]" + text
    truncated = trace.payload(256)
    encoded = json.dumps(truncated, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 256
    assert truncated["truncated"] is True
    assert truncated["original_bytes"] == len(json.dumps(complete, ensure_ascii=False).encode("utf-8"))
    assert SECRET not in truncated["body"]
    assert "[REDACTED]" in truncated["body"]
    assert truncated["body"].encode("utf-8").decode("utf-8") == truncated["body"]


def test_truncated_trace_keeps_structured_error_ahead_of_large_request_and_output():
    error_body = '上游"暂不可用"\\请重试\n' + SECRET
    response = {
        "output": [{"text": "大响应" * 2000}],
        "error": {"code": "PROVIDER_UNAVAILABLE", "details": {"upstream_body": error_body}},
    }
    trace = AttemptTrace({"text": "大请求" * 2000}, response=response, secrets=(SECRET,))
    complete = trace.payload(64 * 1024)
    assert list(complete["response"]) == ["output", "error"]

    max_bytes = 512
    truncated = trace.payload(max_bytes)
    preview = truncated["body"]
    redacted = json.dumps(error_body.replace(SECRET, "[REDACTED]"), ensure_ascii=False)
    assert truncated["truncated"] is True
    assert preview.startswith('{"response": {"error":')
    assert '"code": "PROVIDER_UNAVAILABLE"' in preview
    assert f'"upstream_body": {redacted}' in preview
    assert SECRET not in preview
    assert preview.encode("utf-8").decode("utf-8") == preview
    assert len(json.dumps(truncated, ensure_ascii=False).encode("utf-8")) <= max_bytes
    assert truncated["original_bytes"] == len(json.dumps(complete, ensure_ascii=False).encode("utf-8"))
    assert list(response) == ["output", "error"]
    assert response["error"]["details"]["upstream_body"] == error_body


@pytest.mark.parametrize("response", [
    {"output": "ok"},
    {"output": "ok", "error": None},
    {"output": "ok", "error": "not a structured error"},
], ids=["missing", "null", "text"])
def test_trace_without_structured_error_keeps_serialization_order(response):
    trace = AttemptTrace({"text": "large request " * 100}, response=response)
    expected = json.dumps({
        "tenant_id": trace.tenant_id, "operation": trace.operation,
        "request": trace.request, "response": response, "upstream_exchanges": trace.exchanges,
    }, ensure_ascii=False)
    assert json.dumps(trace.payload(4096), ensure_ascii=False) == expected
    truncated = trace.payload(256)
    assert truncated["truncated"] is True
    assert expected.startswith(truncated["body"])


def test_admin_detail_keeps_redacted_upstream_error_after_large_request(tmp_path, monkeypatch):
    error_body = "上游暂不可用: " + SECRET

    def handler(_):
        return httpx.Response(503, text=error_body)

    with instance(tmp_path, monkeypatch, handler, Settings(log_detail_max_bytes=768)) as (client, _):
        add_upstream(client)
        register(client)
        token = mutate(client, "/keys", {"name": "error trace"}, key=True).json()["token"]
        identity = "req_large_error"
        response = client.post("/model/responses", headers={
            "Authorization": f"Bearer {token}", "X-Kemo-Protocol-Version": "2.0",
            "Idempotency-Key": identity,
        }, json={
            "protocol_version": "2.0", "request_id": identity, "model": "stable", "stream": False,
            "input": [{"type": "message", "id": "msg_user", "role": "user",
                       "content": [{"type": "text", "text": "large request " * 1000}]}],
        })
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "failed"
        attempt, = client.get("/admin/api/logs", params={"status": "failed"}).json()["items"]
        saved = client.get(f"/admin/api/logs/{attempt['request_id']}/{attempt['attempt_no']}")
        assert saved.status_code == 200, saved.text
        detail = saved.json()["detail"]
        assert detail["truncated"] is True
        assert '"code": "PROVIDER_UNAVAILABLE"' in detail["body"]
        assert '"upstream_body": "上游暂不可用: [REDACTED]"' in detail["body"]
        assert SECRET not in saved.text
        assert len(json.dumps(detail, ensure_ascii=False).encode("utf-8")) <= 768


def test_details_stay_in_memory_until_finish_and_preserve_response_and_usage(tmp_path, monkeypatch):
    seen_start = []
    output = "untruncated response " * 200

    def handler(_):
        with app.state.registry.store._lock:
            row = app.state.registry.store._db.execute(
                "SELECT body FROM attempt_details ORDER BY rowid DESC LIMIT 1").fetchone()
        assert row is None
        attempt = app.state.registry.store.attempts(1)[0]
        body = app.state.registry.router.metering.detail(attempt["request_id"], 1)
        seen_start.append(body)
        assert len(json.dumps(body, ensure_ascii=False).encode("utf-8")) <= 1024
        return httpx.Response(200, json=chat_response(SECRET + output))

    with instance(tmp_path, monkeypatch, handler, Settings(log_detail_max_bytes=1024)) as (client, app):
        add_upstream(client)
        register(client, capabilities={"limits": {"context_window": 3_000_000}})
        token = mutate(client, "/keys", {"name": "large-context"}, key=True).json()["token"]
        response = client.post("/model/responses", headers={
            "Authorization": f"Bearer {token}", "X-Kemo-Protocol-Version": "2.0",
            "Idempotency-Key": "req_large_details",
        }, json={
            "protocol_version": "2.0", "request_id": "req_large_details",
            "model": "stable", "stream": False,
            "input": [{"type": "message", "id": "msg_user", "role": "user",
                       "content": [{"type": "text", "text": "large prompt " * 2000}]}],
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "completed"
        assert body["output"][0]["content"][0]["text"] == SECRET + output
        assert body["usage"]["input_tokens"] == 3 and body["usage"]["output_tokens"] == 2
        assert seen_start[0]["truncated"]
        row = client.get("/admin/api/logs").json()["items"][0]
        detail = client.get(f"/admin/api/logs/{row['request_id']}/1").json()
        assert detail["detail"]["truncated"]
        assert SECRET not in json.dumps(detail)
        with app.state.registry.store._lock:
            stored = app.state.registry.store._db.execute("SELECT body FROM attempt_details").fetchone()[0]
        assert isinstance(stored, bytes)
        uncompressed = zlib.decompress(stored)
        assert len(stored) < len(uncompressed) <= 1024
        assert json.loads(uncompressed) == detail["detail"]
        assert row["source"] == "exact" and row["usage"]["total_tokens"] == 5
        assert not app.state.registry.router.metering._active


def test_new_limits_are_injected_by_application(tmp_path, monkeypatch):
    settings = Settings(upstream_json_max_bytes=64 * MIB, log_detail_max_bytes=2048)
    app = create_app(settings, live_config_root=tmp_path)
    transport = app.state.registry.transport_factory()
    try:
        assert transport.json_max_bytes == 64 * MIB
        assert app.state.registry.router.metering.log_detail_max_bytes == 2048
    finally:
        asyncio.run(transport.close())
        app.state.registry.store.close()


def test_new_defaults_and_startup_overrides(monkeypatch, tmp_path):
    names = ("REQUEST_JSON_MAX_BYTES", "UPSTREAM_JSON_MAX_BYTES", "LOG_DETAIL_MAX_BYTES",
             "LOG_RETENTION_DAYS", "LOG_DETAIL_RETENTION_HOURS", "MODEL_EXECUTION_TIMEOUT_SECONDS")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    defaults = Settings.from_env()
    assert defaults.request_json_max_bytes == defaults.upstream_json_max_bytes == 32 * MIB
    assert defaults.log_detail_max_bytes == 4 * MIB
    assert defaults.log_retention_days == 30
    assert defaults.log_detail_retention_hours == defaults.execution_retention_hours == 24
    assert defaults.model_execution_timeout_seconds == 1200
    from web.backend.startup_config import config_view, save_config
    save_config(tmp_path, config_view(tmp_path)["expected_revision"], """
UPSTREAM_JSON_MAX_BYTES: 67108864
LOG_DETAIL_MAX_BYTES: 2097152
RESTART_DRAIN_TIMEOUT: 1300
MODEL_EXECUTION_TIMEOUT_SECONDS: 1200
LOG_RETENTION_DAYS: 30
LOG_DETAIL_RETENTION_HOURS: 48
""", {})
    assert "67108864" in config_view(tmp_path)["yaml"]
    assert "LOG_DETAIL_RETENTION_HOURS: 48" in config_view(tmp_path)["yaml"]
    monkeypatch.setenv("UPSTREAM_JSON_MAX_BYTES", str(64 * MIB))
    monkeypatch.setenv("LOG_DETAIL_MAX_BYTES", str(2 * MIB))
    assert Settings.from_env().upstream_json_max_bytes == 64 * MIB
    assert Settings.from_env().log_detail_max_bytes == 2 * MIB
    monkeypatch.setenv("LOG_DETAIL_MAX_BYTES", "255")
    with pytest.raises(ValueError, match="LOG_DETAIL_MAX_BYTES"):
        Settings.from_env()


def test_detail_expiry_keeps_summaries_usage_costs_and_thirty_day_statistics(tmp_path, monkeypatch):
    frames = 'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    frames += 'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
    with instance(tmp_path, monkeypatch, lambda _: httpx.Response(200, text=frames)) as (client, app):
        add_upstream(client)
        register(client)
        token = mutate(client, "/keys", {"name": "retention"}, key=True).json()["token"]
        for label in ("kept", "summary_only", "expired"):
            identity = "req_" + label
            response = client.post("/model/responses", headers={
                "Authorization": f"Bearer {token}", "X-Kemo-Protocol-Version": "2.0",
                "Idempotency-Key": identity,
            }, json={
                "protocol_version": "2.0", "request_id": identity, "model": "stable", "stream": True,
                "input": [{"type": "message", "id": "msg_user", "role": "user",
                           "content": [{"type": "text", "text": "hello"}]}],
            })
            assert "response.completed" in response.text
        assert client.portal.call(app.state.runtime_state.wait_for_idle, 5)
        now = datetime.now(timezone.utc)
        stats = app.state.statistics
        paths = {}
        response_ids = {}
        for label, age in (("kept", 23), ("summary_only", 25), ("expired", 31 * 24)):
            at = now - timedelta(hours=age)
            with closing(sqlite3.connect(app.state.executions.path)) as db, db:
                db.execute("UPDATE executions SET updated_at=? WHERE request_id=?",
                           (time.time() - age * 3600, "req_" + label))
                response_id = db.execute("SELECT response_id FROM executions WHERE request_id=?",
                                         ("req_" + label,)).fetchone()[0]
                response_ids[label] = response_id
            with app.state.registry.store.transaction() as db:
                db.execute("UPDATE attempts SET started_at=? WHERE request_id=?", (at.isoformat(), response_id))
            day = at.astimezone(stats.timezone).date().isoformat()
            paths[label] = stats._path_for_day(day)
            stats._initialize_database(paths[label])
        with app.state.registry.store.transaction() as db:
            summaries = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
                         for table in ("attempts", "usage_evidence", "cost_records")}
            app.state.registry.store._next_details_cleanup = 0
            app.state.registry.store.prune_details(db)
            assert db.execute("SELECT COUNT(*) FROM attempt_details").fetchone()[0] == 1
            for table, rows in summaries.items():
                assert [tuple(row) for row in db.execute(f"SELECT * FROM {table}")] == rows
        client.portal.call(stats.cleanup_expired)
        client.portal.call(app.state.executions.cleanup_expired)
        assert paths["kept"].exists() and paths["summary_only"].exists() and not paths["expired"].exists()
        with closing(sqlite3.connect(app.state.executions.path)) as db:
            assert db.execute("SELECT request_id FROM executions").fetchall() == [("req_kept",)]
            kept = db.execute("SELECT response_id FROM executions").fetchone()[0]
            assert db.execute("SELECT DISTINCT response_id FROM execution_events").fetchall() == [(kept,)]
        items = client.get("/admin/api/logs").json()["items"]
        assert len(items) == 3 and all(item["usage"]["total_tokens"] == 5 for item in items)
        for label in ("summary_only", "expired"):
            detail = client.get(f"/admin/api/logs/{response_ids[label]}/1").json()
            assert detail == {"detail": None, "gateway_response": None}
        assert client.get(f"/admin/api/logs/{response_ids['kept']}/1").json()["detail"] is not None
