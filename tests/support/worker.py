import asyncio
from contextlib import asynccontextmanager, closing
from pathlib import Path

from gateway.domain import ExtensionState
from gateway.extensions import extension_digest, install
from gateway.runtime import RuntimeRegistry
from gateway.store import Store
from gateway.transport import Transport
from tests.support.gateway import extension_zip


ADAPTER = """
class Adapter:
    async def execute(self, *args):
        return None
def create_adapter(transport):
    return Adapter()
"""


def stage(root, identity, *, code=ADAPTER, template=False):
    kind = "provider_templates" if template else "protocol_adapters"
    install(root, kind, extension_zip(kind, identity=identity, code=code, template={
        "adapter_id": "openai-chat", "auth_scheme": "bearer",
    }))
    path = root / "extensions" / kind / identity
    return ExtensionState(id=identity, kind=kind, digest=extension_digest(path, kind))


@asynccontextmanager
async def capture_processes(monkeypatch, before_return=None):
    spawn = asyncio.create_subprocess_exec
    processes = []

    async def capture(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        identity = Path(args[-1]).name
        processes.append((identity, process))
        if before_return:
            await before_return(identity)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    try:
        yield processes
    finally:
        for _, process in processes:
            if process.returncode is None:
                process.kill()
            await process.wait()


@asynccontextmanager
async def empty_registry(root):
    with closing(Store(root / "data")) as store:
        transports = []

        def transport_factory():
            transport = Transport()
            transports.append(transport)
            return transport

        registry = RuntimeRegistry(root, store, None, transport_factory=transport_factory)
        await registry.initialize()
        try:
            yield registry, transports
        finally:
            await registry.close()
