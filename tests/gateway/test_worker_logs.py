import asyncio
from contextlib import aclosing
import re
from urllib.parse import quote, quote_plus

import pytest
import yaml

from core.models import KemoRequest
from core.provider_contract import ProviderEventKind as Kind, ProviderException, RequestContext
from gateway.auth import RequestHeaders
from gateway.domain import Credential, Upstream
from tests.support.gateway import instance, mutate
from tests.support.worker import stage


IDENTITY = "worker-logs"
EXTENSION = f"/extensions/protocol_adapters/{IDENTITY}"
LOGS = f"/admin/api{EXTENSION}/logs"
ADAPTER = """
import os
from core.models import ErrorObject
from core.provider_contract import ProviderEvent as Event, ProviderEventKind as Kind, ProviderException, ProviderResult

ERROR = ErrorObject(type="validation", code="VALIDATION_ERROR", message="fixture error", retryable=False)

class Adapter:
    async def execute(self, request, context, model, upstream, headers):
        if model.startswith("exit-"):
            os._exit(int(model[5:]))
        if model == "error":
            raise ProviderException(ERROR)
        return ProviderResult("completed")

    async def stream(self, request, context, model, upstream, headers):
        for _ in range(4):
            yield Event(Kind.TEXT_DELTA, delta="fixture-response-body")
        if model == "error":
            yield Event(Kind.FAILED, result=ProviderResult("failed", error=ERROR))
        else:
            yield Event(Kind.COMPLETED, result=ProviderResult("completed"))

def create_adapter(transport):
    return Adapter()
"""


@pytest.fixture
def worker_app(tmp_path, monkeypatch):
    stage(tmp_path, IDENTITY, code=ADAPTER)
    manifest = tmp_path / "extensions" / "protocol_adapters" / IDENTITY / "manifest.yaml"
    content = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    manifest.write_text(yaml.safe_dump({**content, "streaming": True}), encoding="utf-8")
    with instance(tmp_path, monkeypatch) as (client, app):
        enabled = mutate(client, EXTENSION, {"enabled": True}, method="PATCH")
        assert enabled.status_code == 200, enabled.text
        yield client, app.state.registry


def args(model, headers=None):
    request = KemoRequest.create(model="local", input=[{
        "id": "msg_user", "type": "message", "role": "user",
        "content": [{"type": "text", "text": "fixture-request-body"}],
    }])
    context = RequestContext("tenant", "subject", "req_log", "resp_log", "trace_log")
    upstream = Upstream(id="fixture", name="Fixture", adapter_id=IDENTITY, base_url="https://example.test",
                        credentials=(Credential(id="test", encrypted="fixture-upstream-secret", preview="test"),))
    return request, context, model, upstream.model_dump(mode="json"), headers if headers is not None else RequestHeaders()


def logs(client):
    response = client.get(LOGS)
    assert response.status_code == 200, response.text
    assert response.json().keys() == {"adapter_id", "lines"} and response.json()["adapter_id"] == IDENTITY
    return response.json()["lines"]


def test_worker_logs_startup_rpc_results_and_redacted_models(worker_app):
    client, registry = worker_app
    adapter = registry.current.adapters[IDENTITY]
    initial = logs(client)
    assert [line[15:] for line in initial] == [
        f"启动 pid={adapter.process.pid} adapter={IDENTITY}",
        f"scope 创建 {adapter.scope[:8]}",
        f"握手成功 contract=2.0 digest={adapter.worker.digest[:12]}",
    ]
    assert all(re.match(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2} ", line) for line in initial)

    assert client.portal.call(adapter.execute, *args("remote")).status == "completed"
    with pytest.raises(ProviderException):
        client.portal.call(adapter.execute, *args("error"))
    secret = "AbC+/ xY"
    variants = (secret, secret.lower(), secret.upper(), quote(secret, safe=""), quote(secret, safe="").lower(),
                quote_plus(secret), quote_plus(secret).lower())
    headers = RequestHeaders({"X-Test": "fixture-header-value"}, secrets=(secret,))
    for variant in variants:
        assert client.portal.call(adapter.execute, *args(f"prefix-{variant}", headers)).status == "completed"
    lines = logs(client)
    text = "\n".join(lines)
    assert "调用 execute model=remote" in text and re.search(r"完成 execute \d+ms ok", text)
    assert re.search(r"失败 execute \d+ms VALIDATION_ERROR", text)
    assert sum(line.endswith("调用 execute model=[REDACTED]") for line in lines) == len(variants)
    assert not any(value in text for value in (*variants, "fixture-header-value", "fixture-upstream-secret",
                                               "fixture-request-body"))


@pytest.mark.parametrize(("model", "terminal", "summary"), [
    ("remote", Kind.COMPLETED, r"完成 stream \d+ms ok"),
    ("error", Kind.FAILED, r"失败 stream \d+ms VALIDATION_ERROR"),
])
def test_worker_stream_logs_only_start_and_end(worker_app, model, terminal, summary):
    client, registry = worker_app
    adapter = registry.current.adapters[IDENTITY]

    async def consume():
        async with aclosing(adapter.stream(*args(model))) as events:
            # The executor closes the iterator as soon as it sees a terminal event.
            return [await anext(events) for _ in range(5)]

    before = len(logs(client))
    frames = client.portal.call(consume)
    assert len(frames) == 5 and frames[-1].kind == terminal
    added = logs(client)[before:]
    assert len(added) == 2
    assert added[0].endswith(f"调用 stream model={model}") and re.search(summary, added[1])
    assert all("fixture-response-body" not in line for line in added)


def test_worker_reuse_and_exit_log_visibility(worker_app):
    client, registry = worker_app
    previous = registry.current.adapters[IDENTITY]
    client.portal.call(registry.publish, registry.store.catalog(), registry.current.revision, "test")
    current = registry.current.adapters[IDENTITY]
    assert current is not previous and current.logs is previous.logs
    lines = logs(client)
    assert sum(" 启动 pid=" in line for line in lines) == 1
    assert sum(" 握手成功 " in line for line in lines) == 2
    assert any(line.endswith(f"scope 关闭 {previous.scope[:8]}") for line in lines)

    client.portal.call(current.worker.close)
    assert current.worker._log_task.done() and registry.current.adapters[IDENTITY] is current
    exit_text = f"进程退出 code={current.process.returncode} 主动终止"
    assert sum(line.endswith(exit_text) for line in logs(client)) == 1

    assert mutate(client, EXTENSION, {"enabled": True}, method="PATCH").status_code == 200
    current = registry.current.adapters[IDENTITY]
    assert current.process.returncode is None
    assert mutate(client, EXTENSION, {"enabled": False}, method="PATCH").status_code == 200
    assert IDENTITY not in registry.current.adapters
    assert any(line.endswith(f"进程退出 code={current.process.returncode} 主动终止") for line in current.logs)
    assert any(line.endswith(f"scope 关闭 {current.scope[:8]}（进程退出）") for line in current.logs)
    assert client.get(LOGS).status_code == 404


@pytest.mark.parametrize(("code", "suffix"), [(0, ""), (7, " 异常退出")])
def test_worker_self_exit_is_logged_while_still_published(worker_app, code, suffix):
    client, registry = worker_app
    adapter = registry.current.adapters[IDENTITY]

    async def run():
        with pytest.raises(ProviderException):
            await adapter.execute(*args(f"exit-{code}"))
        await asyncio.wait_for(adapter.worker._exit_task, timeout=5)

    client.portal.call(run)
    assert registry.current.adapters[IDENTITY] is adapter
    assert sum(line.endswith(f"进程退出 code={code}{suffix}") for line in logs(client)) == 1
