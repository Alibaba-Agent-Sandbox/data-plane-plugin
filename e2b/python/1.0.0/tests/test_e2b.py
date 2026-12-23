"""Local HTTP endpoints for the control gateway, file API and Connect RPC."""

import asyncio
import inspect
import json
import struct
import threading
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from agent_sandbox_sdk import AgentSandbox, DataConnectionUnavailable
from alibabacloud_credentials.client import Client as CredentialClient
from alibabacloud_credentials.models import Config
from e2b import SandboxException
from e2b.sandbox_async.filesystem.filesystem import Filesystem as AsyncFilesystem
from e2b.sandbox_sync.filesystem.filesystem import Filesystem

from agent_sandbox_e2b import AsyncE2BSandbox, E2BPlugin, E2BSandbox


SANDBOXES = "/pop/2026-12-15/teams/team/sandboxes"
CONNECT = SANDBOXES + "/owned/action/connect"


def frame(flags, payload):
    data = json.dumps(payload).encode()
    return struct.pack(">BI", flags, len(data)) + data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, status=200, kind="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        if status == 307:
            self.send_header("Location", self.server.state.control + "/redirected")
        if self.path == "/health" and self.server.state.health_version:
            self.send_header("X-Envd-Version", self.server.state.health_version)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", f"request-{len(self.server.state.calls)}")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))
        parts = []
        while size := int(self.rfile.readline().split(b";", 1)[0], 16):
            parts.append(self.rfile.read(size))
            self.rfile.readline()
        self.rfile.readline()
        return b"".join(parts)

    def handle_request(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        body = self.read_body()
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.state.calls.append((self.command, path, headers, body))
        if self.server.is_control != path.startswith(SANDBOXES):
            return self.reply({"message": "wrong endpoint"}, 400)
        if self.server.is_control:
            if "Credential=local-example" not in headers.get("authorization", "") or "x-api-key" in headers:
                return self.reply({"message": "missing POP signature"}, 401)
            envelope = {"code": "OK", "message": "success", "requestId": f"request-{len(self.server.state.calls)}"}
            if self.command == "DELETE" and path == SANDBOXES + "/owned":
                return self.reply(envelope)
            if path not in (SANDBOXES, CONNECT):
                return self.reply({}, 404)
            self.server.state.generation += 1
            receipt = {
                "sandboxId": "owned", "teamId": "team", "state": "running",
                "autoResume": False, "onTimeout": "kill", "domain": "local.example",
                "trafficAccessToken": "ports-only", "accessToken": f"instance-{self.server.state.generation}",
            }
            if self.server.state.envd:
                receipt["envdVersion"] = "0.6.1"
            return self.reply({**envelope, "sandbox": receipt})
        if headers.get("x-access-token") != f"instance-{self.server.state.generation}":
            return self.reply({"message": "missing instance token"}, 401)
        if path == "/health":
            return self.reply(b"", 307 if self.server.state.redirect else 204)
        if path == "/files":
            filename = parse_qs(parsed.query)["path"][0]
            if self.command == "GET":
                return self.reply(self.server.state.files[filename], kind="application/octet-stream")
            if self.headers.get_content_type() == "multipart/form-data":
                mime = f"Content-Type: {self.headers['content-type']}\r\n\r\n".encode() + body
                body = next(BytesParser(policy=policy.default).parsebytes(mime).iter_parts()).get_payload(decode=True)
            self.server.state.files[filename] = body
            return self.reply([{"name": "test.txt", "path": filename, "type": "file"}])
        if path == "/process.Process/Start":
            return self.reply(b"".join([
                frame(0, {"event": {"start": {"pid": 10}}}),
                frame(0, {"event": {"data": {"stdout": "cmVhZHk="}}}),
                frame(0, {"event": {"end": {"exitCode": 0}}}),
                frame(2, {}),
            ]), kind="application/connect+json")
        return self.reply({}, 404)

    do_POST = do_DELETE = do_GET = handle_request


@pytest.fixture
def peer():
    control = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    data = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    data.origin = f"http://127.0.0.1:{data.server_port}"
    data.control = f"http://127.0.0.1:{control.server_port}"
    data.envd = True
    data.health_version = None
    data.redirect = False
    data.files = {}
    data.calls = []
    data.generation = 0
    workers = []
    for server in (control, data):
        server.state = data
        server.is_control = server is control
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        workers.append(worker)
        worker.start()
    try:
        yield data
    finally:
        for server, worker in zip((control, data), workers):
            server.shutdown()
            worker.join()
            server.server_close()


def cloud(peer, **options):
    credential = CredentialClient(Config(type="access_key", access_key_id="local-example",
                                         access_key_secret="local-signing-fixture"))
    return AgentSandbox(endpoint=peer.control, credential=credential, api_headers={"X-Local": "control-header"},
                        request_timeout=3, retries=0, proxy="", **options)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_public_roundtrip(peer, asynchronous, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "ambient-key")
    monkeypatch.setenv("E2B_SANDBOX_URL", "https://unused.invalid")
    client = cloud(peer, data_plane=E2BPlugin(), sandbox_url=peer.origin)
    resource = client.AsyncSandbox if asynchronous else client.Sandbox

    async def call(value):
        return await value if inspect.isawaitable(value) else value

    async def workflow():
        sb = await call(resource.create(template_id="base", team_id="team"))
        assert isinstance(sb, AsyncE2BSandbox if asynchronous else E2BSandbox)
        assert (sb.sandbox_id, sb.team_id, sb.result.request_id) == ("owned", "team", "request-1")
        assert isinstance(sb.files, AsyncFilesystem if asynchronous else Filesystem)
        assert sb.files is sb.files and sb.pty is sb.pty and sb.git is sb.git
        assert not hasattr(sb.data, "kill")
        assert sb.connection_config.api_key is None
        assert sb.envd_api_url == sb.envd_direct_url == peer.origin
        assert sb.download_url("/tmp/test.txt").startswith(peer.origin + "/files?")
        assert sb.upload_url("/tmp/test.txt").startswith(peer.origin + "/files?")
        assert len(peer.calls) == 1
        await call(sb.files.write("/tmp/test.txt", "hello"))
        assert await call(sb.files.read("/tmp/test.txt")) == "hello"
        result = await call(sb.commands.run("printf ready"))
        assert (result.exit_code, result.stdout) == (0, "ready")
        original = sb.files
        assert await call(sb.connect()) is sb and sb.files is not original
        assert sb.result.request_id == "request-5"
        assert await call(sb.is_running()) is True
        view = sb.with_options(request_timeout=1)
        assert view.connection_config.request_timeout == 1
        assert view.files is not sb.files
        await call(view.aclose() if asynchronous else view.close())
        with pytest.raises(DataConnectionUnavailable, match="closed"):
            _ = view.commands
        await call(sb.files.write("/tmp/test.txt", b"data\x00\xff", use_octet_stream=True))
        assert await call(sb.files.read("/tmp/test.txt", format="bytes")) == b"data\x00\xff"
        assert (await call(sb.kill())).request_id == "request-9"
        with pytest.raises(DataConnectionUnavailable, match="closed"):
            _ = sb.files

    asyncio.run(workflow())
    assert [(method, route) for method, route, _, _ in peer.calls] == [
        ("POST", SANDBOXES), ("POST", "/files"), ("GET", "/files"),
        ("POST", "/process.Process/Start"), ("POST", CONNECT),
        ("GET", "/health"), ("POST", "/files"), ("GET", "/files"), ("DELETE", SANDBOXES + "/owned"),
    ]
    assert json.loads(peer.calls[0][-1]) == {"templateId": "base"}
    assert [headers["x-acs-action"] for _, path, headers, _ in peer.calls if path.startswith(SANDBOXES)] == [
        "CreateSandbox", "ConnectSandbox", "DeleteSandbox",
    ]
    assert json.loads(peer.calls[3][-1][5:])["process"]["args"][-1] == "printf ready"
    for index, (_, path, headers, _) in enumerate(peer.calls):
        origin = peer.control if path.startswith(SANDBOXES) else peer.origin
        assert headers["host"] == urlsplit(origin).netloc
        assert "ports-only" not in headers.values() and "ambient-key" not in headers.values()
        if path.startswith(SANDBOXES):
            assert headers["x-acs-version"] == "2026-12-15" and headers["x-acs-date"]
            assert headers["authorization"].startswith("ACS3-HMAC-SHA256 Credential=local-example,")
            assert "SignedHeaders=" in headers["authorization"]
            assert "x-access-token" not in headers and headers["x-local"] == "control-header"
        else:
            assert headers["x-access-token"] == ("instance-1" if index < 4 else "instance-2")
            assert headers["e2b-sandbox-id"] == "owned" and headers["e2b-sandbox-port"] == "49983"
            assert not headers.keys() & {"x-api-key", "authorization", "x-local"}


def test_explicit_plugin_does_not_leak_to_control_only_handles(peer):
    client = cloud(peer, data_plane=None)
    control = client.Sandbox.create(template_id="base", team_id="team")
    assert not hasattr(control, "files")
    with client.Sandbox.connect(control.sandbox_id, team_id="team", data_plane=E2BPlugin(),
                                envd_url=peer.origin, envd_direct_url=peer.origin) as attached:
        assert attached.is_running() and not hasattr(control, "commands")
    assert [row[0] for row in peer.calls] == ["POST", "POST", "GET"]
    control.kill()


@pytest.mark.parametrize("envd", [True, False])
def test_missing_service_or_unconfirmed_route_keeps_control_handle(peer, envd):
    peer.envd = envd
    client = cloud(peer, data_plane=E2BPlugin())
    sb = client.Sandbox.create(template_id="base", team_id="team", envd_url=None if envd else peer.origin)
    with pytest.raises(DataConnectionUnavailable, match="envd_url" if envd else "envd_version"):
        _ = sb.files
    assert sb.sandbox_id == "owned"
    sb.kill()
    # POP omits envdVersion on some connections. A trusted route permits one
    # health read, but this listener provides no version header.
    assert [row[1] for row in peer.calls] == [SANDBOXES, *([] if envd else ["/health"]), SANDBOXES + "/owned"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_envd_redirect_does_not_send_instance_headers_to_control(peer, asynchronous):
    peer.redirect = True
    client = cloud(peer, data_plane=E2BPlugin(), sandbox_url=peer.origin)

    async def workflow():
        if asynchronous:
            sb = await client.AsyncSandbox.connect("owned", team_id="team")
            async with sb:
                with pytest.raises(SandboxException):
                    await sb.is_running()
        else:
            with client.Sandbox.connect("owned", team_id="team") as sb:
                with pytest.raises(SandboxException):
                    sb.is_running()

    asyncio.run(workflow())
    assert [path for _, path, _, _ in peer.calls] == [CONNECT, "/health"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_discovered_envd_version_reaches_installed_plugin(peer, asynchronous):
    peer.envd = False
    peer.health_version = "0.6.1-microsandbox-20260602"
    client = cloud(peer, data_plane=E2BPlugin(), sandbox_url=peer.origin)
    resource = client.AsyncSandbox if asynchronous else client.Sandbox
    peer.files["/tmp/version.txt"] = b"version found"

    async def call(value):
        return await value if inspect.isawaitable(value) else value

    async def workflow():
        sb = await call(resource.connect("owned", team_id="team"))
        try:
            assert await call(sb.files.read("/tmp/version.txt")) == "version found"
            assert sb.result.request_id == "request-1"
        finally:
            await call(sb.kill())

    asyncio.run(workflow())
    assert [p for _, p, _, _ in peer.calls] == [CONNECT, "/health", "/files", SANDBOXES + "/owned"]
    for _, _, headers, _ in peer.calls[1:3]:
        assert headers["x-access-token"] == "instance-1"
        assert not headers.keys() & {"authorization", "x-api-key", "x-local"}
