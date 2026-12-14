"""Exercise native replay routing through the real API with an offline upstream."""
from dataclasses import replace
import json
import time

import httpx
import pytest

from core.provider_contract import ProviderException
from gateway.runtime import ModelRoute
from tests.support.chat_adapters import CONTEXT, chat_request, sse
from tests.support.gateway import add_upstream, chat_response, instance, key, mutate, register, state


FEATURE = "kemo_context_fidelity"
MARKER = "SYNTHETIC_NATIVE_ROUTE_STATE"
CAPS = {
    "streaming": True,
    "reasoning": {"supported": True, "efforts": ["high"], "returns": ["none", "content", "auto"]},
    "extensions": {FEATURE: {"version": 1}},
    "limits": {"context_window": 100},
}
PRICE = {"input_per_million": 100_000, "output_per_million": 100_000}
TARGET = ("target", "fixture-target")


def change(client, path, value, method="PATCH"):
    result = mutate(client, path, value, method=method)
    assert result.status_code == 200, result.text


@pytest.fixture
def routing(tmp_path, monkeypatch):
    seen, errors, reservations = [], {}, []
    # Sorting is deterministic even for equal-priority deployments.
    monkeypatch.setattr("gateway.runtime.random.choices", lambda items, *, weights, k: [items[weights.index(max(weights))]])

    def handler(request):
        upstream = request.url.path.split("/")[1]
        credential = request.headers.get("authorization", "").removeprefix("Bearer ")
        body = json.loads(request.content)
        replayed = any(m.get("reasoning_content") == MARKER for m in body["messages"])
        seen.append((upstream, credential, replayed))
        with registry.store.transaction() as db:
            reservations.append([tuple(row) for row in db.execute(
                "SELECT reserved_tokens, reserved_cost FROM admission WHERE finished=0"
            )])
        if (status := errors.get(upstream)):
            return httpx.Response(status, json={"error": {"message": "offline upstream failure"}})
        # Only the seed needs owned reasoning; subsequent payloads check that
        # the original synthetic state reaches the exact target credential.
        message = {"role": "assistant", "content": "offline", "reasoning_content": MARKER}
        usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        if body["stream"]:
            return sse({"id": "offline", "choices": [
                {"index": 0, "delta": message, "finish_reason": "stop"},
            ], "usage": usage})
        raw = {**chat_response(), "usage": usage}
        raw["choices"][0]["message"] = message
        return httpx.Response(200, json=raw)

    with instance(tmp_path, monkeypatch, handler) as (client, app):
        registry = app.state.registry
        for name, scheme in (("plain", "none"), ("alternate", "none"), ("target", "bearer")):
            add_upstream(client, name, auth_scheme=scheme)
            profile = {"thinking_mode": True, "native_replay": True}
            change(client, f"/upstreams/{name}", {"profile": profile})
        change(client, "/upstreams/target", {"keys": [
            {"id": "preferred", "value": "fixture-preferred", "priority": 50},
            {"id": "original", "value": TARGET[1], "priority": 0},
        ]})
        register(client, "target", capabilities=CAPS)
        target = state(client)["deployments"][0]["id"]
        change(client, f"/deployments/{target}", {"price": PRICE})
        for name, weight in (("plain", 9), ("alternate", 1)):
            change(client, "/deployments", {
                "id": name, "upstream_id": name, "upstream_model": "remote",
                "public_model": "stable", "priority": 50, "weight": weight,
            }, method="POST")
        change(client, "/settings", {"max_attempts": 1})
        yield client, registry, target, seen, errors, reservations


def send(client, caller, identity, *, native=True, prior=None, stream=False, scope=None):
    user = {"type": "message", "id": "msg_user", "role": "user",
            "content": [{"type": "text", "text": "offline request"}]}
    body = {"protocol_version": "2.0", "request_id": identity, "model": "stable",
            "stream": stream, "input": [user]}
    if native:
        envelope = {"version": 1, "turns": []}
        if prior:
            envelope = prior["extensions"][FEATURE]
            body["input"].extend(prior["output"])
        if scope is not None:
            envelope = {**envelope, "scope": scope}
        body.update(reasoning={"enabled": True, "effort": "high"}, extensions={FEATURE: envelope})
    response = client.post("/model/responses", headers={
        "Authorization": f"Bearer {caller['token']}", "X-Kemo-Protocol-Version": "2.0",
        "Idempotency-Key": identity,
    }, json=body)
    assert response.status_code == 200, response.text
    if stream:
        terminal = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
        return terminal.get("response", terminal)
    return response.json()


def sleep_path(router, registry, credential_id):
    upstream = registry.current.upstreams["target"]
    credential = next(c for c in upstream.credentials if c.id == credential_id)
    router._credential_health[("target", credential_id)] = {
        "encrypted": credential.encrypted, "until": time.monotonic() + 3600,
    }


