# E2B plugin ownership

Status: implemented

## Problem

[Issue 4](https://github.com/Alibaba-Agent-Sandbox/data-plane-plugin/issues/4) tracks the duplicate guest client. The original package relied on the host to resolve envd endpoints and read the service version.

## Decision

The Python E2B 1.0.0 package owns version discovery, protocol configuration, file metadata, signed URLs, native clients, Git and MCP helpers. It uses a dedicated instance credential and never performs a lifecycle request.

## API Design

E2BPlugin accepts optional envd_url, envd_direct_url and envd_version. Use the verified route or explicit addresses. Resolve version from the receipt, explicit fallback or a bounded health read. A bound reconnect applies its per-call timeout to the version probe, capped at five seconds. Future data requests retain their configured default. Offline bindings perform no read. Each handle and view gets a fresh lazy session.

## Alternatives considered

Delegating to a built-in E2B adapter in the host would require host updates for guest protocol changes. An automatic fallback on other templates would contact a service the caller did not select.

## Dependencies

The [host extension](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/issues/188) provides connection facts and preparation hooks. Pin the tested source since an older SDK wheel has the same package version. The plugin depends on E2B 2.51.0, pyqwest, packaging and HTTPX.

## Test Strategy

Install a wheel outside the checkout. Check sync and async requests, streams, version discovery, direct and shared routes, credential separation, control-only defaults, custom handles and native types. Live guest checks require a separately authorized instance.

## Acceptance criteria

Selection exposes the protocol directly on the handle. Unselected clients make no guest requests. A missing route or version cannot silently switch protocols or prevent instance management. Package installation and cloud service availability are verified separately.
