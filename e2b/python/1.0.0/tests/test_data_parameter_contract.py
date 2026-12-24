# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""The installed SDK must expose each supported E2B operation and its entire parameter list."""
import inspect

from agent_sandbox_e2b import plugin
from agent_sandbox_sdk import AsyncSandboxHandle, SandboxHandle
from e2b.sandbox_async.commands.command_handle import AsyncCommandHandle
from e2b.sandbox_async.filesystem.filesystem import AsyncFileStreamReader, AsyncWatchHandle
from e2b.sandbox_sync.commands.command_handle import CommandHandle
from e2b.sandbox_sync.filesystem.filesystem import FileStreamReader, WatchHandle, WriteInfo

FAMILIES = {
    "sandbox": (plugin.E2BSandbox, plugin.AsyncE2BSandbox),
    "commands": (plugin.Commands, plugin.AsyncCommands),
    "pty": (plugin.Pty, plugin.AsyncPty),
    "files": (plugin.Filesystem, plugin.AsyncFilesystem),
    "command_handle": (CommandHandle, AsyncCommandHandle),
    "watch_handle": (WatchHandle, AsyncWatchHandle),
    "file_stream": (FileStreamReader, AsyncFileStreamReader),
    "write_info": (WriteInfo, WriteInfo),
}

# A slash separates the synchronous and asynchronous parameters when they differ.
EXPECTED = {
    "sandbox.download_url": "path,user,use_signature_expiration",
    "sandbox.get_mcp_url": "",
    "sandbox.get_mcp_token": "",
    "sandbox.is_running": "request_timeout",
    "sandbox.upload_url": "path,user,use_signature_expiration",
    "commands.close_stdin": "pid,request_timeout",
    "commands.connect": "pid,timeout,request_timeout/pid,timeout,request_timeout,on_stdout,on_stderr",
    "commands.kill": "pid,request_timeout",
    "commands.list": "request_timeout",
    "commands.run": "cmd,background,envs,user,cwd,on_stdout,on_stderr,stdin,timeout,request_timeout",
    "commands.send_stdin": "pid,data,request_timeout",
    "pty.connect": "pid,timeout,request_timeout/pid,on_data,timeout,request_timeout",
    "pty.create": "size,user,cwd,envs,timeout,request_timeout/size,on_data,user,cwd,envs,timeout,request_timeout",
    "pty.kill": "pid,request_timeout",
    "pty.resize": "pid,size,request_timeout",
    "pty.send_stdin": "pid,data,request_timeout",
    "files.exists": "path,user,request_timeout",
    "files.get_info": "path,user,request_timeout",
    "files.list": "path,depth,user,request_timeout",
    "files.make_dir": "path,user,request_timeout",
    "files.read": "path,format,user,request_timeout,gzip,stream_idle_timeout",
    "files.remove": "path,user,request_timeout",
    "files.rename": "old_path,new_path,user,request_timeout",
    "files.watch_dir": "path,user,request_timeout,recursive,include_entry,allow_network_mounts/path,on_event,on_exit,user,request_timeout,timeout,recursive,include_entry,allow_network_mounts",
    "files.write": "path,data,user,request_timeout,gzip,use_octet_stream,metadata",
    "files.write_files": "files,user,request_timeout,gzip,use_octet_stream,metadata",
    "command_handle.close_stdin": "request_timeout",
    "command_handle.disconnect": "",
    "command_handle.kill": "",
    "command_handle.send_stdin": "data,request_timeout",
    "command_handle.wait": "on_pty,on_stdout,on_stderr/",
    "watch_handle.get_new_events": "request_timeout/-",
    "watch_handle.stop": "request_timeout/",
    "file_stream.aclose": "-/",
    "file_stream.close": "/-",
    "write_info.from_dict": "payload",
}


def test_installed_e2b_public_parameter_inventory():
    observed = {}
    for family, classes in FAMILIES.items():
        signatures = []
        for cls, base in zip(classes, (SandboxHandle, AsyncSandboxHandle)):
            inherited = dir(base) if family == "sandbox" else ()
            signatures.append({
                name: ",".join(p for p in inspect.signature(fun).parameters if p not in ("self", "cls"))
                for name, fun in inspect.getmembers(cls, lambda f: inspect.isfunction(f) or inspect.ismethod(f))
                if not name.startswith("_") and name not in inherited
            })
        sync, async_ = signatures
        for method in sync.keys() | async_.keys():
            a, b = sync.get(method, "-"), async_.get(method, "-")
            observed[f"{family}.{method}"] = a if a == b else f"{a}/{b}"
    assert observed == EXPECTED


def test_pop_recipe_helpers_match_upstream_arguments_but_return_local_type():
    from typing import get_type_hints

    from agent_sandbox_sdk import AgentSandbox
    from e2b.template.main import TemplateBuilder

    recipe = type(AgentSandbox(endpoint="sandbox.example").Template().from_image("base"))

    def parameters(fn):
        return [(name, p.kind, p.default) for name, p in inspect.signature(fn).parameters.items()]

    for method in ("remove", "rename", "make_dir", "make_symlink", "pip_install", "npm_install",
                   "bun_install", "apt_install", "git_clone"):
        native = getattr(TemplateBuilder, method)
        local = getattr(recipe, method)
        assert parameters(local) == parameters(native)
        assert get_type_hints(local) == {**get_type_hints(native), "return": recipe}
