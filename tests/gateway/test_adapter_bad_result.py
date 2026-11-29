import json
from urllib.parse import quote

import pytest

from core.models import Usage
from core.provider_contract import ProviderEvent, ProviderEventKind
from gateway.adapters.builtin.openai_chat import OpenAIChat
from tests.support.gateway import add_upstream, instance, invoke, key, mutate, register


def failed_response(response, stream):
    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events[-1]["type"] == "response.failed"
        return events[-1]["response"]
    assert response.json()["status"] == "failed"
    return response.json()


def log_error(client, response_id):
    response = client.get(f"/admin/api/logs/{response_id}/1")
    assert response.status_code == 200, response.text
    return response.json()["detail"]["response"]["error"]


@pytest.mark.parametrize("stream", [False, True], ids=["call", "stream"])
def test_adapter_bad_result_preserves_exception_details(tmp_path, monkeypatch, stream):
    def handler(_request):
        raise KeyError("missing choices")

    with instance(tmp_path, monkeypatch, handler) as (client, _):
        add_upstream(client)
        register(client)
        result = failed_response(invoke(client, key(client)["token"], stream=stream), stream)
        error = result["error"]
        assert error["code"] == "PROVIDER_BAD_RESPONSE"
        assert error["retryable"] is stream
        assert error["details"] == {
            "reason": "ADAPTER_BAD_RESULT",
            "exception": "KeyError",
            "exception_message": "'missing choices'",
        }
        assert log_error(client, result["id"])["details"] == error["details"]


@pytest.mark.parametrize("stream", [False, True], ids=["call", "stream"])
def test_adapter_bad_result_redacts_credentials_before_truncation(tmp_path, monkeypatch, stream):
    secret = "mock-request-key+with/reserved"
    encoded = quote(secret, safe="")
    echoed = "mock-provider-echoed-key"

    def handler(request):
        auth = request.headers["Authorization"]
        assert auth == f"Bearer {secret}"
        message = f"解析失败 Authorization: {auth}; ?key={encoded}; api_key={echoed}; "
        raise ValueError(message.ljust(490, "字") + secret + "尾" * 600)

    with instance(tmp_path, monkeypatch, handler) as (client, _):
        add_upstream(client)
        assert mutate(client, "/upstreams/local", {"keys": [{"id": "primary", "value": secret}]},
                      method="PATCH").is_success
        register(client)
        response = invoke(client, key(client)["token"], stream=stream)
        result = failed_response(response, stream)
        details = result["error"]["details"]
        assert details["exception"] == "ValueError"
        message = details["exception_message"]
        assert len(message) == 500
        assert "?key=[REDACTED]" in message and "api_key=<redacted>" in message
        saved = log_error(client, result["id"])
        assert saved["details"] == details
        for output in (response.text, json.dumps(saved, ensure_ascii=False)):
            assert all(value not in output for value in (secret, encoded, echoed, secret[:10]))


def test_stream_without_terminal_does_not_invent_exception_details(tmp_path, monkeypatch):
    async def stream_without_terminal(self, *args):
        yield ProviderEvent(ProviderEventKind.USAGE, usage=Usage())

    monkeypatch.setattr(OpenAIChat, "stream", stream_without_terminal)
    with instance(tmp_path, monkeypatch) as (client, _):
        add_upstream(client)
        register(client)
        result = failed_response(invoke(client, key(client)["token"], stream=True), True)
        error = log_error(client, result["id"])
        assert error["code"] == "PROVIDER_BAD_RESPONSE"
        assert error["retryable"] is True
        assert error["details"] == {"reason": "ADAPTER_BAD_RESULT"}
