import asyncio

import pytest

from core.provider_contract import ProviderException
from gateway.domain import Catalog, CatalogValidationError
from gateway.extensions import WorkerAdapter, read_manifest
from tests.support.worker import capture_processes, empty_registry, stage


@pytest.mark.parametrize("template", [False, True])
def test_all_extension_digests_are_checked_before_any_spawn(tmp_path, monkeypatch, template):
    valid = stage(tmp_path, "valid")
    stale = stage(tmp_path, "stale", template=template).model_copy(update={"digest": "stale"})

    async def scenario():
        async with capture_processes(monkeypatch) as processes, empty_registry(tmp_path) as (registry, transports):
            with pytest.raises(CatalogValidationError, match="扩展文件已改变"):
                await registry.build(Catalog(extensions=(valid, stale)))
            assert processes == []
            assert transports[-1].client.is_closed

    asyncio.run(scenario())


def test_build_failure_waits_for_concurrent_sibling_and_closes_all_new_processes(tmp_path, monkeypatch):
    slow = stage(tmp_path, "slow")
    broken = stage(tmp_path, "broken", code="def create_adapter(transport): return object()")

    async def scenario():
        holding = asyncio.Event()
        release = asyncio.Event()
        failed = asyncio.Event()
        failures = []
        start = WorkerAdapter.start

        async def hold_slow_process(identity):
            if identity == "slow":
                holding.set()
                await release.wait()

        async def observe_start(cls, path, manifest):
            if manifest.id == "broken":
                await holding.wait()
            try:
                return await start(path, manifest)
            except ProviderException as exc:
                failures.append(exc)
                failed.set()
                raise

        monkeypatch.setattr(WorkerAdapter, "start", classmethod(observe_start))
        async with (
            capture_processes(monkeypatch, hold_slow_process) as processes,
            empty_registry(tmp_path) as (registry, transports),
        ):
            previous = registry.current
            task = asyncio.create_task(registry.publish(Catalog(extensions=(slow, broken)), previous.revision, "test"))
            try:
                await asyncio.wait_for(failed.wait(), 15)
                assert not task.done()
            finally:
                release.set()
                [error] = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 20)
            assert error is failures[0]
            assert registry.current is previous
            assert [identity for identity, _ in processes] == ["slow", "broken"]
            assert all(process.returncode is not None for _, process in processes)
            assert transports[-1].client.is_closed
            assert not previous.transport.client.is_closed

    asyncio.run(scenario())


def test_cancelling_build_waits_for_spawn_and_reaps_processes(tmp_path, monkeypatch):
    catalog = Catalog(extensions=(stage(tmp_path, "first"), stage(tmp_path, "second")))

    async def scenario():
        spawned = asyncio.Event()
        release = asyncio.Event()
        count = 0

        async def hold_process(identity):
            nonlocal count
            count += 1
            if count == 2:
                spawned.set()
            await release.wait()

        async with (
            capture_processes(monkeypatch, hold_process) as processes,
            empty_registry(tmp_path) as (registry, transports),
        ):
            task = asyncio.create_task(registry.build(catalog))
            try:
                await asyncio.wait_for(spawned.wait(), 15)
                task.cancel("cancel candidate")
                await asyncio.sleep(0)
                task.cancel("cancel again")
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError, match="cancel candidate"):
                    await asyncio.wait_for(task, 20)
            assert len(processes) == 2
            assert all(process.returncode is not None for _, process in processes)
            assert transports[-1].client.is_closed

    asyncio.run(scenario())


def test_publish_save_failure_closes_candidate_but_keeps_current_generation(tmp_path, monkeypatch):
    # A historical extension without a digest still uses the cold startup path.
    first = Catalog(extensions=(stage(tmp_path, "first").model_copy(update={"digest": ""}),))
    second = Catalog(extensions=(*first.extensions, stage(tmp_path, "second")))
    failure = OSError("cannot save candidate catalog")

    def reject(*args, **kwargs):
        raise failure

    async def scenario():
        async with capture_processes(monkeypatch) as processes, empty_registry(tmp_path) as (registry, transports):
            await registry.publish(first, registry.current.revision, "test")
            previous = registry.current
            monkeypatch.setattr(registry.store, "save", reject)

            with pytest.raises(OSError, match="cannot save candidate catalog") as error:
                await registry.publish(second, previous.revision, "test")
            assert error.value is failure
            assert registry.store.catalog() == first
            assert registry.current is previous
            assert len(processes) == 3
            assert processes[0][1].returncode is None
            assert all(process.returncode is not None for _, process in processes[1:])
            assert transports[-1].client.is_closed
            assert not previous.transport.client.is_closed
        assert all(process.returncode is not None for _, process in processes)

    asyncio.run(scenario())


def test_start_reaps_process_if_constructing_adapter_fails(tmp_path, monkeypatch):
    state = stage(tmp_path, "broken")
    path = tmp_path / "extensions" / state.kind / state.id
    failure = RuntimeError("cannot construct adapter")

    def reject(*args):
        raise failure

    async def scenario():
        monkeypatch.setattr(WorkerAdapter, "__init__", reject)
        async with capture_processes(monkeypatch) as processes:
            with pytest.raises(RuntimeError, match="cannot construct adapter") as error:
                await WorkerAdapter.start(path, read_manifest(path, state.kind))
            assert error.value is failure
            assert len(processes) == 1
            assert processes[0][1].returncode is not None

    asyncio.run(scenario())
