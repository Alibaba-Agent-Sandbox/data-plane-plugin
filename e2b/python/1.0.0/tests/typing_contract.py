"""Run a type checker on the same handles used by the HTTP tests."""

from typing_extensions import assert_type
from agent_sandbox_sdk import AgentSandbox
from agent_sandbox_e2b import AsyncE2BSandbox, E2BPlugin, E2BSandbox
from e2b.sandbox_async.filesystem.filesystem import Filesystem as AsyncFilesystem
from e2b.sandbox_sync.filesystem.filesystem import Filesystem


async def check() -> None:
    client = AgentSandbox(endpoint="sandbox.example", data_plane=E2BPlugin())
    sb = client.Sandbox.create(team_id="team", template_id="base")
    assert_type(sb, E2BSandbox)
    assert_type(sb.files, Filesystem)
    assert_type(sb.connect(), E2BSandbox)
    assert_type(sb.with_options(), E2BSandbox)
    assert_type(sb.files.read("/tmp/example"), str)
    assert_type(sb.commands.run("echo hello").stdout, str)
    assert_type(sb.download_url("/tmp/example"), str)
    other = AgentSandbox(endpoint="sandbox.example", data_plane=None)
    remote = await other.AsyncSandbox.connect("id", team_id="team", data_plane=E2BPlugin())
    assert_type(remote, AsyncE2BSandbox)
    assert_type(remote.files, AsyncFilesystem)
    assert_type(await remote.files.read("/tmp/example"), str)
    assert_type(await remote.connect(), AsyncE2BSandbox)
    assert_type((await remote.commands.run("echo hello")).stdout, str)
