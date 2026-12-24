# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Exercise the public Git handles against temporary repositories and a private HTTP remote."""
import asyncio
import base64
import functools
import inspect
import os
import subprocess
import threading
from urllib.parse import quote as quote_url
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from e2b import CommandExitException, CommandResult
from e2b.exceptions import GitAuthException, GitUpstreamException, InvalidArgumentException
from e2b.sandbox_sync.git import Git as Upstream
from e2b.sandbox_async.git import Git as AsyncUpstream

from agent_sandbox_sdk import AgentSandbox
from agent_sandbox_e2b import E2BPlugin
from agent_sandbox_sdk.models import ApiMetadata, SandboxConnectionInfo, SandboxConnectionResult


def _handle(async_mode):
    meta = ApiMetadata(status_code=200, headers={})
    info = SandboxConnectionInfo(api_metadata=meta, sandbox_id="test-instance", team_id="test-team",
                                 domain="sandbox.example", access_token="instance-token",
                                 state="running", on_timeout="kill", auto_resume=False)
    connection = SandboxConnectionResult(api_metadata=meta, sandbox=info, code="OK", message="", request_id="unit")
    plugin = E2BPlugin(envd_version="0.6.1", envd_url="http://127.0.0.1:12345")
    client = AgentSandbox(endpoint="sandbox.example", data_plane=plugin)
    sandbox = client.AsyncSandbox if async_mode else client.Sandbox
    return sandbox(connection=connection)


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_repository_workflow(tmp_path, monkeypatch, async_mode):
    client = _handle(async_mode)
    repo, bare, clone = ("work 'tree", "remote.git", "clone 'dir")
    filename = "quote ' and space.txt"
    name, password = "sample", "fixture /?#@:'% value"
    fixture = {"HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
    options = {"envs": fixture, "user": "guest", "cwd": str(tmp_path), "timeout": 0, "request_timeout": 4}
    calls = []

    def local(command, *, envs=None, user=None, cwd=None, timeout=None, request_timeout=None):
        assert user == "guest" and cwd == str(tmp_path) and timeout == 0 and request_timeout == 4
        assert envs["GIT_TERMINAL_PROMPT"] == "0" and password not in command and quote_url(password, safe="") not in command
        outcome = subprocess.run(["/bin/sh", "-c", command], cwd=cwd,
                                 env={"PATH": os.defpath, "LC_ALL": "C", **envs},
                                 capture_output=True, text=True, timeout=10)
        calls.append(outcome.returncode)
        if outcome.returncode:
            raise CommandExitException(outcome.stderr, outcome.stdout, outcome.returncode, None)
        return CommandResult(outcome.stderr, outcome.stdout, outcome.returncode, None)

    async def async_local(*args, **kwargs):
        return local(*args, **kwargs)

    monkeypatch.setattr(client.commands, "run", async_local if async_mode else local)
    helper = client.git
    upstream = AsyncUpstream if async_mode else Upstream
    public = lambda obj: {n: inspect.signature(m) for n, m in inspect.getmembers(obj, inspect.isfunction) if not n.startswith("_")}
    assert public(type(helper)) == public(upstream)
    assert client.git is helper

    def call(method, *args, **kwargs):
        value = method(*args, **kwargs, **options)
        return asyncio.run(value) if async_mode else value

    assert call(helper.init, repo, initial_branch="main").exit_code == 0
    assert call(helper.init, bare, bare=True, initial_branch="main").exit_code == 0
    assert call(helper.init, "-reports", bare=True, initial_branch="reports").exit_code == 0
    assert (tmp_path / "-reports" / "HEAD").read_text().strip() == "ref: refs/heads/reports"
    call(helper.configure_user, "Sample", "dev@example.invalid", scope="local", path=repo)
    call(helper.set_config, "demo.value", "two words", scope="local", path=repo)
    assert call(helper.get_config, "demo.value", scope="local", path=repo) == "two words"
    assert call(helper.get_config, "demo.absent", scope="local", path=repo) is None
    path = tmp_path / repo / filename
    path.write_text("first\n")
    status = call(helper.status, repo)
    assert status.has_untracked and status.current_branch == "main"
    call(helper.add, repo, files=[filename])
    assert call(helper.status, repo).staged_count == 1
    call(helper.commit, repo, "quoted ' message", author_name="Author", author_email="tester@example.invalid", allow_empty=True)
    assert call(helper.status, repo).is_clean
    call(helper.create_branch, repo, "feature/quoted'branch")
    assert call(helper.branches, repo).current_branch == "feature/quoted'branch"
    call(helper.checkout_branch, repo, "main")
    call(helper.delete_branch, repo, "feature/quoted'branch", force=True)
    with pytest.raises(CommandExitException):
        call(helper.create_branch, repo, "invalid branch")
    path.write_text("second\n")
    call(helper.add, repo, all=False)
    call(helper.reset, repo, mode="mixed", target="HEAD", paths=[filename])
    call(helper.restore, repo, [filename], source="HEAD", staged=False, worktree=True)
    assert path.read_text() == "first\n"
    with pytest.raises(InvalidArgumentException):
        call(helper.restore, repo, [filename], staged=False, worktree=False)
    with pytest.raises(GitUpstreamException):
        call(helper.pull, repo)
    assert call(helper.remote_get, repo, "origin") is None
    call(helper.remote_add, repo, "origin", str(tmp_path / bare), fetch=True, overwrite=True)
    assert call(helper.remote_get, repo, "origin") == str(tmp_path / bare)
    call(helper.push, repo, remote="origin", branch="main")
    call(helper.clone, str(tmp_path / bare), clone, branch="main")
    path.write_text("second\n")
    call(helper.add, repo)
    call(helper.commit, repo, "second")
    call(helper.push, repo, set_upstream=False)
    call(helper.pull, clone)
    assert (tmp_path / clone / filename).read_text() == "second\n"
    # Use file:// for depth and a branch with different contents from remote HEAD.
    call(helper.create_branch, repo, "topic")
    path.write_text("topic only\n")
    call(helper.add, repo)
    call(helper.commit, repo, "topic")
    call(helper.push, repo, remote="origin", branch="topic")
    call(helper.checkout_branch, repo, "main")
    call(helper.clone, (tmp_path / bare).as_uri(), "shallow", branch="topic", depth=1)
    assert (tmp_path / "shallow" / filename).read_text() == "topic only\n"
    assert call(helper.status, "shallow").current_branch == "topic"
    count = subprocess.check_output(["git", "rev-list", "--count", "HEAD"], cwd=tmp_path / "shallow",
                                    env={"PATH": os.defpath, **fixture}, text=True)
    assert count.strip() == "1"

    # A static bare repository supports authenticated fetch/clone over dumb HTTP.
    local("git update-server-info", envs={**fixture, "GIT_TERMINAL_PROMPT": "0",
          "GIT_DIR": str(tmp_path / bare)}, user="guest", cwd=str(tmp_path), timeout=0, request_timeout=4)
    expected = "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()
    class ProtectedRepo(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def list_directory(self, path):
            self.send_error(403)
            return None
        def do_GET(self):
            if self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="test-git"')
                self.end_headers()
                return
            if not self.path.startswith("/remote.git/"):
                self.path = "/remote.git/" + self.path.lstrip("/")
            super().do_GET()

    with ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(ProtectedRepo, directory=str(tmp_path))) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/{bare}"
            with pytest.raises(GitAuthException) as rejected:
                call(helper.clone, url, "refused", username=name, password="bad-test-password")
            assert "bad-test-password" not in str(rejected.value)
            assert "bad-test-password" not in str(rejected.value.__cause__)
            call(helper.clone, url, "private", username=name, password=password)
            assert (tmp_path / "private" / filename).read_text() == "second\n"
            assert call(helper.remote_get, "private", "origin") == url
            call(helper.pull, "private", username=name, password=password)
            call(helper.commit, "private", "unpublished", author_name="Author", author_email="a@example.invalid", allow_empty=True)
            with pytest.raises(CommandExitException):
                call(helper.push, "private", "origin", "main", username=name, password=password)
            assert call(helper.remote_get, "private", "origin") == url
            call(helper.clone, url, "stored", username=name, password=password, dangerously_store_credentials=True)
            from urllib.parse import unquote, urlsplit
            assert unquote(urlsplit(call(helper.remote_get, "stored", "origin")).password) == password
            stored_url = call(helper.remote_get, "stored", "origin")
            call(helper.remote_add, "private", "configured", stored_url, overwrite=True)
            assert call(helper.remote_get, "private", "configured") == stored_url
            before = set(tmp_path.iterdir())
            call(helper.clone, url.rsplit("/", 1)[0] + "/", username=name, password=password, dangerously_store_credentials=True)
            [default_dir] = set(tmp_path.iterdir()) - before
            assert (default_dir / filename).read_text() == "second\n"
            assert unquote(urlsplit(call(helper.remote_get, str(default_dir), "origin")).password) == password
        finally:
            server.shutdown()
            thread.join()

    call(helper.checkout_branch, repo, "HEAD~1")
    detached = call(helper.status, repo)
    assert detached.detached and detached.current_branch is None
    branches = call(helper.branches, repo)
    assert branches.current_branch in branches.branches and "detached" in branches.current_branch

    call(helper.dangerously_authenticate, name, password, host="git.example.invalid", protocol="https")
    from urllib.parse import unquote
    assert password in unquote((tmp_path / ".git-credentials").read_text())
    assert len(calls) > 19
