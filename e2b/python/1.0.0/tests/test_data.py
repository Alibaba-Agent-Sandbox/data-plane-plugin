# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Run the published E2B clients against a local envd HTTP/Connect fixture."""

import asyncio
import base64
import hashlib
import inspect
import json
import struct
import threading
from collections import deque
from dataclasses import replace
from functools import partial
from typing import get_type_hints
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from e2b import AsyncSandbox as UpstreamAsync
from e2b import CommandExitException, FileType, PtySize, SandboxException
from e2b import Sandbox as Upstream
from e2b.api.client.models.sandbox import Sandbox as CurrentCreateResponse
from e2b.exceptions import AuthenticationException, TemplateException, TimeoutException
from e2b.sandbox.filesystem.filesystem import WriteInfo
from e2b.sandbox.filesystem.watch_handle import FilesystemEventType
from e2b.sandbox_sync.commands.command import Commands
from e2b.sandbox_sync.commands.pty import Pty
from e2b.sandbox_sync.filesystem.filesystem import Filesystem

from agent_sandbox_sdk import AgentSandbox, DataConnectionUnavailable, FileContent
from agent_sandbox_e2b import AsyncE2BSandbox as AsyncSandbox, E2BPlugin, E2BSandbox as Sandbox
from agent_sandbox_sdk.models import ApiMetadata, SandboxConnectionInfo, SandboxConnectionResult


def _connection(token="instance-token"):
    metadata = ApiMetadata(status_code=200, headers={})
    sandbox = SandboxConnectionInfo(
        api_metadata=metadata, state="running", on_timeout="kill", auto_resume=False,
        sandbox_id="test-instance", team_id="test-team", access_token=token,
        domain="sandbox.example", traffic_access_token="business-port-only",
    )
    return SandboxConnectionResult(
        api_metadata=metadata, sandbox=sandbox, code="OK", message="", request_id="fixture",
    )


def _bind(cls, *, connection, **routes):
    client = AgentSandbox(endpoint="sandbox.example", data_plane=E2BPlugin(**routes))
    resource = client.AsyncSandbox if cls is AsyncSandbox else client.Sandbox
    return resource(connection=connection)


def _handle(cls, url, *, version="0.6.1", direct=None):
    return _bind(cls, connection=_connection(), envd_url=url, envd_version=version, envd_direct_url=direct)


def _frame(flags, payload):
    encoded = json.dumps(payload).encode()
    return struct.pack(">BI", flags, len(encoded)) + encoded


class _EnvdFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, payload, content_type="application/json", status=200):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        self.send_response(status)
        if status == 307:
            self.send_header("Location", f"http://localhost:{self.server.server_port}/redirected")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self):
        self.server.calls.append((self.path, dict(self.headers.items())))
        if (
            self.headers.get("X-Access-Token") == self.server.token
            and self.headers.get("E2B-Sandbox-Id") == "test-instance"
            and self.headers.get("E2B-Sandbox-Port") == "49983"
        ):
            return True
        self._reply({"message": "invalid envd token"}, status=401)
        return False

    def _read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length", "0")))
        parts = []
        while True:
            size = int(self.rfile.readline().split(b";")[0], 16)
            if size == 0:
                self.rfile.readline()
                return b"".join(parts)
            parts.append(self.rfile.read(size))
            self.rfile.readline()

    def do_GET(self):
        if not self._authorized():
            return
        url = urlsplit(self.path)
        if url.path == "/health":
            self._reply({}, status=self.server.health_status)
        elif url.path == "/files":
            path = parse_qs(url.query)["path"][0]
            self._reply(self.server.files[path], "application/octet-stream")
        else:
            self._reply({}, status=404)

    def do_POST(self):
        if not self._authorized():
            return
        body = self._read_body()
        url = urlsplit(self.path)
        if self.server.expected:
            streaming = self.headers.get_content_type() == "application/connect+json"
            if streaming:
                flags, length = struct.unpack(">BI", body[:5])
                self.server.framing.append((flags, length, len(body) - 5))
                body = body[5:]
            self.server.received.append((url.path, json.loads(body), streaming))
            if not self.server.responses:
                self._reply({"code": "invalid_argument", "message": "unexpected control message"}, status=400)
                return
            response, status = self.server.responses.popleft()
            media = "application/connect+json" if isinstance(response, bytes) else "application/json"
            self._reply(response, media, status=status)
        elif url.path == "/process.Process/Start":
            # Connect streaming JSON uses a five-byte header per message.
            request = json.loads(body[5:])
            assert request["process"]["cmd"] == "/bin/bash"
            assert request["process"]["args"][-1] == "printf ready"
            response = b"".join((
                _frame(0, {"event": {"start": {"pid": 17}}}),
                _frame(0, {"event": {"data": {"stdout": "cmVhZHk="}}}),
                _frame(0, {"event": {"end": {"exitCode": 0}}}),
                _frame(2, {}),
            ))
            self._reply(response, "application/connect+json")
        elif url.path == "/process.Process/Update":
            assert json.loads(body) == {"process": {"pid": 17}, "pty": {"size": {"cols": 80, "rows": 24}}}
            self._reply({})
        elif url.path == "/files":
            mime_type = self.headers["Content-Type"]
            if mime_type.startswith("multipart/form-data"):
                message = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {mime_type}\r\n\r\n".encode() + body
                )
                # envd takes the single-file path from the query when present.
                path = parse_qs(url.query).get("path")
                entries = [(path[0] if path else part.get_filename(), part.get_payload(decode=True))
                           for part in message.iter_parts()]
            else:
                assert mime_type == "application/octet-stream"
                entries = [(parse_qs(url.query)["path"][0], body)]
            if any(path == getattr(self.server, "denied_path", None) for path, _ in entries):
                self._reply({"message": "file denied"}, status=400)
                return
            self.server.files.update(entries)
            self._reply([{"name": Path(path).name, "path": path, "type": "file"} for path, _ in entries])
        else:
            self._reply({}, status=404)


