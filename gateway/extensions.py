from __future__ import annotations

import asyncio
from collections import deque
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import fields
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, unquote_plus
from uuid import uuid4
import zipfile

import jsonschema

from core.yaml_config import MAX_CONFIG_BYTES, parse_yaml, read_yaml
from core.assets import AssetStore, AssetStoreFailure
from core.models import ErrorCode, ErrorObject, Usage
from core.provider_contract import (
    ProviderEmbedding, ProviderEmbeddingResult, ProviderEvent, ProviderEventKind,
    ProviderException, ProviderResult, ProviderRerankItem, ProviderRerankResult,
)
from gateway.adapters.contract import AdapterManifest
from gateway.auth import legacy_scheme
from gateway.domain import Document, TokenizerName
from pydantic import Field
from typing import Literal
from gateway.tracing import redact_secrets


KINDS = {"protocol_adapters", "provider_templates"}
WORKER_CONTRACT_VERSION = "2.0"


class TemplateDefinition(Document):
    adapter_id: str
    base_url: str = ""
    auth_scheme: str = "bearer"
    name: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    profile: dict = Field(default_factory=dict)
    tokenizer: TokenizerName = "auto"
    catalog: tuple[str, ...] = ()
    timeout: float | None = Field(default=None, gt=0, le=7200)
    note: str = ""
    allow_private_network: bool = False


class TemplateManifest(Document):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")
    name: str = Field(min_length=1)
    version: str
    contract_version: Literal["1.0"]
    description: str = ""
    category: Literal["provider", "coding_service"] = "provider"
    verification: Literal["declared", "verified"] = "declared"


def extension_digest(path: Path, kind: str, *, contents=None) -> str:
    digest = hashlib.sha256()
    for name in ("manifest.yaml", "adapter.py" if kind == "protocol_adapters" else "template.yaml"):
        digest.update(name.encode())
        digest.update((path / name).read_bytes() if contents is None else contents[name])
    return digest.hexdigest()


def read_manifest(path: Path, kind: str, *, manifest_bytes=None):
    if kind not in KINDS:
        raise ValueError("扩展类型无效")
    if manifest_bytes is None:
        value = read_yaml(path / "manifest.yaml")
    else:
        if len(manifest_bytes) > MAX_CONFIG_BYTES:
            raise ValueError(f"Configuration exceeds {MAX_CONFIG_BYTES} bytes: manifest.yaml")
        value = parse_yaml(manifest_bytes.decode("utf-8-sig"))
    if kind == "protocol_adapters":
        manifest = AdapterManifest.model_validate({**value, "builtin": False})
        if manifest.contract_version != "1.0":
            raise ValueError("扩展 Adapter 合同版本不兼容")
        if not manifest.operations or not set(manifest.operations) <= {"llm", "embedding", "rerank"}:
            raise ValueError("此版本扩展 worker 仅开放 llm、embedding 和 rerank 操作")
        if not manifest.auth_schemes or len({scheme.id for scheme in manifest.auth_schemes}) != len(manifest.auth_schemes):
            raise ValueError("适配器鉴权类型无效")
        try:
            jsonschema.Draft202012Validator.check_schema(manifest.config_schema)
        except jsonschema.SchemaError:
            raise ValueError("适配器 config_schema 无效") from None
        return manifest
    manifest = TemplateManifest.model_validate(value)
    definition = read_yaml(path / "template.yaml")
    if "auth_type" in definition:
        definition["auth_scheme"] = legacy_scheme(definition["adapter_id"], definition.pop("auth_type"))
    template = TemplateDefinition.model_validate(definition)
    return {**manifest.model_dump(mode="json"), "template": template.model_dump(mode="json")}


def extension_catalog(registry):
    result = {"protocol_adapters": [], "provider_templates": []}
    state = {(s.kind, s.id): s.enabled for s in registry.store.catalog().extensions}
    for kind in result:
        root = registry.project_root / "extensions" / kind
        if not root.exists():
            continue
        for path in sorted(root.iterdir()):
            if not path.is_dir() or path.name.startswith(".") or path.name.startswith("tmp"):
                continue
            try:
                manifest = read_manifest(path, kind)
                document = manifest.model_dump(mode="json") if hasattr(manifest, "model_dump") else manifest
                result[kind].append({**document, "source": "user", "builtin": False,
                                     "enabled": state.get((kind, path.name), False), "valid": True})
            except (ValueError, OSError):
                result[kind].append({"id": path.name, "source": "user", "builtin": False,
                                     "enabled": False, "valid": False})
    return result


