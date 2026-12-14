# DeepSeek Chat context fidelity (development preview)

This branch does not enable replay for existing routes. The paired change is
[kemo-agent's dots branch](https://github.com/kesepain-KE/kemo-agent/tree/dots).
No Kemo 2.0 vendor artifact or public version is changed.

In an isolated test catalog only, the OpenAI Chat upstream must explicitly set
`thinking_mode: true` and `native_replay: true`. The public model must declare
reasoning content and `capabilities.extensions.kemo_context_fidelity: {version: 1}`.
The client starts with a version-1 extension and empty turns; later requests
must echo the route scope and map typed reasoning/messages/calls to the original
native IDs. The scope binds catalog revision, selected deployment/model,
credential and caller. It is deliberately invalidated by an incompatible
catalog change. The same persisted vault, catalog and caller retain the scope
across a Gateway restart. Failover does not silently move a native
history to another authentication scope. Do not reuse a scope across sessions
or clients.

Complete thinking/text/tool groups are encoded in a single native assistant
message. An upstream explicitly returning an empty string is encoded with
that same empty string; absence or null is never manufactured as an empty
response field for tool continuation. Only matched tool results are forwarded, with exact native call IDs
and verified raw arguments. Stream and non-stream routes share terminal
classification. Unknown/missing finish reasons and empty tool terminals are
not processed as successful completion. The system has no task-completion judge.

Native requests suppress raw attempt body traces. The authenticated protocol
owner still gets its typed response. No signed, encrypted, provider-native
compaction, or cross-model replay support is advertised.

To test locally without keys:
```sh
python -m pytest -q tests/gateway/test_builtin_adapters.py tests/gateway/test_console_operations.py tests/gateway/test_context_fidelity_task_loop.py
```

Rollback: disable the opt-in upstream/profile and capability together; use a new
legacy run without native replay. Do not reuse live native scopes after rollback
or treat disabling replay as preserving an active thinking chain.

## Scoped routing and admission

A continuation matches the original deployment and credential against the full
candidate set, not the first `max_attempts` paths. Existing route priority,
weighted ordering, credential health, cooldown recovery and deployment RPM
still apply. A valid scope with a cooling route cannot spill into another path;
a stale or unknown scope is rejected before admission and transport.

Native admission reserves against the unique deployments in the bounded plan
and the number of paths that plan can actually consider. The existing
conservative pricing and TPM calculations, response-ID idempotency and
settlement stay in KeyService. Unmatched or capped-out routes are not priced
for native requests. Requests without the extension retain their admission
and retry policy. The public envelope and HMAC identity are unchanged.
