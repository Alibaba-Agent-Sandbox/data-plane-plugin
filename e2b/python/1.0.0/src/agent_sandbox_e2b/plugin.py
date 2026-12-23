"""Construct the upstream data clients locally, without another control request."""

from __future__ import annotations

from copy import copy
from typing import Generic, Protocol, TypeVar, cast
from urllib.parse import urlsplit

from agent_sandbox_sdk import (
    AsyncSandboxHandle, ConnectionConfig, DataConnection, DataConnectionUnavailable,
    DataPlanePlugin, SandboxHandle,
)
from e2b import AsyncSandbox as NativeAsyncSandbox
from e2b import Sandbox as NativeSandbox
from e2b.sandbox.main import SandboxBase
from e2b.sandbox_async.commands.command import Commands as AsyncCommands
from e2b.sandbox_async.commands.pty import Pty as AsyncPty
from e2b.sandbox_async.filesystem.filesystem import Filesystem as AsyncFilesystem
from e2b.sandbox_sync.commands.command import Commands
from e2b.sandbox_sync.commands.pty import Pty
from e2b.sandbox_sync.filesystem.filesystem import Filesystem
from packaging.version import Version

from ._git import AsyncGit, Git
from ._transport import _configure_envd_transports, _configure_files


class _Config(ConnectionConfig):
    def __init__(self, ctx: DataConnection, origin: str):
        headers = {"E2b-Sandbox-Id": ctx.sandbox_id, "E2b-Sandbox-Port": str(self.envd_port)}
        if ctx.envd_access_token:
            headers["X-Access-Token"] = ctx.envd_access_token
        super().__init__(
            # Pass a nonempty placeholder so E2B cannot select an ambient Team key.
            api_key="unused-for-envd", api_url=origin, sandbox_url=origin, debug=False,
            domain=ctx.domain or urlsplit(origin).hostname, extra_sandbox_headers=headers,
            request_timeout=ctx.request_timeout, proxy=ctx.proxy or None, retries=ctx.retries,
            logger=None if ctx.debug else ctx.logger,
        )
        self.api_key = None
        self._direct = ctx.envd_direct_url

    def get_sandbox_direct_url(self, sandbox_id: str, sandbox_domain: str) -> str:
        return self._direct or ""


_Native = TypeVar("_Native", NativeSandbox, NativeAsyncSandbox)


class _Session(Generic[_Native]):
    """Keep the upstream lifecycle API private. E2B owns its shared HTTP pools."""

    def __init__(self, ctx: DataConnection, cls: type[_Native]):
        self.context = ctx
        self._client: _Native | None = None
        self._signer: SandboxBase | None = None
        if not ctx.envd_url and not ctx.envd_direct_url:
            raise DataConnectionUnavailable(ctx.sandbox_id, ("envd_url",))
        if not ctx.envd_version:
            raise DataConnectionUnavailable(ctx.sandbox_id, ("envd_version",))
        if ctx.require_envd_auth and not ctx.envd_access_token:
            raise DataConnectionUnavailable(ctx.sandbox_id, ("access_token",))
        version = Version(ctx.envd_version)
        origin = ctx.envd_url or ctx.envd_direct_url
        assert origin
        config = _Config(ctx, origin)
        if ctx.envd_url:
            native = cls(
                sandbox_id=ctx.sandbox_id, sandbox_domain=ctx.domain or config.domain,
                envd_version=version, envd_access_token=ctx.envd_access_token,
                traffic_access_token=None, connection_config=config,
            )
            _configure_files(native.files, version)
            _configure_envd_transports(native, origin, ctx)
            self._client = native
            self._signer = native
        else:
            self._signer = SandboxBase(
                sandbox_id=ctx.sandbox_id, sandbox_domain=config.domain, envd_version=version,
                envd_access_token=ctx.envd_access_token, connection_config=config,
            )

    @property
    def _native(self) -> _Native:
        if self._client is None:
            raise DataConnectionUnavailable(self.context.sandbox_id, ("envd_url",))
        return self._client

    def _file_client(self) -> SandboxBase:
        if not self.context.envd_direct_url or self._signer is None:
            raise DataConnectionUnavailable(self.context.sandbox_id, ("envd_direct_url",))
        return self._signer


class _SyncSession(_Session[NativeSandbox]):
    def __init__(self, ctx: DataConnection):
        super().__init__(ctx, NativeSandbox)
        self._git = Git(self._native.commands) if ctx.envd_url else None


class _AsyncSession(_Session[NativeAsyncSandbox]):
    def __init__(self, ctx: DataConnection):
        super().__init__(ctx, NativeAsyncSandbox)
        self._git = AsyncGit(self._native.commands) if ctx.envd_url else None


class _Bound(Protocol):
    @property
    def data(self) -> _SyncSession | _AsyncSession: ...

    @property
    def sandbox_id(self) -> str: ...

    def get_host(self, port: int) -> str: ...


class _Helpers:
    @property
    def envd_api_url(self: _Bound) -> str:
        url = self.data.context.envd_url
        if not url:
            raise DataConnectionUnavailable(self.sandbox_id, ("envd_url",))
        return url

    @property
    def envd_direct_url(self: _Bound) -> str:
        url = self.data.context.envd_direct_url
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
        git = self.data._git
        if git is None:
            raise DataConnectionUnavailable(self.sandbox_id, ("envd_url",))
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
        git = self.data._git
        if git is None:
            raise DataConnectionUnavailable(self.sandbox_id, ("envd_url",))
        return git

    async def get_mcp_token(self) -> str | None:
        return await self.files.read("/etc/mcp-gateway/.token", user="root")

    async def is_running(self, request_timeout: float | None = None) -> bool:
        return await self.data._native.is_running(request_timeout)


class E2BPlugin(DataPlanePlugin[E2BSandbox, AsyncE2BSandbox]):
    """Select the E2B envd data protocol for one or more sandbox handles."""

    def __init__(self):
        super().__init__(sync=E2BSandbox, asynchronous=AsyncE2BSandbox,
                         bind=_SyncSession, bind_async=_AsyncSession, uses_envd=True)
