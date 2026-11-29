import asyncio
from contextlib import aclosing
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml

from core.models import KemoRequest
from core.provider_contract import ProviderEventKind as Kind, ProviderException, RequestContext
from gateway.auth import RequestHeaders
from gateway.domain import Catalog, CatalogValidationError, Credential, Deployment, PublicModel, Upstream
from gateway.extensions import WorkerAdapter, extension_digest
from gateway.security import SecretVault
from tests.support.worker import ADAPTER, capture_processes, empty_registry, stage


def stage_adapter(root, identity, code, **options):
    state = stage(root, identity, code=code)
    if options:
        path = root / "extensions" / state.kind / state.id
        file = path / "manifest.yaml"
        manifest = yaml.safe_load(file.read_text(encoding="utf-8"))
        file.write_text(yaml.safe_dump({**manifest, **options}), encoding="utf-8")
        state = state.model_copy(update={"digest": extension_digest(path, state.kind)})
    return state


def catalog_for(state, *, port=80, streaming=False, **options):
    return Catalog(
        extensions=(state,),
        upstreams=(Upstream(id="local", name="Local", base_url=f"http://127.0.0.1:{port}",
                            adapter_id=state.id, allow_private_network=True, auth_scheme=options.pop("auth_scheme", "none"),
                            **options),),
        models=(PublicModel(id="stable", capabilities={"streaming": streaming}),),
        deployments=(Deployment(id="dep", public_model="stable", upstream_id="local", upstream_model="remote"),),
    )


def context(identity):
    return RequestContext("tenant", "subject", f"req_{identity}", f"resp_{identity}", f"trace_{identity}")


async def publish(registry, catalog):
    await registry.publish(catalog, registry.current.revision, "test")
    return registry.current


def test_add_delete_keeps_five_pids_and_changed_digest_restarts_only_one(tmp_path):
    states = tuple(stage(tmp_path, f"adapter-{i}") for i in range(5))
    base = Catalog(extensions=states)
    added = base.model_copy(update={"models": (PublicModel(id="added"),)})

    async def scenario():
        async with empty_registry(tmp_path) as (registry, _):
            first = await publish(registry, base)
            old = {state.id: first.adapters[state.id] for state in states}
            for catalog in (added, base):
                current = await publish(registry, catalog)
                for identity, adapter in old.items():
                    binding = current.adapters[identity]
                    assert binding.process.pid == adapter.process.pid
                    assert binding.scope != adapter.scope
                    assert binding.worker.scopes == {binding.scope}
            state = states[-1]
            path = tmp_path / "extensions" / state.kind / state.id
            (path / "adapter.py").write_text(ADAPTER + "\n# updated source\n", encoding="utf-8")
            updated = state.model_copy(update={"digest": extension_digest(path, state.kind)})
            current = await publish(registry, Catalog(extensions=(*states[:-1], updated)))
            assert [state.id for state in states if current.adapters[state.id].process.pid != old[state.id].process.pid] == [
                updated.id,
            ]
            assert old[updated.id].process.returncode is not None
            bindings = [current.adapters[state.id] for state in states]
        assert all(binding.process.returncode is not None and binding.worker._reader_task.done()
                   and binding.worker._log_task.done() for binding in bindings)

    asyncio.run(scenario())


STREAM_ADAPTER = ADAPTER + """
import asyncio
from pathlib import Path
from core.provider_contract import ProviderEvent as Event, ProviderEventKind as Kind, ProviderResult

class Adapter(Adapter):
    async def stream(self, request, context, model, upstream, headers):
        yield Event(Kind.TEXT_DELTA, item_id="msg_old", content_index=0, delta="old")
        while not Path(__file__).with_name("finish").exists():
            await asyncio.sleep(0.01)
        yield Event(Kind.COMPLETED, result=ProviderResult("completed"))
"""