@pytest.fixture
def envd():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EnvdFixture)
    server.token = "instance-token"
    server.health_status = 200
    server.files = {}
    server.calls = []
    server.responses = deque()
    server.expected = []
    server.received = []
    server.framing = []
    server.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield server
        assert not server.responses, "a planned Connect operation was never sent"
        assert server.received == server.expected
        if server.expected:
            assert [path for path, _ in server.calls] == [path for path, _, _ in server.expected]
        assert all(flag == 0 and length == actual for flag, length, actual in server.framing)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_git_uses_bound_envd_command_and_parses_status(envd, cls):
    sb = _handle(cls, envd.url)
    config = {"cmd": "/bin/bash", "args": ["-l", "-c", "'git' '-C' '/repo' 'status' '--porcelain=1' '-b'"],
              "cwd": "/work", "envs": {"GIT_TERMINAL_PROMPT": "0", "DEMO": "yes"}}
    output = base64.b64encode(b"## main...origin/main [ahead 2, behind 1]\nR  before -> after\nUU both\n?? new\n").decode()
    _rpc(envd, "process.Process/Start", {"process": config, "stdin": False}, _process_stream(42,
         {"data": {"stdout": output}}, {"end": {"exitCode": 0}}))
    result = asyncio.run(_call(sb.git.status, "/repo", envs={"DEMO": "yes"}, user="guest", cwd="/work",
                               timeout=0, request_timeout=5))
    assert (result.current_branch, result.upstream, result.ahead, result.behind) == ("main", "origin/main", 2, 1)
    assert (result.staged_count, result.untracked_count, result.conflict_count) == (2, 1, 1)
    assert result.file_status[0].renamed_from == "before"


def test_native_process_stream_pty_and_credentials(envd, monkeypatch):
    monkeypatch.setenv("E2B_DEBUG", "true")
    monkeypatch.setenv("E2B_API_KEY", "unrelated-control-key")
    monkeypatch.setenv("E2B_SANDBOX_URL", "https://unused.invalid")
    sb = _handle(Sandbox, envd.url)
    assert type(sb.commands) is Commands and type(sb.pty) is Pty and type(sb.files) is Filesystem
    stdout = []
    result = sb.commands.run("printf ready", on_stdout=stdout.append)
    assert (result.stdout, result.exit_code, stdout) == ("ready", 0, ["ready"])
    sb.pty.resize(17, PtySize(cols=80, rows=24))
    assert sb.is_running()
    envd.health_status = 502
    assert not sb.is_running()
    envd.token = "rotated-token"
    with pytest.raises(AuthenticationException):
        sb.is_running()
    for _, headers in envd.calls:
        assert "unrelated-control-key" not in headers.values()
        assert "business-port-only" not in headers.values()


