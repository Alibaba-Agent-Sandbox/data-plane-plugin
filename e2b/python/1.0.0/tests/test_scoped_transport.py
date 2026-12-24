# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Exercise the public client and instance views across real local HTTP connections."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import logging
from threading import Thread

import pytest
from alibabacloud_credentials.client import Client as CredentialClient
from alibabacloud_credentials.models import Config

from agent_sandbox_sdk import AgentSandbox, ApiClient, ConnectionConfig, models
from agent_sandbox_e2b import E2BPlugin


def credential(name):
    return CredentialClient(Config(type="access_key", access_key_id=name, access_key_secret="signing-fixture"))


@contextmanager
def listener(respond):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def request(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.command, self.path, self.headers))
            status, headers, body = respond(self.command, self.path, self.headers, len(calls))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Acs-Request-Id", f"request-{len(calls)}")
            self.send_header("X-View", "first")
            self.send_header("X-View", "second")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        do_GET = do_POST = do_DELETE = request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            worker.join()


def run(value):
    return asyncio.run(value) if inspect.isawaitable(value) else value


def error_response(*args):
    return 403, {}, {"code": "Denied", "message": "fixture"}


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_cloud_and_bound_envd_and_metrics_bypass_proxy(asynchronous, monkeypatch, caplog):
    # E2B caches pools by shard and proxy option. Pools constructed while
    # the test proxy is in os.environ must stay local to this test.
    from e2b.api import client_async, client_sync
    api = client_async if asynchronous else client_sync
    monkeypatch.setattr(api, "_transports", {})
    monkeypatch.setattr(api, "_httpx_transports", {})

    def respond(method, path, headers, count):
        sandbox = {"sandboxId": "instance", "teamId": "t", "domain": "example.test",
                   "state": "running", "onTimeout": "kill", "autoResume": False}
        if path.endswith("/connect"):
            sandbox.update(envdVersion="0.6.1", accessToken="instance-secret")
        if path == "/health":
            return 204, {}, None
        if path.endswith("/metrics"):
            return 200, {}, []
        if path.endswith("/List"):
            return 200, {"Content-Type": "application/json"}, {"processes": []}
        return 200, {}, {"code": "OK", "message": "", "sandbox": sandbox}

    with listener(respond) as (origin, calls), listener(error_response) as (proxy, proxy_calls):
        for key in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(key, proxy)
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(key, "")
        sdk = AgentSandbox(api_url=origin, credential=credential("primary"), sandbox_url=origin,
                           data_plane=E2BPlugin())
        view = sdk.with_options(proxy="", debug=True)
        family = view.AsyncSandbox if asynchronous else view.Sandbox
        handle = run(family.connect("instance", team_id="t", api_headers={"X-Instance": "original"}))
        with caplog.at_level(logging.WARNING):
            scoped = handle.with_options(api_headers={"X-Once": "yes"})
            assert run(scoped.get_info()).state == "running"
            assert run(scoped.is_running())
            assert run(scoped.commands.list()) == []
            assert run(scoped.get_metrics(api_url=origin, api_key="team-secret", proxy="")) == []
            assert run(handle.get_info()).state == "running"
            assert run(scoped.get_metrics(debug=True)) == []
        assert not proxy_calls and len(calls) == 6
        assert calls[1][2]["X-Once"] == "yes" and calls[1][2]["X-Instance"] == "original"
        assert calls[-1][2]["X-Once"] is None
        assert calls[2][2]["X-Access-Token"] == "instance-secret" and calls[2][2]["X-API-Key"] is None
        assert calls[3][2]["X-Access-Token"] == "instance-secret" and calls[4][2]["X-API-Key"] == "team-secret"
        logs = [r.getMessage() for r in caplog.records if r.name in ("agent_sandbox_sdk.http", "agent_sandbox_e2b.http")]
        assert len(logs) == 5 and all("secret" not in line and "/health" not in line for line in logs)
        with pytest.raises(ValueError, match="sandbox ID"):
            handle.with_options(api_url=proxy, credential=credential("secondary"))


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_envd_on_same_authority_never_uses_control_defaults(asynchronous):
    def respond(method, path, headers, count):
        return (204, {}, None) if path == "/health" else error_response()

    with listener(respond) as (endpoint, captures):
        api = ApiClient(ConnectionConfig(api_url=endpoint, api_key="control-only"))
        view = api.with_headers({"X-Bound": "control"}).with_cookies({"control": "secret"})
        client = AgentSandbox(endpoint=endpoint, api_client=view, credential=credential("local"),
                              data_plane=E2BPlugin(envd_url=endpoint, envd_version="0.6.1"))
        metadata = models.ApiMetadata(status_code=200, headers={})
        info = models.SandboxConnectionInfo(
            api_metadata=metadata, state="running", on_timeout="kill", auto_resume=False,
            sandbox_id="fixture", team_id="team", access_token="instance-token", domain="sandbox.example",
            traffic_access_token="traffic-only")
        receipt = models.SandboxConnectionResult(
            api_metadata=metadata, sandbox=info, code="OK", message="", request_id="fixture")
        cls = client.AsyncSandbox if asynchronous else client.Sandbox
        sb = cls(connection=receipt)
        assert run(sb.is_running())
        (_, _, headers), = captures
        assert headers["X-Access-Token"] == "instance-token"
        assert all(headers[name] is None for name in ("X-Bound", "Cookie", "Authorization", "X-API-Key"))
