"""Explicit control-plane model tests and capability checks, with metered calls."""
from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing
import hashlib
import json
from pathlib import Path
import re
import secrets
import struct
import time
from uuid import uuid4
import zlib

import jsonschema

from core.models import EmbeddingRequest, KemoRequest, ModelCapabilities, RerankRequest, Usage
from core.provider_contract import ProviderEventKind as Kind, ProviderException, RequestContext
from core.yaml_config import read_yaml
from gateway.domain import Deployment, PublicModel
from gateway.extensions import WorkerAdapter
from gateway.runtime import adapter_modalities
from gateway.store import utc_now
from gateway.transport import upstream_error
from gateway.tracing import document


# Some providers count reasoning and the visible answer against the same budget.
_ANSWER_PROBE_MAX_OUTPUT_TOKENS = 2048


def response_text(result):
    return "\n".join(
        block["text"] for item in result.output if item["type"] == "message"
        for block in item.get("content", []) if block["type"] == "text"
    )


def response_images(result):
    return [block for item in result.output if item["type"] == "message"
            for block in item.get("content", []) if block["type"] == "image" and block.get("asset_id")]


def response_media(result, modality=None):
    return [block for item in result.output if item["type"] == "message"
            for block in item.get("content", [])
            if block["type"] in {"image", "audio", "video", "file"} and block.get("asset_id")
            and (modality is None or block["type"] == modality)]


def probe_image():
    color, rgb = secrets.choice((("red", (255, 0, 0)), ("green", (0, 255, 0)), ("blue", (0, 0, 255))))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    pixels = (b"\x00" + bytes(rgb) * 64) * 64
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
    return color, "data:image/png;base64," + base64.b64encode(png).decode()