def test_local_upload_multipart_batch_and_download_stream(envd, tmp_path):
    sb = _handle(Sandbox, envd.url)
    local = tmp_path / "input.bin"
    local.write_bytes(b"\x00\xffbytes")
    with FileContent.open(local) as source:
        uploaded = sb.files.write("/work/blob", source)
        assert not source.closed
    assert source.closed and uploaded.path == "/work/blob"
    assert sb.files.read("/work/blob", format="bytes") == local.read_bytes()
    with sb.files.read("/work/blob", format="stream") as download:
        assert b"".join(download) == local.read_bytes()
    written = sb.files.write_files([
        {"path": "/work/a", "data": str(local)},
        {"path": "/work/b", "data": FileContent.from_base64("QQA=")},
    ])
    assert [item.path for item in written] == ["/work/a", "/work/b"]
    assert envd.files["/work/a"] == str(local).encode() and envd.files["/work/b"] == b"A\0"
    calls = len(envd.calls)
    with pytest.raises(TemplateException):
        sb.files.write("/work/new", b"no", metadata={"k": "v"})
    assert len(envd.calls) == calls


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
@pytest.mark.parametrize(("version", "octet"), [("0.5.2", True), ("0.6.1", None), ("0.6.2", False)])
def test_multipart_batch_preserves_paths_and_literal_percent_names(envd, cls, version, octet):
    files = _handle(cls, envd.url, version=version).files
    native = type(files).write_files.__get__(files)
    assert inspect.signature(files.write_files) == inspect.signature(native)
    assert inspect.iscoroutinefunction(files.write_files) == inspect.iscoroutinefunction(native)
    paths = ['/a"b', '/a%22b', '/a\tb', '/a%09b', '/a\rb', '/a\nb', '/a\\b', '/normal']
    expected = {path: bytes([i, 255]) for i, path in enumerate(paths)}
    items = [{"path": path, "data": data} for path, data in expected.items()]
    metadata = {"kind": "batch"} if version == "0.6.2" else None
    rows = asyncio.run(_call(files.write_files, items, "guest", 3, False, octet, metadata))
    assert [entry.path for entry in rows] == paths
    assert envd.files == expected
    assert len(envd.calls) == len(paths)
    for path, (url, headers) in zip(paths, envd.calls):
        assert parse_qs(urlsplit(url).query) == {"path": [path], "username": ["guest"]}
        assert httpx.Headers(headers)["Content-Type"].startswith("multipart/form-data")
        if metadata:
            assert httpx.Headers(headers)["X-Metadata-kind"] == "batch"


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_batch_paths_keep_native_transport_and_errors(envd, cls):
    files = _handle(cls, envd.url).files
    entries = [{"path": r"/a\b", "data": "text"}, {"path": "/a%22b", "data": b"bytes"}]
    asyncio.run(_call(files.write_files, files=entries))
    assert len(envd.calls) == 1 and "path" not in parse_qs(urlsplit(envd.calls[0][0]).query)
    entries[0] = {"path": '/a"b', "data": BytesIO(b"stream")}
    with pytest.raises(TemplateException):
        asyncio.run(_call(files.write_files, entries, metadata={"kind": "blocked"}))
    assert len(envd.calls) == 1
    rows = asyncio.run(_call(files.write_files, files=entries))
    assert [entry.path for entry in rows] == ['/a"b', '/a%22b']
    assert len(envd.calls) == 3
    assert all(httpx.Headers(headers)["Content-Type"] == "application/octet-stream" for _, headers in envd.calls[1:])
    assert envd.files == {r"/a\b": b"text", '/a"b': b"stream", "/a%22b": b"bytes"}


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_split_multipart_stops_on_server_error(envd, cls):
    files = _handle(cls, envd.url).files
    envd.denied_path = '/a"b'
    items = [{"path": path, "data": path} for path in ("/first", envd.denied_path, "/third")]
    with pytest.raises(SandboxException, match="file denied"):
        asyncio.run(_call(files.write_files, items, use_octet_stream=False))
    assert envd.files == {"/first": b"/first"}
    assert len(envd.calls) == 2


def test_async_files_and_native_process(envd, tmp_path):
    async def run():
        sb = _handle(AsyncSandbox, envd.url)
        assert await sb.is_running()
        assert (await sb.commands.run("printf ready")).stdout == "ready"
        local = tmp_path / "async-data"
        local.write_bytes(b"async\x00")
        with FileContent.open(local) as source:
            await sb.files.write("/work/data", source)
        stream = await sb.files.read("/work/data", format="stream")
        async with stream:
            assert b"".join([chunk async for chunk in stream]) == b"async\0"
    asyncio.run(run())


def test_connection_refresh_and_independent_direct_origin(envd):
    sb = _handle(Sandbox, envd.url)
    first = sb.files
    assert sb.is_running()
    with pytest.raises(DataConnectionUnavailable) as exc:
        sb.upload_url("/work/a")
    assert exc.value.missing_fields == ("envd_direct_url",)

    direct = "https://49983-test-instance.sandbox.example"
    sb = _bind(Sandbox, connection=_connection("rotated"), envd_version="0.5.2", envd_url=envd.url, envd_direct_url=direct)
    assert sb.files is not first
    signed = urlsplit(sb.download_url("/work/a b", use_signature_expiration=30))
    params = parse_qs(signed.query)
    assert signed.hostname == "49983-test-instance.sandbox.example" and signed.path == "/files"
    assert params["path"] == ["/work/a b"] and "signature" in params
    assert "rotated" not in signed.query
    assert sb.get_host(8000) == "8000-test-instance.sandbox.example"
    with pytest.raises(AuthenticationException):
        sb.is_running()
    assert first.write("/old-snapshot", b"old").path == "/old-snapshot"

    sb = _bind(Sandbox, connection=_connection())
    assert sb.sandbox_id == "test-instance" and sb.team_id == "test-team"
    with pytest.raises(DataConnectionUnavailable) as exc:
        _ = sb.files
    assert set(exc.value.missing_fields) == {"envd_version", "envd_url"}
    with pytest.raises(DataConnectionUnavailable):
        sb.get_host(8080)
    assert sb.traffic_access_token == "business-port-only"