def install(root: Path, kind: str, content: bytes, *, reserved_ids=(), active_ids=(), replace=False) -> str:
    if kind not in KINDS or len(content) > 16 * 1024 * 1024:
        raise ValueError("扩展类型或包大小无效")
    destination_root = root / "extensions" / kind
    destination_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination_root) as temporary:
        staging = Path(temporary) / "package"
        staging.mkdir()
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 100 or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
                raise ValueError("扩展展开大小或文件数超限")
            names = set()
            for entry in entries:
                name = entry.filename
                path = PurePosixPath(name)
                if (path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
                        or (entry.external_attr >> 16) & 0o170000 == 0o120000):
                    raise ValueError("扩展包含路径穿越或符号链接")
                if path.name not in {"manifest.yaml", "adapter.py", "template.yaml", "README.md"} or len(path.parts) != 1:
                    raise ValueError("扩展只能包含根目录清单、实现和说明文件；不执行安装脚本")
                if name in names:
                    raise ValueError("扩展包内存在重复路径")
                names.add(name)
                (staging / name).write_bytes(archive.read(entry))
        manifest = read_manifest(staging, kind)
        adapter_id = manifest.id if isinstance(manifest, AdapterManifest) else manifest["id"]
        if adapter_id in reserved_ids:
            raise ValueError("用户资源不能使用内置资源的 ID；请复制并使用独立 ID")
        if replace and adapter_id in active_ids:
            raise ValueError("请先停用此用户资源，再替换文件")
        if kind == "protocol_adapters" and not (staging / "adapter.py").is_file():
            raise ValueError("适配器缺少 adapter.py")
        target = destination_root / adapter_id
        if target.is_symlink() or not target.resolve().is_relative_to(destination_root.resolve()):
            raise ValueError("用户资源目录不能链接到目录外")
        if target.exists() and not replace:
            raise ValueError("同名用户资源已安装；停用后可显式选择替换")
        previous = Path(temporary) / "previous"
        if target.exists():
            target.rename(previous)
        try:
            shutil.copytree(staging, target)
        except BaseException:
            if target.exists():
                shutil.rmtree(target)
            if previous.exists():
                previous.rename(target)
            raise
    return adapter_id


