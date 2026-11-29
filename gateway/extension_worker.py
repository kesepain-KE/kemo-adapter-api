"""Isolated extension process. Subprocess isolation is not an OS sandbox."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, is_dataclass
import importlib.util
import json
from pathlib import Path
import sys
import traceback


async def main():
    root, directory = Path(sys.argv[1]), Path(sys.argv[2])
    sys.path.insert(0, str(root))
    from pydantic import BaseModel
    from core.models import KemoRequest, EmbeddingRequest, RerankRequest
    from core.provider_contract import RequestContext, ProviderException
    from core.models import ErrorObject
    from core.assets import AssetStore
    from core.models import AssetDescriptor
    from core.provider_contract import ResolvedAsset
    from gateway.auth import RequestHeaders
    from gateway.domain import Upstream
    from gateway.transport import Transport

    output = sys.stdout
    # Extension prints cannot inject RPC frames or expose credentials in logs.
    sys.stdout = sys.stderr
    spec = importlib.util.spec_from_file_location("kemo_extension", directory / "adapter.py")
    scopes = {}
    package = None
    def encode(value):
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json", by_alias=True)
        if is_dataclass(value):
            return asdict(value)
        raise TypeError(type(value).__name__)
    def send(identity, **body):
        output.write(json.dumps({"jsonrpc": "2.0", "id": identity, **body}, default=encode) + "\n")
        output.flush()
    tasks = {}

    class WorkerAssets:
        def __init__(self, params, context):
            self.inputs = params["inputs"]
            self.output = AssetStore(Path(params["output_root"])).bind(context.tenant_id, context.subject_id)

        def resolve(self, identity):
            if identity in self.inputs:
                value = self.inputs[identity]
                return ResolvedAsset(AssetDescriptor.model_validate(value["descriptor"]), Path(value["path"]))
            return self.output.resolve(identity)

        async def store_output(self, **values):
            return await self.output.store_output(**values)

    async def handle(command):
        nonlocal package
        identity, method, params = command["id"], command["method"], command["params"]
        try:
            scope = command["scope"]
            if method == "initialize":
                from gateway.extensions import WORKER_CONTRACT_VERSION, extension_digest, read_manifest
                if scope in scopes:
                    raise ValueError("adapter scope already exists")
                if package is None:
                    # Each scope executes the exact code whose bytes were hashed at the first handshake.
                    contents = {name: (directory / name).read_bytes() for name in ("manifest.yaml", "adapter.py")}
                    manifest = read_manifest(directory, "protocol_adapters", manifest_bytes=contents["manifest.yaml"])
                    code = compile(contents["adapter.py"], spec.origin, "exec", dont_inherit=True)
                    digest = extension_digest(directory, "protocol_adapters", contents=contents)
                    package = manifest, code, digest
                manifest, code, digest = package
                module = importlib.util.module_from_spec(spec)
                exec(code, module.__dict__)
                transport = Transport()
                methods = [{"llm": "execute", "embedding": "embed", "rerank": "rerank"}[op]
                           for op in manifest.operations]
                if manifest.streaming:
                    methods.append("stream")
                if manifest.discovery:
                    methods.append("discover")
                try:
                    adapter = module.create_adapter(transport)
                    if any(not callable(getattr(adapter, name, None)) for name in methods):
                        raise ValueError("adapter does not implement its manifest")
                except BaseException:
                    await transport.close()
                    raise
                scopes[scope] = adapter, transport
                send(identity, result={"contract_version": WORKER_CONTRACT_VERSION, "scope": scope,
                                       "digest": digest, "manifest": manifest.model_dump(mode="json")})
            elif method == "closeScope":
                entry = scopes.pop(scope, None)
                if entry is not None:
                    await entry[1].close()
                send(identity, result={"scope": scope})
            else:
                if method not in {"execute", "stream", "embed", "rerank", "discover", "describe_model"}:
                    raise ValueError("unsupported method")
                adapter = scopes[scope][0]
                upstream = Upstream.model_validate(params["upstream"])
                headers = RequestHeaders(params["headers"], query=params.get("credential_query"),
                                         secrets=params.get("credential_secrets", ()))
                if method == "describe_model":
                    describe = getattr(adapter, "describe_model", None)
                    result = await describe(upstream, params["model"], headers) if describe else {}
                    send(identity, result=result)
                elif method == "discover":
                    send(identity, result=await adapter.discover(upstream, headers))
                else:
                    cls = {"execute": KemoRequest, "stream": KemoRequest,
                           "embed": EmbeddingRequest, "rerank": RerankRequest}[method]
                    request = cls.model_validate(params["request"])
                    context = RequestContext(**params["context"])
                    if "assets" in params:
                        from dataclasses import replace
                        context = replace(context, assets=WorkerAssets(params["assets"], context))
                    args = (request, context, params["model"], upstream, headers)
                    if method == "stream":
                        async for event in adapter.stream(*args):
                            send(identity, result=event)
                    else:
                        send(identity, result=await getattr(adapter, method)(*args))
            send(identity, done=True)
        except ProviderException as exc:
            traceback.print_exc(file=sys.stderr)
            send(identity, error=exc.error)
        except asyncio.CancelledError:
            send(identity, done=True)
            raise
        except Exception:
            traceback.print_exc(file=sys.stderr)
            send(identity, error=ErrorObject(
                type="upstream_error", code="PROVIDER_BAD_RESPONSE", message="协议扩展执行失败",
                retryable=False, details={"reason": "ADAPTER_PROGRAMMING_ERROR"},
            ))
        finally:
            tasks.pop(identity, None)

    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            if len(line) > 2 * 1024 * 1024:
                raise ValueError("request too large")
            command = json.loads(line)
            if command.get("method") == "$/cancelRequest":
                task = tasks.get(command["params"]["id"])
                if task is not None:
                    task.cancel()
                continue
            identity = command["id"]
            tasks[identity] = asyncio.create_task(handle(command))
    finally:
        pending = list(tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(*(transport.close() for _, transport in scopes.values()))


if __name__ == "__main__":
    asyncio.run(main())