def test_legacy_response_cannot_supply_a_target_data_handle(envd):
    legacy = CurrentCreateResponse.from_dict({
        "sandboxID": "test-instance", "clientID": "fixture", "templateID": "base",
        "domain": "sandbox.example", "envdVersion": "0.6.1",
        "envdAccessToken": "instance-token", "trafficAccessToken": "business-port-only",
    })
    sdk = AgentSandbox(endpoint="sandbox.example", data_plane=E2BPlugin(envd_url=envd.url, envd_version="0.6.1"))
    for cls in (sdk.Sandbox, sdk.AsyncSandbox):
        with pytest.raises(TypeError, match="SandboxConnectionResult"):
            cls(connection=legacy)


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
@pytest.mark.parametrize("version", ["0.6.1", "0.6.1-microsandbox-20260602"])
def test_offline_file_signing_without_rpc(cls, version):
    bind = partial(_bind, cls)
    result = _connection()
    direct = "https://files.sandbox.example"
    sb = bind(connection=result, envd_version=version, envd_direct_url=direct)
    assert str(sb.data.route.version) == "0.6.1"
    for link in (sb.download_url("/demo"), sb.upload_url("/demo")):
        assert link.startswith(direct + "/files?") and "signature" in parse_qs(urlsplit(link).query)
    with pytest.raises(DataConnectionUnavailable, match="envd_url"):
        _ = sb.commands
    empty = bind(connection=result, envd_version="0.6.1")
    with pytest.raises(DataConnectionUnavailable, match="envd_direct_url"):
        empty.download_url("/demo")
    with pytest.raises(DataConnectionUnavailable, match="envd_url"):
        _ = empty.files
    with pytest.raises(ValueError, match="instance-specific"):
        _ = bind(connection=result, envd_version="0.6.1", envd_direct_url="https://sandbox.sandbox.example").envd_direct_url


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
@pytest.mark.parametrize("source", ["envd_url", "envd_direct_url"])
@pytest.mark.parametrize(("receipt_port", "data_port", "matches"), [
    (":443", "", True), ("", ":443", True), (":8443", ":8443", True),
    ("", ":8443", False), (":8443", "", False), (":8443", ":9443", False),
])
def test_offline_instance_origin_matches_receipt_port(cls, source, receipt_port, data_port, matches):
    bind = partial(_bind, cls)
    result = _connection()
    domain = "customer.test" + receipt_port
    result = replace(result, sandbox=replace(result.sandbox, domain=domain))
    origin = "https://49983-test-instance.customer.test" + data_port
    sb = bind(connection=result, envd_version="0.6.1", **{source: origin})
    assert (sb.envd_api_url if source == "envd_url" else sb.envd_direct_url) == origin
    if matches:
        assert sb.get_host(8080) == f"8080-test-instance.{domain}"
        assert sb.get_mcp_url() == f"https://50005-test-instance.{domain}/mcp"
    else:
        with pytest.raises(DataConnectionUnavailable):
            sb.get_host(8080)


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_offline_loopback_http_preserves_origin_without_confirming_https(cls):
    bind = partial(_bind, cls)
    result = _connection()
    result = replace(result, sandbox=replace(result.sandbox, domain="localhost:443"))
    sb = bind(connection=result, envd_version="0.6.1", envd_url="http://localhost", envd_direct_url="http://127.0.0.1")
    assert sb.envd_api_url == "http://localhost"
    assert sb.envd_direct_url == "http://127.0.0.1"
    with pytest.raises(DataConnectionUnavailable):
        sb.get_host(8080)


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_explicit_envd_without_domain(envd, cls, monkeypatch):
    result = _connection()
    result = replace(result, sandbox=replace(result.sandbox, domain=""))
    monkeypatch.setenv("E2B_DOMAIN", "unrelated.invalid")
    bind = partial(_bind, cls)
    sb = bind(connection=result, envd_version="0.6.1", envd_url=envd.url)
    with pytest.raises(DataConnectionUnavailable):
        sb.get_host(8080)
    with pytest.raises(DataConnectionUnavailable):
        sb.upload_url("/demo")
    with pytest.raises(DataConnectionUnavailable):
        sb.download_url("/demo")
    direct = bind(connection=result, envd_version="0.6.1", envd_url=envd.url, envd_direct_url=envd.url)
    assert direct.upload_url("/demo").startswith(envd.url + "/files?")
    assert direct.download_url("/demo").startswith(envd.url + "/files?")
    for url in ("https://49983-other.cn-test.e2b.fc.aliyuncs.com",
                "https://8080-test-instance.cn-test.sandbox.aliyuncs.com"):
        with pytest.raises(ValueError, match="different instance or service port"):
            _ = bind(connection=result, envd_version="0.6.1", envd_url=url).files
    with pytest.raises(ValueError, match="instance-specific"):
        _ = bind(connection=result, envd_version="0.6.1", envd_url=envd.url,
                 envd_direct_url="https://sandbox.cn-test.e2b.fc.aliyuncs.com").envd_direct_url
    no_token = replace(result, sandbox=replace(result.sandbox, access_token=""))
    unavailable = bind(connection=no_token, envd_version="0.6.1", envd_url=envd.url)
    with pytest.raises(DataConnectionUnavailable, match="access_token"):
        _ = unavailable.commands
    assert envd.calls == []

    async def exercise():
        assert await _call(sb.is_running)
        assert (await _call(sb.commands.run, "printf ready")).stdout == "ready"
        await _call(sb.pty.resize, 17, PtySize(cols=80, rows=24))
        await _call(sb.files.write, "/demo", b"data")
        assert await _call(sb.files.read, "/demo", format="bytes") == b"data"
        envd.health_status = 307
        with pytest.raises(SandboxException):
            await _call(sb.is_running)
    asyncio.run(exercise())
    assert "/redirected" not in [path for path, _ in envd.calls]