class ModelProbe:
    def __init__(self, registry, generation, upstream, credential, deployment, task, *, assets, subject="capability-probe"):
        self.registry, self.generation, self.upstream = registry, generation, upstream
        self.adapter = generation.adapters[upstream.adapter_id]
        self.source = json.loads(upstream.worker_document) if isinstance(self.adapter, WorkerAdapter) else upstream
        self.headers = registry.router.headers(generation, upstream, credential)
        self.credential = credential
        self.deployment, self.task = deployment, task
        self.assets = assets
        self.subject = subject
        self.checks = {}
        self.image_output = task == "llm" and self.adapter.manifest.media.output == ("image",)
        self.primary_check = task if task != "llm" else self.adapter.manifest.probe_operation or (
            "image_generation" if self.image_output else "text"
        )
        self.media_operation = self.primary_check if self.primary_check not in {"llm", "text", "embedding", "rerank"} else None

    def request(self, text="Reply with OK.", generation=None, **fields):
        return KemoRequest.create(
            model=self.deployment.public_model, stream=False,
            input=[{"type": "message", "id": "msg_probe", "role": "user",
                    "content": [{"type": "text", "text": text}]}],
            generation={"max_output_tokens": 128, **(generation or {})}, **fields,
        )

    async def call(self, name, request, *, method="execute", accept, stream_report=None):
        identity = uuid4().hex
        context = RequestContext(
            tenant_id="gateway", subject_id=self.subject, request_id="req_" + identity,
            response_id="resp_" + identity, trace_id=identity,
            assets=self.assets.bind("gateway", self.subject),
        )
        started = self.registry.router.metering.start(
            context, 1, self.deployment, self.upstream, request=request, method=method,
            credential=self.credential, task=self.task,
        )
        started.secrets = getattr(self.headers, "secrets", ())
        call_started = time.perf_counter()
        usage, error, cancelled = Usage(), None, False
        try:
            async with asyncio.timeout(self.upstream.timeout if self.media_operation else min(self.upstream.timeout, 20)):
                if method == "stream":
                    terminal, text = False, False
                    async with aclosing(started.events(self.adapter.stream(
                        request, context, self.deployment.upstream_model, self.source, self.headers,
                    ))) as events:
                        async for event in events:
                            if event.usage is not None:
                                usage = event.usage
                            if event.result is not None:
                                usage = event.result.usage
                                started.response = document(event.result)
                            if event.kind == Kind.TEXT_DELTA:
                                started.text(event.delta)
                            if event.error is not None:
                                raise ProviderException(event.error)
                            if stream_report is not None and event.kind == Kind.TEXT_DELTA and event.delta:
                                if stream_report["first_token_ms"] is None:
                                    stream_report["first_token_ms"] = round((time.perf_counter() - call_started) * 1000)
                                stream_report["preview"] = (stream_report["preview"] + event.delta)[:1000]
                            text |= (event.kind == Kind.TEXT_DELTA and bool(event.delta)
                                     or event.kind in {Kind.AUDIO_DELTA, Kind.MEDIA_COMPLETED}
                                     and self.media_operation is not None)
                            terminal |= event.kind == Kind.COMPLETED
                    result = terminal and text
                    if stream_report is not None:
                        stream_report["usage"] = usage.model_dump(mode="json")
                else:
                    with started.capture():
                        result = await getattr(self.adapter, method)(
                            request, context, self.deployment.upstream_model, self.source, self.headers,
                        )
                    usage = result.usage
                    started.response = document(result)
                    if method == "execute" and result.error is not None:
                        raise ProviderException(result.error)
                supported = accept(result)
                self.registry.router.record_credential(self.generation, self.upstream, self.credential)
                self.checks[name] = {"status": "supported" if supported else "unknown",
                                     "reason": "response-confirmed" if supported else "response-not-confirmed"}
                return result if supported else None
        except ProviderException as exc:
            error = exc.error
            self.registry.router.record_credential(self.generation, self.upstream, self.credential, error)
            self.checks[name] = {
                "status": "unsupported" if error.code == "CAPABILITY_ERROR" or error.provider_status in {400, 404, 415, 422} else "unknown",
                "reason": error.code, "provider_status": error.provider_status,
            }
        except TimeoutError:
            error = upstream_error(code="UPSTREAM_TIMEOUT").error
            self.registry.router.record_credential(self.generation, self.upstream, self.credential, error)
            self.checks[name] = {"status": "unknown", "reason": "PROVIDER_TIMEOUT"}
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self.registry.router.metering.finish(
                context, 1, started, self.deployment, usage, error=error, cancelled=cancelled,
                upstream=self.upstream, task=self.task,
            )

    async def metadata(self, caps):
        if not self.adapter.manifest.discovery:
            return {}
        try:
            async with asyncio.timeout(min(self.upstream.timeout, 20)):
                raw = await self.adapter.describe_model(
                    self.source, self.deployment.upstream_model, self.headers,
                )
            limits = raw.get("limits", {})
            declared = [effort for effort in raw.get("reasoning_efforts", [])
                        if self.checks.get("reasoning." + effort, {}).get("status") != "unsupported"]
            if declared and self.adapter.manifest.reasoning_returns:
                reasoning = caps.setdefault("reasoning", {
                    "supported": True, "efforts": [],
                    "returns": list(self.adapter.manifest.reasoning_returns),
                })
                for effort in declared:
                    if effort not in reasoning["efforts"]:
                        reasoning["efforts"].append(effort)
                    if self.checks.get("reasoning." + effort, {}).get("status") != "supported":
                        self.checks["reasoning." + effort] = {"status": "declared", "reason": "upstream-metadata"}
            self.checks["limits"] = {"status": "declared" if limits else "unknown",
                                     "reason": "upstream-metadata" if limits else "metadata-not-provided"}
            return limits
        except (ProviderException, TimeoutError, ValueError, TypeError):
            self.checks["limits"] = {"status": "unknown", "reason": "metadata-unavailable"}
            return {}

    async def basic(self):
        if self.task == "embedding":
            request = EmbeddingRequest(
                protocol_version="2.0", request_id="req_" + uuid4().hex, model=self.deployment.public_model,
                input_type="document", inputs=[{"id": "probe", "text": "hello"}],
            )
            return await self.call("embedding", request, method="embed",
                                   accept=lambda value: bool(value.embeddings) and bool(value.embeddings[0].vector))
        if self.task == "rerank":
            request = RerankRequest(
                protocol_version="2.0", request_id="req_" + uuid4().hex, model=self.deployment.public_model,
                query="hello", documents=[{"id": "one", "text": "hello"}, {"id": "two", "text": "goodbye"}],
            )
            return await self.call("rerank", request, method="rerank", accept=lambda value: bool(value.results))
        if self.image_output:
            image = {"type": "image", "mime_type": "image/png", "source": {
                "kind": "data_url", "uri": probe_image()[1],
            }} if self.primary_check == "image_edit" else None
            return await self.call(
                self.primary_check, self.image_request(image),
                accept=lambda value: value.status == "completed" and bool(response_images(value)),
            )
        if self.media_operation:
            request = await self.media_request()
            def confirmed(value):
                if value.status != "completed":
                    return False
                if self.primary_check == "audio_transcription":
                    sample = read_yaml(Path(__file__).with_name("probe_samples") / "manifest.yaml")["samples"]["audio"]
                    return bool(re.search(sample["answer_pattern"], response_text(value), re.IGNORECASE))
                modality = {"speech_generation": "audio", "speech_to_speech": "audio",
                            "video_generation": "video", "file_generation": "file"}[self.primary_check]
                blocks = response_media(value, modality)
                if not blocks:
                    return False
                access = self.assets.bind("gateway", self.subject)
                for block in blocks:
                    asset = access.resolve(block["asset_id"])
                    if self.primary_check == "file_generation" and b"KEMO-FILE-5821" not in asset.path.read_bytes():
                        return False
                return True
            return await self.call(self.primary_check, request, accept=confirmed)
        return await self.call(
            "text", self.request(generation={"max_output_tokens": _ANSWER_PROBE_MAX_OUTPUT_TOKENS}),
            accept=lambda value: value.status == "completed" and bool(response_text(value)),
        )

    async def sample_block(self, modality):
        root = Path(__file__).with_name("probe_samples")
        sample = read_yaml(root / "manifest.yaml")["samples"][modality]
        data = (root / sample["filename"]).read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        async def chunks():
            yield data
        asset = await self.assets.store_input(
            tenant_id="gateway", subject_id=self.subject,
            filename=sample["filename"], mime_type=sample["mime_type"], chunks=chunks(),
            metadata={"probe_sample": sample["id"]},
            idempotency_key=f'probe:{sample["id"]}:{checksum}', checksum_sha256=checksum,
        )
        block = {"type": modality, "mime_type": sample["mime_type"], "asset_id": asset.id}
        if modality == "file":
            block["filename"] = sample["filename"]
        return sample, block

    async def media_request(self):
        operation = self.primary_check
        output = {"modalities": ["text"]}
        text = "Say hello."
        if operation in {"speech_generation", "speech_to_speech"}:
            output = {"modalities": ["audio"], "audio": {"format": "wav", "voice": "default"}}
        elif operation == "video_generation":
            text = "A small blue square on a white background, static camera."
            output = {"modalities": ["video"], "video": {"format": "mp4", "duration_seconds": 4}}
        elif operation == "file_generation":
            text = "Create a downloadable UTF-8 text file containing exactly KEMO-FILE-5821."
            output = {"modalities": ["text", "file"], "file": {"filename": "probe.txt", "mime_type": "text/plain"}}
        request = self.request(text, output=output, metadata={
            "capability": "conversation" if operation == "file_generation" else operation,
        })
        if operation in {"audio_transcription", "speech_to_speech"}:
            sample, block = await self.sample_block("audio")
            value = request.model_dump(mode="json")
            value["input"][0]["content"] = [{"type": "text", "text":
                "Repeat the attached recording." if operation == "speech_to_speech" else sample["prompt"]}, block]
            request = KemoRequest.model_validate(value)
        return request

    def image_request(self, image=None):
        operation = "image_edit" if image is not None else "image_generation"
        request = self.request(
            "Draw a small blue square on a white background." if image is None else
            "Change this image to a red square on a white background.",
            metadata={"capability": operation},
            output={"modalities": ["image"], "image": {"format": "png", "size": "1024x1024"}},
        )
        if image is not None:
            value = request.model_dump(mode="json")
            value["input"][0]["content"].append(image)
            request = KemoRequest.model_validate(value)
        return request

    async def test(self, *, first_token=False):
        started = time.perf_counter()
        streaming_available = self.adapter.manifest.streaming
        if self.adapter.manifest.capability_discovery:
            caps = await self.upstream_capabilities()
            streaming_available = caps.streaming
            if self.task == "llm":
                operations = caps.extensions.get("operations", {})
                def supports(name):
                    value = operations.get(name)
                    return value is True or isinstance(value, dict) and value.get("supported") is True
                if "image" in caps.output_modalities and "text" not in caps.output_modalities:
                    self.image_output = True
                    self.primary_check = "image_generation" if supports("image_generation") else "image_edit"
                elif "text" not in caps.output_modalities:
                    self.primary_check = next((name for name in (
                        "speech_generation", "speech_to_speech", "video_generation",
                    ) if supports(name)), "file_generation" if "file" in caps.output_modalities else "text")
                elif "text" not in caps.input_modalities and supports("audio_transcription"):
                    self.primary_check = "audio_transcription"
                self.media_operation = self.primary_check if self.primary_check != "text" else None
        streaming = first_token and self.task == "llm" and streaming_available and not self.media_operation
        stream_report = {"first_token_ms": None, "preview": ""}
        if streaming:
            result = await self.call(
                "text", self.request().model_copy(update={"stream": True}),
                method="stream", accept=bool, stream_report=stream_report,
            )
        else:
            result = await self.basic()
        check = self.checks[self.primary_check]
        report = {**check, "latency_ms": round((time.perf_counter() - started) * 1000)}
        if first_token:
            report.update(streaming=streaming, first_token_ms=stream_report["first_token_ms"])
        if result is not None:
            if streaming:
                report.update(stream_report)
            else:
                report["usage"] = result.usage.model_dump(mode="json")
            if self.task == "llm":
                if not streaming:
                    report["preview"] = response_text(result)[:1000]
                    if self.image_output:
                        report["output_images"] = response_images(result)
                    if self.media_operation:
                        report["output_media"] = response_media(result)
            elif self.task == "embedding":
                report["dimensions"] = len(result.embeddings[0].vector)
            else:
                report["result_count"] = len(result.results)
        return report

    async def run(self):
        if self.adapter.manifest.capability_discovery:
            caps = await self.upstream_capabilities()
            value = caps.model_dump(mode="json")
            for name in ("protocol_version", "model", "provider_id", "provider_model", "task"):
                value.pop(name)
            self.checks["capabilities"] = {"status": "declared", "reason": "upstream-capabilities"}
            model = PublicModel(
                id=self.deployment.public_model, task=caps.task, capabilities=value, verification="declared",
                evidence=json.dumps({"source": "upstream-capabilities", "upstream_id": self.upstream.id,
                                     "upstream_model": self.deployment.upstream_model, "checks": self.checks}),
            )
            return model, {"model": model.id, "verification": model.verification,
                           "source": "upstream-capabilities", "checks": self.checks}
        caps = {"input_modalities": ["text"], "output_modalities": ["text"], "streaming": False}
        result = await self.basic()
        if self.task == "embedding":
            if result is None:
                raise upstream_error(code="EMBEDDING_PROBE_FAILED")
            dimensions = len(result.embeddings[0].vector)
            caps.update(output_modalities=[], embedding={
                "input_types": list(self.adapter.manifest.embedding_input_types),
                "default_dimensions": dimensions,
                "supported_dimensions": [dimensions], "max_batch_size": 1,
                "normalization": self.adapter.manifest.embedding_normalization,
            })
        elif self.task == "rerank":
            if result is None:
                raise upstream_error(code="RERANK_PROBE_FAILED")
            caps.update(output_modalities=[], rerank={"max_documents": 2})
        elif self.image_output:
            caps["output_modalities"] = ["image"]
            self.checks["output.image"] = dict(self.checks["image_generation"])
            operations = caps.setdefault("extensions", {}).setdefault("operations", {})
            operations["image_generation"] = result is not None
            if result is not None and "image" in self.adapter.manifest.media.input:
                source = response_images(result)[0]
                edited = await self.call(
                    "image_edit", self.image_request(source),
                    accept=lambda value: value.status == "completed" and bool(response_images(value)),
                )
                operations["image_edit"] = edited is not None
                if edited is not None:
                    caps["input_modalities"].append("image")
        elif self.media_operation:
            if self.primary_check == "audio_transcription":
                caps["input_modalities"] = ["text", "audio"]
            else:
                modality = {"speech_generation": "audio", "speech_to_speech": "audio",
                            "video_generation": "video", "file_generation": "file"}[self.primary_check]
                caps["output_modalities"] = ["text", "file"] if modality == "file" else [modality]
                self.checks["output." + modality] = dict(self.checks[self.primary_check])
                if self.primary_check == "speech_to_speech":
                    caps["input_modalities"].append("audio")
            if self.primary_check != "file_generation":
                caps.setdefault("extensions", {}).setdefault("operations", {})[self.primary_check] = result is not None
            if result is not None and self.adapter.manifest.streaming:
                caps["streaming"] = bool(await self.call(
                    "streaming", (await self.media_request()).model_copy(update={"stream": True}),
                    method="stream", accept=bool,
                ))
            # A successful generation says nothing about optional media inputs.
            # Verify file/PDF and image understanding only for text-capable adapters.
            if result is not None and "text" in self.adapter.manifest.media.output and self.primary_check == "file_generation":
                await self.media("file", caps)
        else:
            if result is not None:
                await self.llm(caps)
            modalities = adapter_modalities(self.adapter)
            for modality in ("audio", "video", "file"):
                if modality not in modalities["input"]:
                    self.checks[modality] = {"status": "unsupported", "reason": "adapter-not-implemented"}
                elif result is None:
                    self.checks[modality] = {"status": "unknown", "reason": "basic-test-failed"}
                else:
                    await self.media(modality, caps)
            for modality in ("image", "audio", "video", "file"):
                self.checks["output." + modality] = {
                    "status": "unknown" if modality in modalities["output"] else "unsupported",
                    "reason": "sample-required" if modality in modalities["output"] else "adapter-not-implemented",
                }
        caps["limits"] = await self.metadata(caps)
        supported = self.checks.get(self.primary_check, {}).get("status") == "supported"
        model = PublicModel(
            id=self.deployment.public_model, task=self.task, capabilities=caps,
            verification="verified" if supported else "unknown",
            verified_at=utc_now() if supported else None,
            evidence=json.dumps({"source": "registration-probe", "upstream_id": self.upstream.id,
                                 "upstream_model": self.deployment.upstream_model, "checks": self.checks}),
        )
        return model, {"model": model.id, "verification": model.verification, "checks": self.checks}

    async def upstream_capabilities(self):
        async with asyncio.timeout(min(self.upstream.timeout, 20)):
            value = await self.adapter.describe_model(self.source, self.deployment.upstream_model, self.headers)
        caps = ModelCapabilities.model_validate(value["capabilities"])
        if self.task is not None and caps.task != self.task:
            raise upstream_error(code="KEMO_CAPABILITIES_TASK_MISMATCH", retryable=False)
        self.task = caps.task
        self.registry.validate_declaration(self.adapter, caps, self.upstream)
        return caps

    async def media(self, modality, caps):
        sample, block = await self.sample_block(modality)
        operation = sample.get("operation")
        document = self.request(
            sample["prompt"], generation={"max_output_tokens": _ANSWER_PROBE_MAX_OUTPUT_TOKENS},
            metadata={"capability": operation} if operation else {},
        ).model_dump(mode="json")
        document["input"][0]["content"].append(block)
        result = await self.call(
            modality, KemoRequest.model_validate(document),
            accept=lambda value: value.status == "completed" and bool(
                re.search(sample["answer_pattern"], response_text(value), re.IGNORECASE | re.DOTALL)),
        )
        self.checks[modality]["sample_id"] = sample["id"]
        if result is not None:
            caps["input_modalities"].append(modality)
            if operation:
                caps.setdefault("extensions", {}).setdefault("operations", {})[operation] = True

    async def llm(self, caps):
        manifest = self.adapter.manifest
        if self.adapter.manifest.streaming:
            caps["streaming"] = bool(await self.call(
                "streaming", self.request().model_copy(update={"stream": True}), method="stream", accept=bool,
            ))
        if manifest.tools:
            tool = {
                "type": "function", "name": "kemo_capability_probe", "description": "Return the probe value.",
                "parameters": {"type": "object", "properties": {"value": {"type": "string"}},
                               "required": ["value"], "additionalProperties": False}, "strict": False,
            }
            def single(value):
                return any(item["type"] == "tool_call" and item.get("name") == "kemo_capability_probe"
                           and item.get("arguments") == {"value": "ok"} for item in value.output)

            result = await self.call(
                "tools", self.request(
                    "Call kemo_capability_probe with value ok.",
                    tools=[tool],
                    tool_choice={"mode": "auto"}, parallel_tool_calls=False,
                ),
                accept=single,
            )
            if result is not None:
                modes = ["auto", "none"]
                named = await self.call(
                    "tools.tool_choice.named", self.request(
                        "Call kemo_capability_probe with value ok.",
                        tools=[tool], tool_choice={"mode": "named", "name": "kemo_capability_probe"},
                        parallel_tool_calls=False,
                    ),
                    accept=single,
                )
                if named is not None:
                    modes.append("named")
                caps["tools"] = {"function_calling": True, "parallel_calls": False,
                                 "tool_choice_modes": modes}
                parallel = await self.call(
                    "tools.parallel_calls", self.request(
                        "Call kemo_capability_probe twice in the same response: once with value first, "
                        "and once with value second.",
                        tools=[tool], tool_choice={"mode": "auto"}, parallel_tool_calls=True,
                    ),
                    accept=lambda value: all(any(
                        item["type"] == "tool_call" and item.get("name") == "kemo_capability_probe"
                        and item.get("arguments") == {"value": expected} for item in value.output
                    ) for expected in ("first", "second")),
                )
                caps["tools"]["parallel_calls"] = parallel is not None
        if manifest.structured_output:
            schema = {"type": "object", "properties": {"ok": {"type": "boolean", "const": True}},
                      "required": ["ok"], "additionalProperties": False}
            def valid_json(result):
                try:
                    jsonschema.validate(json.loads(response_text(result)), schema)
                    return True
                except (ValueError, jsonschema.ValidationError):
                    return False
            result = await self.call("structured_output", self.request(
                'Return JSON with ok set to true.',
                structured_output={"type": "json_schema", "schema_name": "kemo_probe", "schema": schema},
            ), accept=valid_json)
            if result is not None:
                caps["structured_output"] = {"supported": True, "strict": False, "schema_subset": ["json_schema"]}
        if "image" in manifest.media.input:
            color, uri = probe_image()
            request = self.request("What color is this square? Reply with one lowercase color word.")
            document = request.model_dump(mode="json")
            document["input"][0]["content"].append({
                "type": "image", "mime_type": "image/png", "source": {"kind": "data_url", "uri": uri},
            })
            if await self.call("vision", KemoRequest.model_validate(document),
                               accept=lambda value: bool(re.search(r"\b" + color + r"\b", response_text(value).lower()))):
                caps["input_modalities"].append("image")
                caps["extensions"] = {"operations": {"vision": True}}
        if manifest.reasoning_returns:
            efforts = []
            candidates = self.upstream.profile.get("reasoning_effort_map", manifest.reasoning_levels)
            for effort in candidates:
                result = await self.call(
                    "reasoning." + effort,
                    self.request(
                        "A farmer has 17 sheep. All but 9 run away. Then he buys twice as many as remain, "
                        "and sells one third of the total. Explain each step, then give the final count.",
                        generation={"max_output_tokens": 1024},
                        reasoning={"enabled": True, "effort": effort, "return": "auto"},
                    ),
                    accept=lambda value: bool(value.usage.reasoning_tokens) or any(
                        item["type"] == "reasoning" for item in value.output),
                )
                if result is not None:
                    efforts.append(effort)
            if efforts:
                caps["reasoning"] = {
                    "supported": True, "efforts": efforts,
                    "returns": list(manifest.reasoning_returns),
                    "summary": "summary" in manifest.reasoning_returns,
                }
