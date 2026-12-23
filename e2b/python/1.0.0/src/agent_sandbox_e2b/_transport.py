# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk cb0c63a (Apache-2.0).
# Maintained here for the independently versioned E2B Python plugin.
"""Adapt E2B 2.51 file and RPC transports to the hosted envd endpoint."""

import logging
import re
from functools import wraps
from types import SimpleNamespace
from urllib.parse import urlsplit

from agent_sandbox_sdk import DataConnection
from e2b import AsyncSandbox as NativeAsyncSandbox, ConnectionConfig
from e2b.api import client_async, client_sync, envd_pool_shard, proxy_to_config
from e2b.connection_config import READ_TIMEOUT
from e2b.envd import client_async as async_rpc, client_sync as sync_rpc
from e2b.envd.versions import ENVD_OCTET_STREAM_UPLOAD
from e2b.sandbox_async.filesystem.filesystem import Filesystem as AsyncFilesystem
from packaging.version import Version
from pyqwest import Client as AsyncHTTPClient, Proxy, SyncClient as SyncHTTPClient

_REGIONAL_DOMAIN = re.compile(r"([a-z0-9-]+)\.(?:e2b\.fc|sandbox)\.aliyuncs\.com")


class _DirectConnection:
    """A pyqwest pool key that also bypasses environment proxy variables."""

    def to_pyqwest(self):
        # pyqwest requires an address for any explicit rule. Exclude DNS names and both IP families. This rule
        # never selects this address and suppresses its automatic proxy discovery.
        return Proxy("http://localhost", no_proxy="*,0.0.0.0/0,::/0")


DIRECT_CONNECTION = _DirectConnection()


def log_http(settings, method, host, status):
    (settings.logger or logging.getLogger("agent_sandbox_e2b.http")).warning(
        "%s %s returned HTTP %s", method, host, status)


def log_response(settings, response):
    log_http(settings, response.request.method, response.request.url.host, response.status_code)


class _DiagnosticsTransport:
    def __init__(self, pool, settings):
        self.pool = pool
        self.settings = settings

    def execute_sync(self, request):
        response = self.pool.execute_sync(request)
        log_http(self.settings, request.method, urlsplit(request.url).hostname, response.status)
        return response

    async def execute(self, request):
        response = await self.pool.execute(request)
        log_http(self.settings, request.method, urlsplit(request.url).hostname, response.status)
        return response


def _configure_files(filesystem, version: Version) -> None:
    # ListDir uses protobuf's uint32 default. E2B encodes it via depth=None.
    list_dir = filesystem.list

    @wraps(list_dir)
    def list_entries(path, depth=1, *args, **kwargs):
        return list_dir(path, None if type(depth) is int and depth == 0 else depth, *args, **kwargs)

    @wraps(list_dir)
    async def async_list_entries(*args, **kwargs):
        return await list_entries(*args, **kwargs)

    filesystem.list = async_list_entries if isinstance(filesystem, AsyncFilesystem) else list_entries

    # In a multipart batch envd only has the MIME filename. HTTPX turns a
    # quote into literal %22 (and similarly for controls), colliding with
    # real percent names. Single uploads carry an unambiguous path query.
    write = filesystem.write_files

    def split(files, user=None, request_timeout=None, gzip=False, use_octet_stream=None, metadata=None):
        if len(files) < 2 or not any(re.search(r'["\x00-\x1f]', item["path"]) for item in files):
            return False
        if version < ENVD_OCTET_STREAM_UPLOAD:
            return True
        if use_octet_stream is None:
            use_octet_stream = any(not isinstance(item["data"], (str, bytes)) for item in files)
        return not (gzip or use_octet_stream)

    @wraps(write)
    def sync_write(files, *args, **kwargs):
        if not split(files, *args, **kwargs):
            return write(files, *args, **kwargs)
        return [row for item in files for row in write([item], *args, **kwargs)]

    @wraps(write)
    async def async_write(files, *args, **kwargs):
        if not split(files, *args, **kwargs):
            return await write(files, *args, **kwargs)
        return [row for item in files for row in await write([item], *args, **kwargs)]

    filesystem.write_files = async_write if isinstance(filesystem, AsyncFilesystem) else sync_write


def _configure_envd_transports(native, origin: str, settings: DataConnection) -> None:
    direct_connection = settings.proxy == ""
    route = urlsplit(origin)
    label, _, domain = route.hostname.rstrip(".").partition(".")
    regional_stream = (
        route.scheme == "https" and route.port in (None, 443)
        and label == f"{ConnectionConfig.envd_port}-{native.sandbox_id.lower()}"
        and _REGIONAL_DOMAIN.fullmatch(domain)
    )
    if not (direct_connection or regional_stream or settings.debug):
        return

    if isinstance(native, NativeAsyncSandbox):
        api, rpc, client_type = client_async, async_rpc, AsyncHTTPClient
    else:
        api, rpc, client_type = client_sync, sync_rpc, SyncHTTPClient
    config = native.connection_config
    shard = envd_pool_shard(config)
    proxy = DIRECT_CONNECTION if direct_connection else proxy_to_config(config.proxy)
    if direct_connection:
        # These clients are newly constructed for this handle; the upstream pools
        # are immutable and shared. Keep the streamed download's idle-read limit.
        native._envd_api._transport = api.get_httpx_transport(proxy, pool_shard=shard)
        native.files._envd_api_streaming._transport = api.get_httpx_transport(proxy, READ_TIMEOUT, pool_shard=shard)
    if settings.debug:
        def received(response):
            log_response(settings, response)

        async def received_async(response):
            received(response)
        hook = received_async if isinstance(native, NativeAsyncSandbox) else received
        for http in (native._envd_api, native.files._envd_api_streaming):
            http.event_hooks["response"].append(hook)

    def rpc_client(http2):
        pool = rpc.get_pyqwest_transport(proxy, http2=http2, pool_shard=shard)
        if settings.debug:
            pool = _DiagnosticsTransport(pool, settings)
        return client_type(rpc.PlainHTTPErrorTransport(pool))

    direct_rpc = rpc_client(True) if direct_connection or settings.debug else None
    # An open regional output stream can stall concurrent requests on the same
    # HTTP/2 connection. Keep E2B's ordinary RPC and stream pools independent.
    stream_rpc = rpc_client(False) if regional_stream else None
    for component in (native.commands, native.pty, native.files):
        client = component._rpc
        normal = direct_rpc or client._http_client
        client._http_client = (SimpleNamespace(get=normal.get, post=normal.post, stream=stream_rpc.stream)
                               if stream_rpc is not None else normal)