@pytest.mark.parametrize("cls,native", [(Sandbox, Upstream), (AsyncSandbox, UpstreamAsync)])
def test_base_method_signatures(cls, native):
    for name in ("is_running", "get_host", "download_url", "upload_url"):
        method, expected = getattr(cls, name), getattr(native, name)
        def canonical_signature(fn):
            hints = get_type_hints(fn)
            sig = inspect.signature(fn)
            return sig.replace(
                parameters=[p.replace(annotation=hints.get(p.name, p.annotation))
                            for p in sig.parameters.values() if p.name != "self"],
                return_annotation=hints["return"],
            )
        assert canonical_signature(method) == canonical_signature(expected)
        assert inspect.iscoroutinefunction(method) == inspect.iscoroutinefunction(expected)
    assert not hasattr(cls, "run_code")


@pytest.mark.parametrize("origin", [
    "http://external.example", "https://user:secret@example.invalid",
    "https://example.invalid?secret", "https://example.invalid#secret", "https://example.invalid:65536",
])
def test_invalid_origin_fails_before_a_data_request(origin):
    with pytest.raises(ValueError) as caught:
        _handle(Sandbox, origin)
    assert "secret" not in str(caught.value)


def test_e2b_port_route_must_match_the_bound_instance_and_envd_service():
    with pytest.raises(ValueError, match="different instance or service port"):
        _ = _handle(Sandbox, "https://8000-test-instance.sandbox.example").files
    with pytest.raises(ValueError, match="different instance or service port"):
        _ = _handle(Sandbox, "https://49983-sibling.sandbox.example").files
    with pytest.raises(ValueError, match="instance-specific"):
        _ = _handle(Sandbox, "https://sandbox.sandbox.example", direct="https://sandbox.sandbox.example").files


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_explicit_regional_envd_and_file_origins_match_the_receipt(cls):
    result = _connection()
    result = replace(result, sandbox=replace(result.sandbox, domain="cn-hangzhou.e2b.fc.aliyuncs.com"))
    bind = partial(_bind, cls)
    current = "https://49983-test-instance.cn-hangzhou.sandbox.aliyuncs.com"
    foreign = "https://49983-test-instance.cn-shanghai.e2b.fc.aliyuncs.com"
    for api, direct in ((current, foreign), (foreign, current)):
        with pytest.raises(ValueError, match="different region"):
            _ = bind(connection=result, envd_version="0.6.1", envd_url=api, envd_direct_url=direct).files
    local = bind(connection=result, envd_version="0.6.1",
                 envd_url="https://custom.example.test", envd_direct_url=current)
    assert local.envd_api_url == "https://custom.example.test"
    assert local.download_url("/file").startswith(current + "/files?")
    # A local view cannot silently replace an explicitly configured plugin route.
    assert local.with_options(sandbox_url="").envd_api_url == local.envd_api_url
    sparse = replace(result, sandbox=replace(result.sandbox, domain=""))
    with pytest.raises(ValueError, match="different region"):
        _ = bind(connection=sparse, envd_version="0.6.1", envd_url=current, envd_direct_url=foreign).files


# Connect examples exercise the genuine pinned E2B client and its public handles.
# Each request is compared with an explicit wire contract at fixture teardown.
def _rpc(envd, method, body, reply, status=200):
    streaming = method in {"process.Process/Start", "process.Process/Connect", "filesystem.Filesystem/WatchDir"}
    envd.expected.append(("/" + method, body, streaming))
    envd.responses.append((reply, status))


def _stream(*messages):
    return b"".join(_frame(0, message) for message in messages) + _frame(2, {})


def _process_stream(pid, *events):
    return _stream({"event": {"start": {"pid": pid}}}, *({"event": event} for event in events))