class WorkerProcess:
    def __init__(self, manifest, process):
        self.manifest, self.process = manifest.model_dump(mode="json"), process
        self.digest = None
        self.scopes = set()
        self.borrowable = True
        self._close_task = None
        self._kill_sent = False
        self._lock = asyncio.Lock()
        self._counter = 0
        self._pending = {}
        self._secrets = set()
        self.logs = deque(maxlen=200)
        self._log(f"启动 pid={process.pid} adapter={manifest.id}")
        self._reader_task = asyncio.create_task(self._read())
        self._log_task = asyncio.create_task(self._read_logs())
        self._exit_task = asyncio.create_task(self._wait_for_exit())

    @property
    def alive(self):
        return self._close_task is None and self.process.returncode is None and not self._reader_task.done()

    def _redact(self, value):
        return redact_secrets(value, self._secrets)

    def _log(self, message):
        stamp = time.strftime("%m-%d %H:%M:%S")
        self.logs.append(self._redact(f"{stamp} {message}")[:8192])

    def _log_field(self, value):
        forms = tuple(text.casefold() for text in (value, unquote(value), unquote_plus(value)))
        if any(secret and any(secret.casefold() in text for text in forms) for secret in self._secrets):
            return "[REDACTED]"
        return " ".join(value.splitlines())

    async def _read_logs(self):
        buffer = ""
        while chunk := await self.process.stderr.read(4096):
            buffer += chunk.decode("utf-8", errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                self.logs.append(self._redact(line)[:8192])
            if len(buffer) > 16384:
                self.logs.append(self._redact(buffer)[:8192])
                buffer = ""
        if buffer:
            self.logs.append(self._redact(buffer)[:8192])

    @staticmethod
    def _worker_error(reason, *, retryable=False):
        return ProviderException(ErrorObject(
            type="upstream_error", code="PROVIDER_BAD_RESPONSE",
            message="协议扩展执行失败", retryable=retryable, details={"reason": reason},
        ))

    async def _read(self):
        failure = self._worker_error("ADAPTER_WORKER_EXITED")
        try:
            while raw := await self.process.stdout.readline():
                value = json.loads(raw)
                if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                    raise ValueError("invalid worker frame")
                queue = self._pending.get(value.get("id"))
                if queue is None:
                    continue  # A cancelled call can still have buffered frames.
                try:
                    queue.put_nowait(value)
                except asyncio.QueueFull:
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(self._worker_error("ADAPTER_STREAM_BUFFER_FULL"))
                    await self._send({"method": "$/cancelRequest", "params": {"id": value["id"]}})
        except asyncio.CancelledError:
            raise
        except (ValueError, OSError):
            failure = self._worker_error("ADAPTER_WORKER_PROTOCOL_ERROR")
        finally:
            for queue in self._pending.values():
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(failure)

    async def _send(self, value):
        async with self._lock:
            payload = json.dumps({"jsonrpc": "2.0", **value}).encode() + b"\n"
            if len(payload) > 2 * 1024 * 1024:
                raise self._worker_error("ADAPTER_REQUEST_TOO_LARGE")
            try:
                self.process.stdin.write(payload)
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionError):
                raise self._worker_error("ADAPTER_WORKER_EXITED") from None

    @staticmethod
    def _result_code(result, kind=None):
        value = result.get("result") if kind is not None else result
        error, status = result.get("error"), None
        if isinstance(value, dict):
            error = error or value.get("error")
            status = value.get("status")
        if isinstance(error, dict):
            with suppress(ValueError):
                return ErrorCode(error.get("code"))
        if kind == ProviderEventKind.CANCELLED or status == "cancelled":
            return "ADAPTER_RPC_CANCELLED"
        if kind in (ProviderEventKind.FAILED, ProviderEventKind.ERROR) or status == "failed":
            return "PROVIDER_BAD_RESPONSE"
        return None

    async def rpc(self, scope, method, params):
        self._counter += 1
        identity = self._counter
        queue = self._pending[identity] = asyncio.Queue(maxsize=128)
        self._secrets.update(params.get("credential_secrets", ()))
        started = None
        if method in {"execute", "stream", "embed", "rerank", "discover", "describe_model"}:
            started = time.monotonic()
            model = params.get("model")
            suffix = f" model={self._log_field(model)}" if isinstance(model, str) and model else ""
            self._log(f"调用 {method}{suffix}")
        completed = stream_finished = False
        code = None
        try:
            if not self.alive:
                raise self._worker_error("ADAPTER_WORKER_EXITED")
            await self._send({"id": identity, "scope": scope, "method": method, "params": params})
            while True:
                value = await queue.get()
                if isinstance(value, Exception):
                    raise value
                if "error" in value:
                    try:
                        error = ErrorObject.model_validate(json.loads(self._redact(json.dumps(value["error"]))))
                    except ValueError:
                        raise self._worker_error("ADAPTER_WORKER_INVALID_ERROR") from None
                    completed = True
                    raise ProviderException(error)
                if value.get("done"):
                    completed = True
                    return
                result = value["result"]
                if isinstance(result, dict):
                    if method == "execute":
                        code = self._result_code(result)
                    elif method == "stream" and (kind := result.get("kind")) in (
                        ProviderEventKind.COMPLETED, ProviderEventKind.INCOMPLETE, ProviderEventKind.FAILED,
                        ProviderEventKind.CANCELLED, ProviderEventKind.ERROR,
                    ):
                        stream_finished = True
                        code = self._result_code(result, kind)
                yield result
        except ProviderException as exc:
            code = exc.error.code
            raise
        except (asyncio.CancelledError, GeneratorExit):
            if not stream_finished:
                code = "ADAPTER_RPC_CANCELLED"
            raise
        finally:
            try:
                # Control timeouts must never kill a worker still serving the published scope.
                if not completed and self.process.returncode is None and method not in {"initialize", "closeScope"}:
                    await self._send({"method": "$/cancelRequest", "params": {"id": identity}})
                    # A media worker may still have an open temporary file.
                    # Wait for cancellation to release it before directory cleanup.
                    try:
                        async with asyncio.timeout(3):
                            while True:
                                pending = await queue.get()
                                if isinstance(pending, Exception) or pending.get("done") or "error" in pending:
                                    break
                    except TimeoutError:
                        await self.close()
            finally:
                self._pending.pop(identity, None)
                if started is not None:
                    elapsed = round((time.monotonic() - started) * 1000)
                    if code is None and (completed or stream_finished):
                        self._log(f"完成 {method} {elapsed}ms ok")
                    else:
                        failure = self._log_field(code or "ADAPTER_RPC_INTERRUPTED")
                        self._log(f"失败 {method} {elapsed}ms {failure}")

    def begin_close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        return self._close_task

    async def close(self):
        await asyncio.shield(self.begin_close())

    async def _wait_for_exit(self):
        code = await self.process.wait()
        reason = " 主动终止" if self._kill_sent else " 异常退出" if code else ""
        self._log(f"进程退出 code={code}{reason}")

    async def _close(self):
        if self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.kill()
                self._kill_sent = True
        await self._exit_task
        self._reader_task.cancel()
        self._log_task.cancel()
        await asyncio.gather(self._reader_task, self._log_task, return_exceptions=True)


