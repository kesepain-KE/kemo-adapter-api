from tests.support.gateway import add_upstream, instance, invoke, key, mutate, register, state


def test_delete_upstream_cascades_routes_and_exclusive_models(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, _):
        add_upstream(client)
        register(client)
        register(client, model="another")
        response = mutate(client, "/deployments", {
            "id": "alternate", "upstream_id": "local", "upstream_model": "remote-alt", "public_model": "stable",
        })
        assert response.status_code == 200, response.text
        before = state(client)
        assert len(before["deployments"]) == 3
        assert len(before["models"]) == 2

        response = mutate(client, "/upstreams/local", method="DELETE")
        assert response.status_code == 200, response.text
        after = state(client)
        assert after["revision"] == response.json()["revision"] != before["revision"]
        assert after["upstreams"] == after["deployments"] == after["models"] == []


def test_delete_upstream_keeps_shared_model_and_other_route(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, _):
        for upstream in ("first", "second"):
            add_upstream(client, identity=upstream)
            register(client, identity=upstream)
        before = state(client)

        response = mutate(client, "/upstreams/first", method="DELETE")
        assert response.status_code == 200, response.text
        after = state(client)
        assert [u["id"] for u in after["upstreams"]] == ["second"]
        assert [m["id"] for m in after["models"]] == ["stable"]
        assert after["models"] == before["models"]
        assert after["deployments"] == [d for d in before["deployments"] if d["upstream_id"] == "second"]


def test_delete_upstream_cleans_only_removed_models_from_key_scope(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, _):
        add_upstream(client)
        register(client)
        add_upstream(client, identity="second")
        register(client, identity="second", model="keep")
        identity = key(client, allowed_models=["stable", "keep"])["id"]
        before = state(client)

        response = mutate(client, "/upstreams/local", method="DELETE")
        assert response.status_code == 200, response.text
        after = state(client)
        assert [m["id"] for m in after["models"]] == ["keep"]
        assert next(k for k in after["keys"] if k["id"] == identity)["allowed_models"] == ["keep"]
        assert after["key_revision"] != before["key_revision"]


def test_delete_upstream_rejects_stale_revision_without_changing_catalog(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, app):
        add_upstream(client)
        stale = state(client)["revision"]
        register(client)
        key(client, allowed_models=["stable"])
        before = state(client)
        active = app.state.registry.current

        response = mutate(client, "/upstreams/local", method="DELETE", expected=stale)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["message"] == "目录已更新，请刷新后重试"
        after = state(client)
        for field in ("revision", "upstreams", "deployments", "models", "key_revision", "keys"):
            assert after[field] == before[field]
        assert app.state.registry.current is active


def test_delete_upstream_preserves_attempts_and_details(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, _):
        add_upstream(client)
        register(client)
        response = invoke(client, key(client)["token"], identity="req_before_upstream_delete")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "completed"
        logs = "/admin/api/logs?log_type=request"
        before = client.get(logs)
        assert before.status_code == 200, before.text
        [attempt] = before.json()["items"]
        assert attempt["model"] == "stable"
        path = f"/admin/api/logs/{attempt['request_id']}/{attempt['attempt_no']}"
        detail = client.get(path)
        assert detail.status_code == 200, detail.text
        assert detail.json()["detail"]["request"]["model"] == "stable"

        response = mutate(client, "/upstreams/local", method="DELETE")
        assert response.status_code == 200, response.text
        after = client.get(logs)
        assert after.status_code == 200, after.text
        assert after.json() == before.json()
        after_detail = client.get(path)
        assert after_detail.status_code == 200, after_detail.text
        assert after_detail.json() == detail.json()


def test_delete_upstream_without_routes_leaves_existing_orphan_model(tmp_path, monkeypatch):
    with instance(tmp_path, monkeypatch) as (client, _):
        add_upstream(client)
        response = mutate(client, "/models", {"id": "manual"})
        assert response.status_code == 200, response.text
        before = state(client)
        assert before["deployments"] == []

        response = mutate(client, "/upstreams/local", method="DELETE")
        assert response.status_code == 200, response.text
        after = state(client)
        assert after["upstreams"] == after["deployments"] == []
        assert after["models"] == before["models"]