async def _call(method, *args, **kwargs):
    value = method(*args, **kwargs)
    return await value if inspect.isawaitable(value) else value


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
@pytest.mark.parametrize(("origin", "regional"), [
    ("https://49983-test-instance.cn-hangzhou.e2b.fc.aliyuncs.com", True),
    ("https://49983-test-instance.cn-hangzhou.sandbox.aliyuncs.com:443", True),
    ("https://49983-test-instance.cn-hangzhou.e2b.fc.aliyuncs.com:9443", False),
    ("https://sandbox.cn-hangzhou.e2b.fc.aliyuncs.com", False),
    ("https://49983-test-instance.custom.example", False),
    ("http://localhost", False),
])
def test_rpc_streams_use_separate_pool_only_on_regional_instance_route(envd, monkeypatch, cls, origin, regional):
    # Route the genuine E2B clients' requests to the fixture and observe which
    # pool each request used. The fixture verifies the instance headers and frames.
    from e2b.envd import client_async, client_sync

    rpc = client_async if cls is AsyncSandbox else client_sync
    original_pool = rpc.get_pyqwest_transport
    observed = []

    def local_pool(proxy, read_timeout=None, http2=True, pool_shard=0):
        pool = original_pool(proxy, read_timeout, http2, pool_shard)

        class LocalTransport:
            def request(self, req):
                path = urlsplit(req.url).path
                observed.append((path.rsplit("/", 1)[-1], http2))
                return type(req)(req.method, envd.url + path, headers=req.headers, content=req.content)

            def execute_sync(self, req):
                return pool.execute_sync(self.request(req))

            async def execute(self, req):
                return await pool.execute(self.request(req))

        return LocalTransport()

    monkeypatch.setattr(rpc, "get_pyqwest_transport", local_pool)

    async def run():
        sb = _handle(cls, origin)
        pid = 17
        config = {"cmd": "/bin/bash", "args": ["-l", "-c", "cat"]}
        _rpc(envd, "process.Process/Start", {"process": config, "stdin": False}, _process_stream(pid))
        handle = await _call(sb.commands.run, "cat", background=True)
        _rpc(envd, "process.Process/List", {}, {"processes": [{"pid": pid, "config": config}]})
        assert [p.pid for p in await _call(sb.commands.list)] == [handle.pid]
        await _call(handle.disconnect)

        _rpc(envd, "process.Process/Connect", {"process": {"pid": pid}}, _process_stream(pid))
        options = {"on_data": lambda _: None} if cls is AsyncSandbox else {}
        terminal = await _call(sb.pty.connect, pid, **options)
        assert terminal.pid == pid
        await _call(terminal.disconnect)

        _rpc(envd, "filesystem.Filesystem/Stat", {"path": "/file"}, {"entry": {"name": "file", "path": "/file"}})
        assert (await _call(sb.files.get_info, "/file")).path == "/file"
        if cls is AsyncSandbox:
            _rpc(envd, "filesystem.Filesystem/WatchDir", {"path": "/"}, _stream({"start": {}}))
            watcher = await sb.files.watch_dir("/", lambda _: None)
            await watcher.stop()

        _rpc(envd, "process.Process/Start", {"process": config, "stdin": False},
             {"code": "unavailable", "message": "fixture temporarily unavailable"}, 503)
        with pytest.raises(TimeoutException, match="fixture temporarily unavailable"):
            await _call(sb.commands.run, "cat", background=True)
        _rpc(envd, "process.Process/List", {}, {"processes": []})
        assert await _call(sb.commands.list) == []

    asyncio.run(run())
    expected = [("Start", not regional), ("List", True), ("Connect", not regional), ("Stat", True)]
    if cls is AsyncSandbox:
        expected.append(("WatchDir", not regional))
    expected.extend([("Start", not regional), ("List", True)])
    assert observed == expected


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_health_host_and_signed_urls(envd, cls):
    direct = "https://49983-test-instance.sandbox.example"
    sb = _handle(cls, envd.url, direct=direct)
    assert sb.sandbox_domain == "sandbox.example"
    assert sb.envd_api_url == envd.url
    assert sb.envd_direct_url == direct
    assert sb.traffic_access_token == "business-port-only"
    assert asyncio.run(_call(sb.is_running, request_timeout=3)) is True
    assert envd.calls[0][0] == "/health"
    assert sb.get_host(7070) == "7070-test-instance.sandbox.example"

    path = "/client/a +雪.txt"
    for operation, build_url in (("read", sb.download_url), ("write", sb.upload_url)):
        url = urlsplit(build_url(path, user="reader"))
        signature_input = f"{path}:{operation}:reader:instance-token".encode()
        digest = base64.b64encode(hashlib.sha256(signature_input).digest()).decode().rstrip("=")
        assert (url.scheme, url.netloc, url.path) == ("https", urlsplit(direct).netloc, "/files")
        assert parse_qs(url.query) == {"path": [path], "username": ["reader"], "signature": ["v1_" + digest]}
    assert len(envd.calls) == 1


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_commands_protocol(envd, cls):
    async def run():
        sb = _handle(cls, envd.url, version="0.5.2")
        pid = 481
        selected = {"process": {"pid": pid}}
        config = {"cmd": "/bin/bash", "args": ["-l", "-c", "cat"], "envs": {"FLAG": "one"}, "cwd": "/work"}
        _rpc(envd, "process.Process/List", {}, {"processes": [{"pid": pid, "config": config, "tag": "active"}]})
        info, = await _call(sb.commands.list, request_timeout=2)
        assert (info.pid, info.tag, info.cmd, info.args, info.envs, info.cwd) == (
            pid, "active", "/bin/bash", ["-l", "-c", "cat"], {"FLAG": "one"}, "/work"
        )

        stdout, stderr = [], []
        outputs = {"on_stdout": stdout.append, "on_stderr": stderr.append}
        _rpc(envd, "process.Process/Start", {"process": config, "stdin": True},
             _process_stream(pid, {"data": {"stdout": "b3V0"}}, {"data": {"stderr": "ZXJy"}}, {"end": {"exitCode": 0}}))
        handle = await _call(sb.commands.run, "cat", cwd="/work", envs={"FLAG": "one"}, stdin=True,
                             background=True, **(outputs if cls is AsyncSandbox else {}))
        assert handle.pid == pid
        _rpc(envd, "process.Process/SendInput", {**selected, "input": {"stdin": "bGluZQ=="}}, {})
        assert await _call(sb.commands.send_stdin, pid, "line") is None
        _rpc(envd, "process.Process/SendInput", {**selected, "input": {"stdin": "AP8="}}, {})
        assert await _call(handle.send_stdin, b"\x00\xff") is None
        _rpc(envd, "process.Process/CloseStdin", selected, {})
        assert await _call(sb.commands.close_stdin, pid) is None
        _rpc(envd, "process.Process/CloseStdin", selected, {})
        assert await _call(handle.close_stdin) is None
        result = await _call(handle.wait, **(outputs if cls is Sandbox else {}))
        assert (result.exit_code, result.stdout, result.stderr, stdout, stderr) == (0, "out", "err", ["out"], ["err"])

        # Disconnect closes the original stream. Reconnect must address the same PID.
        _rpc(envd, "process.Process/Connect", selected, _process_stream(pid))
        detached = await _call(sb.commands.connect, pid)
        calls = len(envd.calls)
        assert await _call(detached.disconnect) is None and len(envd.calls) == calls
        _rpc(envd, "process.Process/Connect", selected, _process_stream(pid, {"end": {"exitCode": 7, "error": "bad exit"}}))
        attached = await _call(sb.commands.connect, pid)
        assert attached.pid == pid
        with pytest.raises(CommandExitException) as failure:
            await _call(attached.wait)
        assert failure.value.exit_code == 7 and failure.value.error == "bad exit"

        signal = {**selected, "signal": "SIGNAL_SIGKILL"}
        _rpc(envd, "process.Process/SendSignal", signal, {})
        assert await _call(handle.kill) is True
        _rpc(envd, "process.Process/SendSignal", signal, {})
        assert await _call(sb.commands.kill, pid) is True
        _rpc(envd, "process.Process/SendSignal", signal, {"code": "not_found", "message": "no process"}, 404)
        assert await _call(sb.commands.kill, pid) is False
        before = len(envd.calls)
        older = _handle(cls, envd.url, version="0.5.1")
        with pytest.raises(SandboxException, match="closing stdin"):
            await _call(older.commands.close_stdin, pid)
        assert len(envd.calls) == before

    asyncio.run(run())


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_pty_protocol(envd, cls):
    async def run():
        sb = _handle(cls, envd.url, version="0.5.2")
        pid = 482
        selected = {"process": {"pid": pid}}
        output = []
        callbacks = {"on_data": output.append} if cls is AsyncSandbox else {}
        wait_options = {"on_pty": output.append} if cls is Sandbox else {}
        _rpc(envd, "process.Process/Start", {
            "process": {"cmd": "/bin/bash", "args": ["-i", "-l"], "cwd": "/term",
                        "envs": {"LANG": "C", "LC_ALL": "C.UTF-8", "TERM": "xterm-256color"}},
            "pty": {"size": {"rows": 28, "cols": 90}},
        }, _process_stream(pid, {"data": {"pty": "AP8="}}, {"end": {"exitCode": 0}}))
        handle = await _call(sb.pty.create, PtySize(cols=90, rows=28), cwd="/term", envs={"LANG": "C"}, **callbacks)
        assert handle.pid == pid
        calls = len(envd.calls)
        with pytest.raises(SandboxException, match="not supported"):
            await _call(handle.send_stdin, b"abc")
        with pytest.raises(SandboxException, match="not supported"):
            await _call(handle.close_stdin)
        assert len(envd.calls) == calls
        _rpc(envd, "process.Process/SendInput", {**selected, "input": {"pty": "AGM="}}, {})
        assert await _call(sb.pty.send_stdin, pid, b"\x00c") is None
        _rpc(envd, "process.Process/Update", {**selected, "pty": {"size": {"rows": 36, "cols": 88}}}, {})
        assert await _call(sb.pty.resize, pid, PtySize(rows=36, cols=88)) is None
        assert (await _call(handle.wait, **wait_options)).exit_code == 0
        assert output == [b"\x00\xff"]

        _rpc(envd, "process.Process/Connect", selected,
             _process_stream(pid, {"data": {"pty": "cmVjb25uZWN0"}}, {"end": {"exitCode": 0}}))
        reconnected = await _call(sb.pty.connect, pid, **callbacks)
        assert reconnected.pid == pid
        assert (await _call(reconnected.wait, **wait_options)).exit_code == 0
        assert output[-1] == b"reconnect"
        signal = {**selected, "signal": "SIGNAL_SIGKILL"}
        _rpc(envd, "process.Process/SendSignal", signal, {})
        assert await _call(sb.pty.kill, pid) is True
        _rpc(envd, "process.Process/SendSignal", signal, {"code": "not_found", "message": "no PTY"}, 404)
        assert await _call(sb.pty.kill, pid) is False

    asyncio.run(run())


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_filesystem_rpc(envd, cls):
    async def run():
        files = _handle(cls, envd.url, version="0.5.2").files
        path = "/typed/entry.txt"
        entry = {"path": path, "name": "entry.txt", "type": "FILE_TYPE_FILE", "size": "11", "mode": 420}
        row = {"entry": entry}
        _rpc(envd, "filesystem.Filesystem/ListDir", {"path": "/typed", "depth": 2}, {"entries": [entry]})
        found, = await _call(files.list, "/typed", depth=2)
        assert (found.path, found.name, found.type, found.size, found.mode) == (path, "entry.txt", FileType.FILE, 11, 420)
        _rpc(envd, "filesystem.Filesystem/ListDir", {"path": "/typed", "depth": 1}, {"entries": [entry]})
        assert await _call(files.list, "/typed") == [found]
        for args, kwargs in (((0,), {}), ((), {"depth": 0}), ((None,), {})):
            _rpc(envd, "filesystem.Filesystem/ListDir", {"path": "/typed"}, {"entries": [entry]})
            assert await _call(files.list, "/typed", *args, **kwargs) == [found]
        _rpc(envd, "filesystem.Filesystem/Stat", {"path": path}, row)
        assert await _call(files.exists, path) is True
        _rpc(envd, "filesystem.Filesystem/Stat", {"path": "/absent"}, {"code": "not_found", "message": "absent"}, 404)
        assert await _call(files.exists, "/absent") is False
        _rpc(envd, "filesystem.Filesystem/Stat", {"path": path}, row)
        assert await _call(files.get_info, path) == found
        _rpc(envd, "filesystem.Filesystem/Move", {"source": path, "destination": "/typed/new"},
             {"entry": dict(entry, path="/typed/new", name="new")})
        moved = await _call(files.rename, path, "/typed/new")
        assert (moved.path, moved.name, moved.size, moved.type) == ("/typed/new", "new", 11, FileType.FILE)
        _rpc(envd, "filesystem.Filesystem/Remove", {"path": "/typed/new"}, {})
        assert await _call(files.remove, "/typed/new") is None
        _rpc(envd, "filesystem.Filesystem/MakeDir", {"path": "/typed/dir"}, {})
        assert await _call(files.make_dir, "/typed/dir") is True
        _rpc(envd, "filesystem.Filesystem/MakeDir", {"path": "/typed/dir"},
             {"code": "already_exists", "message": "exists"}, 409)
        assert await _call(files.make_dir, "/typed/dir") is False

    asyncio.run(run())


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_watcher_protocol(envd, cls):
    async def run():
        files = _handle(cls, envd.url, version="0.5.2").files
        options = {"path": "/observed", "recursive": True}
        event = {"name": "changed.txt", "type": "EVENT_TYPE_CREATE"}
        if cls is Sandbox:
            _rpc(envd, "filesystem.Filesystem/CreateWatcher", options, {"watcherId": "watch-314"})
            handle = files.watch_dir("/observed", recursive=True, request_timeout=2)
            _rpc(envd, "filesystem.Filesystem/GetWatcherEvents", {"watcherId": "watch-314"}, {"events": [event]})
            observed, = handle.get_new_events(request_timeout=2)
            _rpc(envd, "filesystem.Filesystem/RemoveWatcher", {"watcherId": "watch-314"}, {})
            assert handle.stop() is None
            with pytest.raises(SandboxException, match="already stopped"):
                handle.get_new_events()
        else:
            entered = asyncio.Event()
            exits, seen = [], []

            async def on_event(value):
                seen.append(value)
                entered.set()
                await asyncio.Event().wait()  # stop cancels the running callback

            _rpc(envd, "filesystem.Filesystem/WatchDir", options, _stream({"start": {}}, {"filesystem": event}))
            handle = await files.watch_dir("/observed", on_event, on_exit=exits.append, recursive=True, request_timeout=2)
            await asyncio.wait_for(entered.wait(), 3)
            assert await handle.stop() is None
            observed, = seen
            assert exits == [None] and not hasattr(handle, "get_new_events")
        assert (observed.name, observed.type, observed.entry) == ("changed.txt", FilesystemEventType.CREATE, None)
        calls = len(envd.calls)
        with pytest.raises(TemplateException, match="entry info"):
            await _call(files.watch_dir, "/observed", include_entry=True, **({"on_event": lambda _: None} if cls is AsyncSandbox else {}))
        assert len(envd.calls) == calls
    asyncio.run(run())