@pytest.mark.parametrize("during_bind", [False, True])
def test_inflight_old_stream_survives_publish(tmp_path, monkeypatch, during_bind):
    state = stage_adapter(tmp_path, "native-stream", STREAM_ADAPTER, streaming=True)
    base = catalog_for(state, streaming=True)
    added = base.model_copy(update={"models": (*base.models, PublicModel(id="added"))})

    async def scenario():
        async with empty_registry(tmp_path) as (registry, _):
            previous = await publish(registry, base)
            worker = previous.adapters[state.id].worker
            entered, resume = asyncio.Event(), asyncio.Event()
            initialize = WorkerAdapter.initialize

            async def pause(binding):
                if binding.worker is worker:
                    entered.set()
                    await resume.wait()
                return await initialize(binding)

            task = None
            try:
                if during_bind:
                    monkeypatch.setattr(WorkerAdapter, "initialize", pause)
                    task = asyncio.create_task(publish(registry, added))
                    await asyncio.wait_for(entered.wait(), 10)
                    assert len(worker.scopes) == 2
                route = registry.acquire_active("stable")
                try:
                    request = KemoRequest.create(model="stable", stream=True)
                    async with aclosing(route.stream(request, context("old"))) as events:
                        assert (await asyncio.wait_for(anext(events), 10)).delta == "old"
                        resume.set()
                        current = await asyncio.wait_for(task or publish(registry, added), 20)
                        assert current.adapters[state.id].process.pid != worker.process.pid
                        assert worker.process.returncode is None
                        assert worker.scopes == {previous.adapters[state.id].scope}
                        assert registry._retired[id(previous)] is previous
                        (tmp_path / "extensions" / state.kind / state.id / "finish").touch()
                        assert [event.kind async for event in events] == [Kind.COMPLETED]
                finally:
                    await registry.release_registered(route)
                assert worker.process.returncode is not None
                assert not registry._references and not registry._retired
            finally:
                resume.set()
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


COOKIE_ADAPTER = """
from core.provider_contract import ProviderResult

calls = []

class Adapter:
    def __init__(self, transport):
        self.transport = transport
        self.count = 0

    async def execute(self, request, context, model, upstream, headers):
        result = await self.transport.json(upstream, "/cookie", headers, method="GET")
        calls.append(model)
        self.count += 1
        return ProviderResult("completed", metadata={"calls": calls, "count": self.count, "upstream": upstream.name, **result})

def create_adapter(transport):
    return Adapter(transport)
"""


def test_same_pid_credential_rotation_starts_with_fresh_transport_and_module(tmp_path, monkeypatch):
    state = stage_adapter(
        tmp_path, "cookie", COOKIE_ADAPTER,
        auth_schemes=[{"id": "bearer", "location": "header", "name": "Authorization", "prefix": "Bearer "}],
    )

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            body = json.dumps({"cookie": self.headers.get("Cookie"), "auth": self.headers.get("Authorization")}).encode()
            self.send_response(200)
            self.send_header("Set-Cookie", "sid=session; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def scenario(port):
        monkeypatch.setenv("KEMO_MASTER_KEY", "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s=")
        async with empty_registry(tmp_path) as (registry, _):
            registry.vault = vault = SecretVault(tmp_path / "data")

            def credential(value):
                return Credential(id="primary", encrypted=vault.encrypt(value, "local:primary"), preview="***")

            base = catalog_for(state, port=port, auth_scheme="bearer", credentials=(credential("old"),))
            previous = await publish(registry, base)

            async def call(i):
                route = registry.acquire_active("stable")
                try:
                    return (await route.execute(KemoRequest.create(model="stable"), context(i))).metadata
                finally:
                    await registry.release_registered(route)

            assert await call(1) == {"cookie": None, "auth": "Bearer old", "count": 1,
                                     "calls": ["remote"], "upstream": "Local"}
            assert await call(2) == {"cookie": "sid=session", "auth": "Bearer old", "count": 2,
                                     "calls": ["remote", "remote"], "upstream": "Local"}
            upstream = base.upstreams[0].model_copy(update={"name": "Rotated", "credentials": (credential("new"),)})
            deployment = base.deployments[0].model_copy(update={"upstream_model": "rotated-model"})
            current = await publish(registry, base.model_copy(update={"upstreams": (upstream,), "deployments": (deployment,)}))
            assert current.adapters[state.id].process.pid == previous.adapters[state.id].process.pid
            assert await call(3) == {"cookie": None, "auth": "Bearer new", "count": 1,
                                     "calls": ["rotated-model"], "upstream": "Rotated"}

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(scenario(server.server_port))
        finally:
            server.shutdown()
            thread.join(timeout=3)


FAIL_ON_BIND = ADAPTER + """
from pathlib import Path

def create_adapter(transport):
    root = Path(__file__).parent
    if (root / "fail").exists():
        close = transport.close
        async def record_close():
            await close()
            (root / "transport-closed").touch()
        transport.close = record_close
        raise ValueError("new scope cannot be created")
    return Adapter()
"""


@pytest.mark.parametrize("failure, error, count", [
    ("digest", CatalogValidationError, 0),
    ("handshake", ProviderException, 2),
    ("catalog", CatalogValidationError, 1),
    ("save", OSError, 1),
    ("bind", ProviderException, 1),
])
def test_candidate_failure_reaps_new_workers_and_keeps_old_scope(tmp_path, monkeypatch, failure, error, count):
    state = stage(tmp_path, "existing", code=FAIL_ON_BIND)
    added = stage(tmp_path, "added")
    extra = []
    if failure == "digest":
        added = added.model_copy(update={"digest": "mismatch"})
    elif failure == "handshake":
        extra.append(stage(tmp_path, "bad-method", code="def create_adapter(transport): return object()"))
    base = catalog_for(state)
    candidate = base.model_copy(update={"extensions": (state, added, *extra)})
    if failure == "catalog":
        candidate = candidate.model_copy(update={"upstreams": (
            base.upstreams[0].model_copy(update={"adapter_id": "not-enabled"}),
        )})
    path = tmp_path / "extensions" / state.kind / state.id

    async def scenario():
        async with capture_processes(monkeypatch) as processes, empty_registry(tmp_path) as (registry, transports):
            previous = await publish(registry, base)
            binding = previous.adapters[state.id]
            if failure == "bind":
                (path / "fail").touch()
            elif failure == "save":
                def reject(*args, **kwargs):
                    raise OSError("save rejected")
                monkeypatch.setattr(registry.store, "save", reject)
            with pytest.raises(error):
                await publish(registry, candidate)
            assert len(processes) == count + 1
            assert all(process.returncode is not None for _, process in processes[1:])
            assert registry.current is previous and registry.store.catalog() == base
            assert binding.process.returncode is None and binding.worker.scopes == {binding.scope}
            assert transports[-1].client.is_closed and not previous.transport.client.is_closed
            assert await binding.describe_model(base.upstreams[0].model_dump(mode="json"), "remote", RequestHeaders()) == {}
            if failure == "bind":
                assert (path / "transport-closed").exists()

    asyncio.run(scenario())


def test_legacy_worker_handshake_is_rejected_and_reaped(tmp_path, monkeypatch):
    catalog = Catalog(extensions=(stage(tmp_path, "legacy"),))
    old_worker = """
import json, sys
request = json.loads(sys.stdin.readline())
prefix = {"jsonrpc": "2.0", "id": request["id"]}
print(json.dumps({**prefix, "result": {"contract_version": "1.0"}}), flush=True)
print(json.dumps({**prefix, "done": True}), flush=True)
sys.stdin.read()
"""
    spawn = asyncio.create_subprocess_exec

    async def spawn_legacy(executable, *_args, **kwargs):
        return await spawn(executable, "-I", "-B", "-c", old_worker, **kwargs)

    async def scenario():
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_legacy)
        async with capture_processes(monkeypatch) as processes, empty_registry(tmp_path) as (registry, _):
            previous = registry.current
            with pytest.raises(ValueError, match="扩展 worker 握手协议不兼容"):
                await publish(registry, catalog)
            assert registry.current is previous and len(processes) == 1
            assert processes[0][1].returncode is not None

    asyncio.run(scenario())


