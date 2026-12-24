"""Construct the upstream data clients locally, without another control request."""

from __future__ import annotations

from copy import copy
from typing import Generic, Protocol, TypeVar, cast
from urllib.parse import urlsplit

from agent_sandbox_sdk import (
    AsyncSandboxHandle, DataConnection, DataConnectionUnavailable,
    DataPlanePlugin, SandboxHandle,
)
from e2b import AsyncSandbox as NativeAsyncSandbox
from e2b import ConnectionConfig, Sandbox as NativeSandbox
from e2b.sandbox.main import SandboxBase
from e2b.sandbox_async.commands.command import Commands as AsyncCommands
from e2b.sandbox_async.commands.pty import Pty as AsyncPty
from e2b.sandbox_async.filesystem.filesystem import Filesystem as AsyncFilesystem
from e2b.sandbox_sync.commands.command import Commands
from e2b.sandbox_sync.commands.pty import Pty
from e2b.sandbox_sync.filesystem.filesystem import Filesystem

from ._connection import EnvdOptions
from ._git import AsyncGit, Git
from ._transport import _configure_envd_transports, _configure_files


class _Config(ConnectionConfig):
    def __init__(self, ctx: DataConnection, origin: str, direct: str | None):
        headers = {"E2b-Sandbox-Id": ctx.sandbox_id, "E2b-Sandbox-Port": str(self.envd_port)}
        if ctx.access_token:
            headers["X-Access-Token"] = ctx.access_token
        super().__init__(
            # Pass a nonempty placeholder so E2B cannot select an ambient Team key.
            api_key="unused-for-envd", api_url=origin, sandbox_url=origin, debug=False,
            domain=ctx.domain or urlsplit(origin).hostname, extra_sandbox_headers=headers,
            api_headers={"User-Agent": ctx.user_agent} if ctx.user_agent else None,
            request_timeout=ctx.request_timeout, proxy=ctx.proxy or None, retries=ctx.retries,
            logger=None if ctx.debug else ctx.logger,
        )
        self.api_key = None
        self._direct = direct

    def get_sandbox_direct_url(self, sandbox_id: str, sandbox_domain: str) -> str:
        return self._direct or ""


_Native = TypeVar("_Native", NativeSandbox, NativeAsyncSandbox)


class _Session(Generic[_Native]):
    """Keep the upstream lifecycle API private. E2B owns its shared HTTP pools."""

    def __init__(self, ctx: DataConnection, route: EnvdOptions, cls: type[_Native]):
        self.context = ctx
        self.route = route
        self._client: _Native | None = None
        self._signer: SandboxBase | None = None
        origin = route.api or route.direct
        if not origin or not ctx.access_token or not route.version:
            return
        version = route.version
        config = _Config(ctx, origin, route.direct)
        if route.api:
            native = cls(
                sandbox_id=ctx.sandbox_id, sandbox_domain=ctx.domain or config.domain,
                envd_version=version, envd_access_token=ctx.access_token,
                traffic_access_token=None, connection_config=config,
            )
            _configure_files(native.files, version)
            _configure_envd_transports(native, origin, ctx)
            self._client = native
            self._signer = native
        else:
            self._signer = SandboxBase(
                sandbox_id=ctx.sandbox_id, sandbox_domain=config.domain, envd_version=version,
                envd_access_token=ctx.access_token, connection_config=config,
            )

    def _missing(self, name: str, url: str | None) -> DataConnectionUnavailable:
        missing = tuple(key for key, available in (
            (name, url), ("envd_version", self.route.version),
            ("access_token", self.context.access_token or not url),
        ) if not available)
        return DataConnectionUnavailable(self.context.sandbox_id, missing)

    @property
    def _native(self) -> _Native:
        if self._client is None:
            raise self._missing("envd_url", self.route.api)
        return self._client

    def _file_client(self) -> SandboxBase:
        if not self.route.direct or self._signer is None:
            raise self._missing("envd_direct_url", self.route.direct)
        return self._signer