@pytest.mark.parametrize("cls", [Sandbox, AsyncSandbox], ids=["sync", "async"])
def test_native_file_transfer_and_explicit_close(envd, cls):
    async def run():
        files = _handle(cls, envd.url, version="0.5.2").files
        path = "/work/opaque.bin"
        original = b"\x00\xffpayload"
        info = await _call(files.write, path, original)
        assert (info.path, info.name, info.type) == (path, "opaque.bin", FileType.FILE)
        assert envd.files == {path: original}
        entries = await _call(files.write_files, [{"path": "/one", "data": "literal"}, {"path": "/two", "data": b"batch\x00"}])
        assert [(entry.path, entry.name) for entry in entries] == [("/one", "one"), ("/two", "two")]
        assert envd.files == {path: original, "/one": b"literal", "/two": b"batch\x00"}
        assert await _call(files.read, "/one") == "literal"
        payload = await _call(files.read, path, format="bytes")
        assert isinstance(payload, bytearray) and payload == original
        stream = await _call(files.read, path, format="stream")
        if cls is Sandbox:
            assert stream.close() is None and stream.close() is None
            with pytest.raises(httpx.StreamClosed):
                next(stream)
        else:
            assert await stream.aclose() is None and await stream.aclose() is None
            with pytest.raises(httpx.StreamClosed):
                await anext(stream)
        assert await _call(files.read, path, format="bytes") == original

        model = type(info).from_dict({"path": "/response/a", "name": "a", "type": "file", "metadata": {"format": "text"}})
        assert type(info) is WriteInfo and (model.path, model.name, model.type, model.metadata) == (
            "/response/a", "a", FileType.FILE, {"format": "text"}
        )
        with pytest.raises(KeyError, match="path"):
            type(info).from_dict({"name": "orphan"})
    asyncio.run(run())