def test_lost_close_scope_ack_stops_reuse_but_does_not_kill_current_worker(tmp_path, monkeypatch):
    state = stage(tmp_path, "unconfirmed")
    base = catalog_for(state)
    added = base.model_copy(update={"models": (*base.models, PublicModel(id="added"))})

    async def scenario():
        async with empty_registry(tmp_path) as (registry, _):
            first = await publish(registry, base)
            worker = first.adapters[state.id].worker
            send = worker._send

            async def drop_ack(command):
                if command["method"] == "closeScope":
                    worker._pending.pop(command["id"])
                await send(command)

            monkeypatch.setattr(worker, "_send", drop_ack)
            second = await publish(registry, added)
            binding = second.adapters[state.id]
            assert binding.worker is worker and worker.process.returncode is None
            assert worker.scopes == {binding.scope} and not worker.borrowable
            assert await binding.describe_model(base.upstreams[0].model_dump(mode="json"), "remote", RequestHeaders()) == {}
            third = await publish(registry, base)
            assert third.adapters[state.id].process.pid != worker.process.pid
            assert worker.process.returncode is not None

    asyncio.run(scenario())


def test_changed_official_resource_stamp_prevents_reuse(tmp_path, monkeypatch):
    catalog = Catalog(extensions=(stage(tmp_path, "native"),))

    async def scenario():
        async with empty_registry(tmp_path) as (registry, _):
            first = await publish(registry, catalog)
            original = first.adapters["native"].process
            monkeypatch.setattr("gateway.runtime.resource_stamp", lambda _root: ())
            second = await publish(registry, catalog)
            assert original.pid != second.adapters["native"].process.pid
            assert original.returncode is not None

    asyncio.run(scenario())
