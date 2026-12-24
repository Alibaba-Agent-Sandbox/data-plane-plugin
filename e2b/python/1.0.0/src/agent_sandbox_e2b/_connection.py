# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Resolve envd addresses, then discover a missing version on an authorized route."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
from agent_sandbox_sdk import DataConnection
from e2b import ConnectionConfig
from packaging.version import InvalidVersion, Version

from ._transport import _REGIONAL_DOMAIN, log_response


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _origin(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    error = f"{name} must be an HTTPS origin (HTTP is also allowed on loopback)"
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError(error)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        parsed.port  # Also validate the port before handing it to a second URL parser.
    except ValueError:
        raise ValueError(error) from None
    if (
        not host
        or not (parsed.scheme == "https" or (parsed.scheme == "http" and _loopback(host)))
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or any(ch in value for ch in ("?", "#", "\\", " "))
    ):
        raise ValueError(error)
    return value.rstrip("/")


def _version(value: str | None) -> Version | None:
    if not value or len(value) > 128:
        return None
    # A verified regional build reports this string in the health header.
    if value == "0.6.1-microsandbox-20260602":
        return Version("0.6.1")
    try:
        parsed = Version(value)
    except InvalidVersion:
        return None
    return parsed if parsed.local is None and str(parsed) == value else None


@dataclass(frozen=True, repr=False)
class EnvdOptions:
    api: str | None
    direct: str | None
    version: Version | None

    @classmethod
    def parse(cls, api: str | None, direct: str | None, version: str | None) -> EnvdOptions:
        if version is not None and (not isinstance(version, str) or _version(version) is None):
            raise ValueError("envd_version must be a valid envd version")
        return cls(_origin(api, "envd_url"), _origin(direct, "envd_direct_url"), _version(version))

    def resolve(self, ctx: DataConnection) -> EnvdOptions:
        """Caller routes are trusted explicitly. Only the SDK's verified domain allows inference."""
        api = self.api or ctx.sandbox_url or None
        direct = self.direct or ctx.sandbox_url or None
        if not api and not direct and ctx.domain:
            api = direct = f"https://{ctx.get_host(ConnectionConfig.envd_port)}"

        # The raw receipt is only used to rule out contradictions. Never derive an
        # address or enable business ports from an unconfirmed receipt domain.
        host = (ctx.receipt_domain or "").lower().partition(":")[0].rstrip(".")
        issued = _REGIONAL_DOMAIN.fullmatch(host)
        region = issued[1].removesuffix("-vpc") if issued else None
        for name, url in (("envd_url", api), ("envd_direct_url", direct)):
            if not url:
                continue
            label, _, suffix = (urlsplit(url).hostname or "").rstrip(".").partition(".")
            regional = _REGIONAL_DOMAIN.fullmatch(suffix)
            if regional:
                location = regional[1].removesuffix("-vpc")
                if region and region != location:
                    raise ValueError(f"{name} identifies a different region")
                region = location
            if not suffix or (suffix != host and not regional):
                continue
            if re.fullmatch(r"[0-9]+-[^.]+", label) and label != f"{ConnectionConfig.envd_port}-{ctx.sandbox_id.lower()}":
                raise ValueError(f"{name} identifies a different instance or service port")
            if name == "envd_direct_url" and label == "sandbox":
                # The shared gateway needs routing headers that URL consumers lack.
                if self.direct:
                    raise ValueError("envd_direct_url requires an instance-specific file origin")
                direct = None
        return EnvdOptions(api, direct, _version(ctx.service_version) or self.version)

    def _probe(self, ctx: DataConnection) -> httpx.Request | None:
        route = self.resolve(ctx)
        if route.version or not route.api or not ctx.access_token:
            return None
        headers = {"X-Access-Token": ctx.access_token}
        if self.api or ctx.sandbox_url:
            headers["E2b-Sandbox-Id"] = ctx.sandbox_id
            headers["E2b-Sandbox-Port"] = str(ConnectionConfig.envd_port)
        if ctx.user_agent:
            headers["User-Agent"] = ctx.user_agent
        return httpx.Request("GET", f"{route.api}/health", headers=headers)

    def prepare(self, ctx: DataConnection) -> DataConnection:
        request = self._probe(ctx)
        if request is not None:
            try:
                with httpx.Client(**_http_options(ctx)) as client:
                    response = client.send(request, stream=True)
                    try:
                        return _with_version(ctx, response)
                    finally:
                        response.close()
            except httpx.RequestError:
                pass  # Keep the control receipt available when discovery fails.
        return ctx

    async def prepare_async(self, ctx: DataConnection) -> DataConnection:
        request = self._probe(ctx)
        if request is not None:
            try:
                async with httpx.AsyncClient(**_http_options(ctx)) as client:
                    response = await client.send(request, stream=True)
                    try:
                        return _with_version(ctx, response)
                    finally:
                        await response.aclose()
            except httpx.RequestError:
                pass
        return ctx


def _http_options(ctx: DataConnection) -> dict:
    options: dict = {"timeout": min(ctx.request_timeout or 5.0, 5.0), "follow_redirects": False}
    if ctx.proxy == "":
        options.update(trust_env=False, verify=httpx.create_ssl_context(trust_env=True))
    elif ctx.proxy is not None:
        options["proxy"] = ctx.proxy
    return options


def _with_version(ctx: DataConnection, response: httpx.Response) -> DataConnection:
    if ctx.debug:
        log_response(ctx, response)
    elif ctx.logger is not None:
        ctx.logger.debug("GET %s returned HTTP %s", response.request.url.host, response.status_code)
    headers = response.headers.get_list("X-Envd-Version")
    if response.is_success and len(headers) == 1 and (version := _version(headers[0])):
        return replace(ctx, service_version=str(version))
    return ctx