def seed(client, registry, caller, *, stream=False):
    router = registry.router
    for name in ("plain", "alternate"):
        router._cooldown[name] = time.monotonic() + 3600
    sleep_path(router, registry, "preferred")
    first = send(client, caller, "req_seed", stream=stream)
    assert first["status"] == "completed", first
    for name in ("plain", "alternate"):
        router._cooldown.pop(name, None)
    router._credential_health.pop(("target", "preferred"), None)
    return first


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cap", [1, 2])
def test_resume_beyond_one_attempt_and_credential_priority(routing, stream, cap):
    client, registry, _, seen, _, _ = routing
    caller = key(client)
    change(client, "/settings", {"max_attempts": cap})
    first = seed(client, registry, caller, stream=stream)
    assert seen == [(*TARGET, False)]
    result = send(client, caller, "req_resume", prior=first, stream=stream)
    assert result["status"] == "completed", result.get("error")
    assert result["extensions"][FEATURE]["scope"] == first["extensions"][FEATURE]["scope"]
    assert seen == [(*TARGET, False), (*TARGET, True)]


@pytest.mark.parametrize("stream", [False, True])
def test_first_use_keeps_priority_and_weight(routing, stream):
    client, _, _, seen, _, _ = routing
    caller = key(client)
    result = send(client, caller, "req_first", stream=stream)
    assert result["status"] == "completed", result.get("error")
    assert result["extensions"][FEATURE]["scope"]
    assert seen == [("plain", "", False)]

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cause", ["unknown", "different-key", "catalog", "rotated-key"])
def test_scope_mismatch_has_no_upstream_or_admission(routing, stream, cause):
    client, registry, _, seen, _, _ = routing
    caller = key(client)
    first = seed(client, registry, caller, stream=stream)
    scope = None
    if cause == "unknown":
        scope = "unknown-fixture-scope"
    elif cause == "different-key":
        caller = key(client)
    elif cause == "catalog":
        change(client, "/settings", {"system_prompt": "new revision"})
    else:
        change(client, "/upstreams/target", {"keys": [
            {"id": "original", "value": "fixture-rotated", "priority": 0},
            {"id": "preferred", "priority": 50},
        ]})
    result = send(client, caller, "req_scope_blocked", prior=first, stream=stream, scope=scope)
    assert result["error"]["details"]["reason"] == "NATIVE_REPLAY_SCOPE_MISMATCH", result
    assert seen == [(*TARGET, False)]
    with registry.store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM admission").fetchone()[0] == 1


@pytest.mark.parametrize("dimension", ["tenant_id", "subject_id", "gateway_key_id"])
def test_each_identity_dimension_remains_bound(routing, dimension):
    _, registry, _, seen, _, _ = routing
    route = registry.resolve("stable")
    request = chat_request(extensions={FEATURE: {"version": 1, "turns": []}})
    first, _ = registry.router.native_plan(route, CONTEXT, request)
    scoped = chat_request(extensions={FEATURE: {"version": 1, "turns": [], "scope": first[0][3]}})
    with pytest.raises(ProviderException) as exc:
        registry.router.native_plan(route, replace(CONTEXT, **{dimension: "different"}), scoped)
    assert exc.value.error.details["reason"] == "NATIVE_REPLAY_SCOPE_MISMATCH"
    assert not seen


def test_first_use_filters_profile_before_truncation(routing):
    # Admin validation rejects mixing profiles in a native-enabled public
    # model. Exercise the defensive Router guard on an in-memory generation.
    _, registry, _, seen, _, _ = routing
    upstreams = dict(registry.current.upstreams)
    upstreams["plain"] = replace(upstreams["plain"], profile={})
    route = ModelRoute(registry, replace(registry.current, upstreams=upstreams), "stable")
    request = chat_request(extensions={FEATURE: {"version": 1, "turns": []}})
    paths, native = registry.router.native_plan(route, CONTEXT, request)
    assert native and [entry[1].id for entry in paths] == ["alternate"]
    assert not seen


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restriction", ["credential-cooldown", "deployment-cooldown", "rpm"])
def test_scope_does_not_bypass_health_or_deployment_rpm(routing, stream, restriction):
    client, registry, target, seen, _, _ = routing
    caller = key(client)
    if restriction == "rpm":
        change(client, f"/deployments/{target}", {"rpm": 1})
    first = seed(client, registry, caller, stream=stream)
    if restriction == "credential-cooldown":
        sleep_path(registry.router, registry, "original")
    elif restriction == "deployment-cooldown":
        registry.router._cooldown[target] = time.monotonic() + 3600
    result = send(client, caller, "req_health_blocked", prior=first, stream=stream)
    error = result["error"]
    expected = {
        "credential-cooldown": "NO_UPSTREAM_CREDENTIAL",
        "deployment-cooldown": "NO_HEALTHY_DEPLOYMENT",
        "rpm": "DEPLOYMENT_RATE_LIMIT" if stream else "NO_HEALTHY_DEPLOYMENT",
    }
    assert error["details"]["reason"] == expected[restriction], result
    if restriction.endswith("cooldown"):
        assert error["retry_after_ms"] > 0
    assert seen == [(*TARGET, False)]