class _SyncSession(_Session[NativeSandbox]):
    def __init__(self, ctx: DataConnection, route: EnvdOptions):
        super().__init__(ctx, route, NativeSandbox)
        self._git = Git(self._client.commands) if self._client is not None else None


class _AsyncSession(_Session[NativeAsyncSandbox]):
    def __init__(self, ctx: DataConnection, route: EnvdOptions):
        super().__init__(ctx, route, NativeAsyncSandbox)
        self._git = AsyncGit(self._client.commands) if self._client is not None else None


class _Bound(Protocol):
    @property
    def data(self) -> _SyncSession | _AsyncSession: ...

    @property
    def sandbox_id(self) -> str: ...

    def get_host(self, port: int) -> str: ...


class _Helpers:
    @property
    def envd_api_url(self: _Bound) -> str:
        url = self.data.route.api
        if not url:
            raise DataConnectionUnavailable(self.sandbox_id, ("envd_url",))
        return url

    @property
    def envd_direct_url(self: _Bound) -> str:
        url = self.data.route.direct
        if not url:
            raise DataConnectionUnavailable(self.sandbox_id, ("envd_direct_url",))
        return url

    @property
    def connection_config(self: _Bound) -> ConnectionConfig:
        session = self.data
        config = copy(cast(_Config, session._native.connection_config))
        config.headers = config.headers.copy()
        config.proxy = session.context.proxy
        config.logger = session.context.logger
        return config

    def get_mcp_url(self: _Bound) -> str:
        return f"https://{self.get_host(NativeSandbox.mcp_port)}/mcp"

    def download_url(self: _Bound, path: str, user: str | None = None,
                     use_signature_expiration: int | None = None) -> str:
        return self.data._file_client().download_url(path, user, use_signature_expiration)

    def upload_url(self: _Bound, path: str, user: str | None = None,
                   use_signature_expiration: int | None = None) -> str:
        return self.data._file_client().upload_url(path, user, use_signature_expiration)


class E2BSandbox(_Helpers, SandboxHandle[_SyncSession]):
    @property
    def files(self) -> Filesystem:
        return self.data._native.files

    @property
    def commands(self) -> Commands:
        return self.data._native.commands

    @property
    def pty(self) -> Pty:
        return self.data._native.pty

    @property
    def git(self) -> Git:
        session = self.data
        git = session._git
        if git is None:
            raise session._missing("envd_url", session.route.api)
        return git

    def get_mcp_token(self) -> str | None:
        return self.files.read("/etc/mcp-gateway/.token", user="root")

    def is_running(self, request_timeout: float | None = None) -> bool:
        return self.data._native.is_running(request_timeout)


class AsyncE2BSandbox(_Helpers, AsyncSandboxHandle[_AsyncSession]):
    @property
    def files(self) -> AsyncFilesystem:
        return self.data._native.files

    @property
    def commands(self) -> AsyncCommands:
        return self.data._native.commands

    @property
    def pty(self) -> AsyncPty:
        return self.data._native.pty

    @property
    def git(self) -> AsyncGit:
        session = self.data
        git = session._git
        if git is None:
            raise session._missing("envd_url", session.route.api)
        return git

    async def get_mcp_token(self) -> str | None:
        return await self.files.read("/etc/mcp-gateway/.token", user="root")

    async def is_running(self, request_timeout: float | None = None) -> bool:
        return await self.data._native.is_running(request_timeout)


class E2BPlugin(DataPlanePlugin[E2BSandbox, AsyncE2BSandbox]):
    """Select the E2B envd data protocol for one or more sandbox handles."""

    def __init__(self, *, envd_url: str | None = None, envd_direct_url: str | None = None,
                 envd_version: str | None = None):
        routes = EnvdOptions.parse(envd_url, envd_direct_url, envd_version)
        super().__init__(
            sync=E2BSandbox, asynchronous=AsyncE2BSandbox, access="instance",
            trusted_origin=routes.direct or routes.api,
            prepare=routes.prepare, prepare_async=routes.prepare_async,
            bind=lambda ctx: _SyncSession(ctx, routes.resolve(ctx)),
            bind_async=lambda ctx: _AsyncSession(ctx, routes.resolve(ctx)),
        )