class WorkerAdapter:
    def __init__(self, manifest, worker):
        self.manifest, self.worker = manifest, worker
        self.scope = uuid4().hex
        worker.scopes.add(self.scope)
        worker._log(f"scope 创建 {self.scope[:8]}")

    @classmethod
    async def start(cls, path, manifest):
        source_root = Path(__file__).resolve().parents[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(Path(__file__).with_name("extension_worker.py")),
            str(source_root), str(path), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=2 * 1024 * 1024,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        worker = None
        try:
            worker = WorkerProcess(manifest, process)
            return await cls(manifest, worker).initialize()
        except BaseException as exc:
            try:
                if worker is None:
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
                else:
                    await worker.close()
            except Exception as failure:
                exc.add_note(f"扩展启动失败后的进程回收出错：{type(failure).__name__}")
            raise

    @classmethod
    def bind(cls, previous, manifest):
        """Reserve the binding synchronously; initialize it alongside new workers."""
        return cls(manifest, previous.worker)

    async def initialize(self):
        async with asyncio.timeout(15):
            result = await self._call("initialize", {})
        if result.get("contract_version") != WORKER_CONTRACT_VERSION or result.get("scope") != self.scope:
            raise ValueError("扩展 worker 握手协议不兼容")
        if result["manifest"] != self.worker.manifest:
            raise ValueError("扩展握手清单不一致")
        if self.worker.digest is None:
            self.worker.digest = result["digest"]
        elif result["digest"] != self.worker.digest:
            raise ValueError("扩展握手摘要不一致")
        self.worker._log(f"握手成功 contract={WORKER_CONTRACT_VERSION} digest={result['digest'][:12]}")
        return self

    def can_reuse(self, digest, manifest):
        worker = self.worker
        return (self.scope in worker.scopes and worker.alive and worker.borrowable
                and bool(digest) and worker.digest == digest and worker.manifest == manifest.model_dump(mode="json"))

    @property
    def process(self):
        return self.worker.process

    @property
    def logs(self):
        return self.worker.logs

    def _redact(self, value):
        return self.worker._redact(value)

    def _rpc(self, method, params):
        return self.worker.rpc(self.scope, method, params)

    async def release(self):
        worker = self.worker
        if self.scope not in worker.scopes:
            return
        worker.scopes.remove(self.scope)
        if not worker.scopes:
            closing = worker.begin_close()
            await asyncio.shield(closing)
            worker._log(f"scope 关闭 {self.scope[:8]}（进程退出）")
        elif worker.alive:
            try:
                async with asyncio.timeout(3):
                    result = await self._call("closeScope", {})
                    if result.get("scope") != self.scope:
                        raise ValueError("扩展作用域关闭回执不一致")
            except (ProviderException, ValueError, TimeoutError, asyncio.CancelledError) as exc:
                worker.borrowable = False
                worker._log(f"关闭扩展作用域未确认，进程不再复用：{type(exc).__name__}")
                if isinstance(exc, asyncio.CancelledError):
                    raise
            else:
                worker._log(f"scope 关闭 {self.scope[:8]}")

    close = release

    def _params(self, request, context, model, upstream, headers):
        return {"request": request.model_dump(mode="json", by_alias=True),
                "context": {f.name: getattr(context, f.name) for f in fields(context) if f.name != "assets"},
                "model": model, "upstream": upstream, **self._auth_params(headers)}

    @asynccontextmanager
    async def _request(self, request, context, model, upstream, headers):
        params = self._params(request, context, model, upstream, headers)
        if context.assets is None or not set(self.manifest.media.input + self.manifest.media.output) & {
            "image", "audio", "video", "file",
        }:
            yield params, None
            return
        resolved = {}
        for item in request.model_dump(mode="json").get("input", []):
            # 只有 message / tool_result 的 content 是块列表；reasoning 的是字符串，
            # tool_call 的是 None。直接遍历会拿单个字符/None 去 .get() 而崩。
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                source = block.get("source") or {}
                identity = block.get("asset_id") or (
                    source.get("uri") if source.get("kind") == "object_store" else None
                )
                if identity:
                    asset = context.assets.resolve(identity)
                    resolved[identity] = {"descriptor": asset.descriptor.model_dump(mode="json"), "path": str(asset.path)}
        with tempfile.TemporaryDirectory(prefix="kemo-worker-media-") as temporary:
            output = AssetStore(Path(temporary))
            output_access = output.bind(context.tenant_id, context.subject_id)
            params["assets"] = {"inputs": resolved, "output_root": temporary}
            imported = {}

            async def publish(value):
                if isinstance(value, list):
                    return [await publish(item) for item in value]
                if not isinstance(value, dict):
                    return value
                identity = value.get("asset_id")
                if value.get("type") in {"image", "audio", "video", "file"} and identity and identity not in resolved:
                    if identity not in imported:
                        try:
                            asset = output_access.resolve(identity)
                            if asset.descriptor.purpose != "output":
                                raise ValueError("worker asset is not an output")
                            async def chunks():
                                with asset.path.open("rb") as source:
                                    while chunk := source.read(1024 * 1024):
                                        yield chunk
                            imported[identity] = await context.assets.store_output(
                                filename=asset.descriptor.filename, mime_type=asset.descriptor.mime_type,
                                content=chunks(), checksum_sha256=asset.descriptor.checksum_sha256,
                                metadata={**asset.descriptor.metadata, "request_id": context.request_id},
                            )
                        except (AssetStoreFailure, ValueError, OSError):
                            raise self.worker._worker_error("ADAPTER_INVALID_OUTPUT_ASSET") from None
                    descriptor = imported[identity]
                    value = {**value, "asset_id": descriptor.id, "mime_type": descriptor.mime_type,
                             "checksum_sha256": descriptor.checksum_sha256}
                return {name: await publish(item) for name, item in value.items()}
            yield params, publish

    @staticmethod
    def _auth_params(headers):
        return {"headers": dict(headers), "credential_query": getattr(headers, "query", {}),
                "credential_secrets": getattr(headers, "secrets", ())}

    async def _call(self, method, params):
        values = [value async for value in self._rpc(method, params)]
        if len(values) != 1:
            raise self.worker._worker_error("ADAPTER_WORKER_INVALID_RESULT")
        return values[0]

    @staticmethod
    def _result(value):
        value["usage"] = Usage.model_validate(value.get("usage", {}))
        if value.get("error") is not None:
            value["error"] = ErrorObject.model_validate(value["error"])
        return ProviderResult(**value)

    async def execute(self, request, context, model, upstream, headers):
        async with self._request(request, context, model, upstream, headers) as (params, publish):
            value = await self._call("execute", params)
            return self._result(await publish(value) if publish else value)

    async def stream(self, request, context, model, upstream, headers):
        async with self._request(request, context, model, upstream, headers) as (params, publish):
            async with aclosing(self._rpc("stream", params)) as responses:
                async for value in responses:
                    if publish:
                        value = await publish(value)
                    value["kind"] = ProviderEventKind(value["kind"])
                    if value.get("result"):
                        value["result"] = self._result(value["result"])
                    if value.get("usage") is not None:
                        value["usage"] = Usage.model_validate(value["usage"])
                    if value.get("error") is not None:
                        value["error"] = ErrorObject.model_validate(value["error"])
                    yield ProviderEvent(**value)

    async def embed(self, request, context, model, upstream, headers):
        value = await self._call("embed", self._params(request, context, model, upstream, headers))
        value["embeddings"] = [ProviderEmbedding(**e) for e in value["embeddings"]]
        value["usage"] = Usage.model_validate(value.get("usage", {}))
        return ProviderEmbeddingResult(**value)

    async def rerank(self, request, context, model, upstream, headers):
        value = await self._call("rerank", self._params(request, context, model, upstream, headers))
        value["results"] = [ProviderRerankItem(**e) for e in value["results"]]
        value["usage"] = Usage.model_validate(value.get("usage", {}))
        return ProviderRerankResult(**value)

    async def discover(self, upstream, headers):
        return await self._call("discover", {"upstream": upstream, **self._auth_params(headers)})

    async def list_models(self, upstream, headers):
        return await self.discover(upstream, headers)

    async def describe_model(self, upstream, model, headers):
        return await self._call("describe_model", {"upstream": upstream, "model": model, **self._auth_params(headers)})