@pytest.mark.parametrize("policy", [
    {"budget": 12, "tpm": 110}, {"budget": 10.5, "tpm": 110}, {"budget": 12, "tpm": 109},
], ids=["fits", "budget-rejected", "tpm-rejected"])
def test_only_attemptable_scoped_routes_contribute_to_admission(routing, policy):
    client, registry, _, seen, _, reservations = routing
    change(client, "/settings", {"max_attempts": 2})
    caller = key(client, **policy)
    first = seed(client, registry, caller)
    result = send(client, caller, "req_scope_admission", prior=first)
    if policy == {"budget": 12, "tpm": 110}:
        assert result["status"] == "completed", result.get("error")
        assert reservations == [[(100, 10.0)], [(100, 10.0)]]
        assert seen == [(*TARGET, False), (*TARGET, True)]
        duplicate = send(client, caller, "req_scope_admission", prior=first)
        assert duplicate["id"] == result["id"]
        assert len(seen) == 2
        with registry.store.transaction() as db:
            rows = db.execute("SELECT reserved_tokens,reserved_cost,finished FROM admission").fetchall()
            assert [tuple(row) for row in rows] == [(10, 1.0, 1), (10, 1.0, 1)]
    else:
        assert result["error"]["code"] == "RATE_LIMITED", result
        expected = "预算不足" if policy["budget"] < 11 else "TPM"
        assert expected in result["error"]["message"]
        assert seen == [(*TARGET, False)]
        assert reservations == [[(100, 10.0)]]


@pytest.mark.parametrize("stream", [False, True])
def test_native_failure_does_not_retry_other_scope_and_settles(routing, stream):
    client, registry, _, seen, errors, _ = routing
    change(client, "/settings", {"max_attempts": 2})
    caller = key(client)
    first = seed(client, registry, caller, stream=stream)
    errors["target"] = 503
    result = send(client, caller, "req_scoped_failure", prior=first, stream=stream)
    assert result["error"]
    assert seen == [(*TARGET, False), (*TARGET, True)]
    with registry.store.transaction() as db:
        assert [row[0] for row in db.execute("SELECT finished FROM admission")] == [1, 1]


@pytest.mark.parametrize("cap", [1, 2])
def test_ordinary_retry_order_and_attempt_cap_stay_the_same(routing, cap):
    client, _, _, seen, errors, _ = routing
    change(client, "/settings", {"max_attempts": cap})
    caller = key(client)
    errors["plain"] = 503
    result = send(client, caller, "req_plain", native=False)
    expected = [("plain", "", False)] + ([("alternate", "", False)] if cap == 2 else [])
    assert seen == expected
    assert result["status"] == ("completed" if cap == 2 else "failed")
    assert FEATURE not in result["extensions"]


def test_all_cooling_recovery_stays_within_scope(routing):
    client, registry, _, seen, _, _ = routing
    caller = key(client)
    first = seed(client, registry, caller)
    router = registry.router
    for name in ("plain", "alternate"):
        router._cooldown[name] = time.monotonic() + 3600
    sleep_path(router, registry, "preferred")
    router._credential_health[("target", "preferred")]["until"] -= 10
    sleep_path(router, registry, "original")
    result = send(client, caller, "req_revive_only_matching", prior=first)
    assert result["status"] == "completed", result.get("error")
    assert seen == [(*TARGET, False), (*TARGET, True)]
    assert router._credential_health[("target", "preferred")]["until"] > time.monotonic()


@pytest.mark.parametrize("budget", [39, 40])
def test_initial_admission_covers_every_path_inside_the_cap(routing, budget):
    client, _, _, seen, _, reservations = routing
    change(client, "/settings", {"max_attempts": 2})
    change(client, "/deployments/plain", {"price": PRICE})
    change(client, "/deployments/alternate", {
        "price": {"input_per_million": 200_000, "output_per_million": 200_000},
    })
    caller = key(client, budget=budget, tpm=200)
    result = send(client, caller, "req_first_budget")
    if budget == 40:
        assert result["status"] == "completed", result.get("error")
        assert seen == [("plain", "", False)]
        assert reservations == [[(200, 40.0)]]
    else:
        assert result["error"]["code"] == "RATE_LIMITED"
        assert not seen
