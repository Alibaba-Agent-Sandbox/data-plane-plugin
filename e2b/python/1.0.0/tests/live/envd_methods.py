# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Exercise public sandbox methods on a disposable instance supplied by envd_current.py.

Each numbered function has independent setup and an observable assertion. Credentials
arrive on stdin from the ownership/cleanup process and never appear in the report.
"""
import argparse
import asyncio
import inspect
import json
import logging
import secrets
import ssl
import sys
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit

import httpx
from e2b import CommandExitException, FileType, PtySize, SandboxException
from e2b.sandbox.filesystem.filesystem import WriteInfo
from e2b.sandbox.filesystem.watch_handle import FilesystemEventType

from agent_sandbox_sdk import AgentSandbox, models
from agent_sandbox_e2b import E2BPlugin


async def call(method, *args, **kwargs):
    result = method(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


class Checks:
    def __init__(self, sb, source, mode, direct):
        self.sb = sb
        self.source = source
        self.mode = mode
        self.direct = direct
        self.root = "/tmp/sdk-acceptance-" + secrets.token_hex(8)
        self.http = httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=10,
                                 limits=httpx.Limits(max_keepalive_connections=0))
        self.observations = {}

    def path(self, name):
        return self.root + "/" + name

    async def read(self, path):
        return await call(self.sb.files.read, path, format="bytes", request_timeout=7)

    async def write(self, path, data):
        return await call(self.sb.files.write, path, data, request_timeout=7)

    async def command(self, text, **options):
        return await call(self.sb.commands.run, text, timeout=18, request_timeout=7, **options)

    async def terminal(self, output):
        extra = {"on_data": output.append} if self.mode == "async" else {}
        return await call(self.sb.pty.create, PtySize(rows=28, cols=82), timeout=22,
                          request_timeout=7, **extra)

    async def wait_terminal(self, handle, output):
        options = {"on_pty": output.append} if self.mode == "sync" else {}
        return await call(handle.wait, **options)

    async def stopped(self, pid):
        for _ in range(12):
            live = await call(self.sb.commands.list, request_timeout=7)
            if all(p.pid != pid for p in live):
                return
            await asyncio.sleep(0.1)
        raise AssertionError("owned process still listed after kill")

    async def D01_is_running(self):
        assert await call(self.sb.is_running, request_timeout=7) is True

    def signed(self, operation, path):
        url = operation(path, use_signature_expiration=60)
        parsed = urlsplit(url)
        assert parsed.scheme + "://" + parsed.netloc == self.direct
        assert parsed.path == "/files"
        query = parse_qs(parsed.query)
        assert query["path"] == [path] and query["signature"]
        assert self.source["envdAccessToken"] not in url
        return url

    async def D02_download_url(self):
        path, payload = self.path("for-download"), b"download\x00sdk"
        await self.write(path, payload)
        url = self.signed(self.sb.download_url, path)
        response = self.http.get(url)
        self.observations["D02_url_only_http"] = response.status_code
        if response.status_code in (401, 403):
            response = self.http.get(url, headers={"X-Access-Token": self.source["envdAccessToken"]})
        self.observations["D02_authorized_http"] = response.status_code
        assert response.status_code == 200 and response.content == payload, "signed download readback"

    async def D03_upload_url(self):
        path, payload = self.path("for-upload"), b"upload\x00sdk"
        url = self.signed(self.sb.upload_url, path)
        files = {"file": ("input.bin", payload, "application/octet-stream")}
        self.observations["D03_stage"] = "url-without-header"
        response = self.http.post(url, files=files)
        self.observations["D03_url_only_http"] = response.status_code
        if response.status_code in (401, 403):
            self.observations["D03_stage"] = "verify-rejected-write"
            assert not await call(self.sb.files.exists, path)
            self.observations["D03_stage"] = "url-with-instance-header"
            response = self.http.post(url, files=files,
                                      headers={"X-Access-Token": self.source["envdAccessToken"]})
        self.observations["D03_authorized_http"] = response.status_code
        assert response.is_success and await self.read(path) == payload, "signed upload readback"

    async def D04_get_host(self):
        host = self.sb.get_host(49983)
        assert "https://" + host == self.direct
        result = self.http.get("https://" + host + "/health",
                               headers={"X-Access-Token": self.source["envdAccessToken"]})
        self.observations["D04_health_http"] = result.status_code
        assert result.status_code in (200, 204), "envd health on resolved host"

    async def D05_commands_list(self):
        handle = await self.command("exec sleep 23", background=True)
        try:
            rows = await call(self.sb.commands.list, request_timeout=7)
            assert any(p.pid == handle.pid and p.cmd and p.args for p in rows)
        finally:
            await call(handle.kill)

    async def D06_commands_kill(self):
        handle = await self.command("exec sleep 25", background=True)
        assert await call(self.sb.commands.kill, handle.pid, request_timeout=7) is True
        await self.stopped(handle.pid)

    async def D07_commands_send_stdin(self):
        handle = await self.command('read -r value; printf "pid-%s" "$value"', stdin=True, background=True)
        await call(self.sb.commands.send_stdin, handle.pid, "method-7\n", request_timeout=7)
        result = await call(handle.wait)
        assert result.stdout == "pid-method-7" and result.exit_code == 0

    async def D08_commands_close_stdin(self):
        handle = await self.command('cat; printf "received-eof"', stdin=True, background=True)
        await call(self.sb.commands.close_stdin, handle.pid, request_timeout=7)
        assert (await call(handle.wait)).stdout == "received-eof"

    async def D09_commands_run(self):
        out, err = [], []
        try:
            await self.command('printf "%s" "$CASE"; printf "stderr" >&2; exit 9',
                               envs={"CASE": "stdout"}, on_stdout=out.append, on_stderr=err.append)
        except CommandExitException as exc:
            assert (exc.exit_code, exc.stdout, exc.stderr) == (9, "stdout", "stderr")
        else:
            raise AssertionError("nonzero command returned success")
        assert ("".join(out), "".join(err)) == ("stdout", "stderr")

    async def D10_commands_connect(self):
        original = await self.command('read -r value; printf "reattached-%s" "$value"',
                                      stdin=True, background=True)
        await call(original.disconnect)
        resumed = await call(self.sb.commands.connect, original.pid, timeout=18, request_timeout=7)
        assert resumed.pid == original.pid
        await call(self.sb.commands.send_stdin, resumed.pid, b"10\n")
        assert (await call(resumed.wait)).stdout == "reattached-10"

    async def D11_pty_kill(self):
        handle = await self.terminal([])
        assert await call(self.sb.pty.kill, handle.pid, request_timeout=7) is True
        await self.stopped(handle.pid)

    async def D12_pty_send_stdin(self):
        output = []
        handle = await self.terminal(output)
        await call(self.sb.pty.send_stdin, handle.pid, b"printf 'reply-%03d\\n' 12; exit\n",
                   request_timeout=7)
        assert (await self.wait_terminal(handle, output)).exit_code == 0
        assert b"reply-012" in b"".join(output)

    async def D13_pty_create(self):
        output = []
        handle = await self.terminal(output)
        assert handle.pid > 0
        await call(self.sb.pty.send_stdin, handle.pid, b"stty size; exit\n")
        assert (await self.wait_terminal(handle, output)).exit_code == 0
        assert b"28 82" in b"".join(output)

    async def D14_pty_connect(self):
        original = await self.terminal([])
        await call(original.disconnect)
        output = []
        options = {"on_data": output.append} if self.mode == "async" else {}
        resumed = await call(self.sb.pty.connect, original.pid, timeout=20, request_timeout=7, **options)
        assert resumed.pid == original.pid
        await call(self.sb.pty.send_stdin, resumed.pid, b"printf 'connection-%03d\\n' 14; exit\n")
        assert (await self.wait_terminal(resumed, output)).exit_code == 0
        assert b"connection-014" in b"".join(output)

    async def D15_pty_resize(self):
        output = []
        handle = await self.terminal(output)
        await call(self.sb.pty.resize, handle.pid, PtySize(rows=37, cols=97), request_timeout=7)
        await call(self.sb.pty.send_stdin, handle.pid, b"stty size; exit\n")
        assert (await self.wait_terminal(handle, output)).exit_code == 0
        assert b"37 97" in b"".join(output)

    async def D16_files_read(self):
        path = self.path("read")
        await self.command("printf 'data\\000\\377' > " + path)
        binary = await self.read(path)
        assert isinstance(binary, bytearray) and binary == b"data\0\xff"

    async def D17_files_write(self):
        path = self.path("written")
        info = await self.write(path, b"file\0\xff")
        assert info.path == path and info.name == "written"
        assert (await self.command("od -An -tx1 " + path)).stdout.split() == ["66", "69", "6c", "65", "00", "ff"]

    async def D18_files_write_files(self):
        paths = [self.path("batch1"), self.path("batch2")]
        values = [b"one", b"two\0\xff"]
        result = await call(self.sb.files.write_files,
                            [{"path": p, "data": v} for p, v in zip(paths, values)], request_timeout=7)
        assert {item.path for item in result} == set(paths) and len(result) == 2
        assert [await self.read(p) for p in paths] == values

    async def D19_files_list(self):
        path = self.path("listed")
        await self.command("mkdir -p " + path + "/child; touch " + path + "/child/file")
        rows = await call(self.sb.files.list, path, depth=2, request_timeout=7)
        assert {(r.path, r.type) for r in rows} == {(path + "/child", FileType.DIR), (path + "/child/file", FileType.FILE)}

    async def D20_files_exists(self):
        path = self.path("exists")
        assert await call(self.sb.files.exists, path, request_timeout=7) is False
        await self.write(path, b"x")
        assert await call(self.sb.files.exists, path, request_timeout=7) is True

    async def D21_files_get_info(self):
        path = self.path("info")
        await self.write(path, b"7 bytes")
        result = await call(self.sb.files.get_info, path, request_timeout=7)
        assert (result.name, result.path, result.size, result.type) == ("info", path, 7, FileType.FILE)

    async def D22_files_remove(self):
        path = self.path("removed")
        await self.write(path, b"before")
        assert await call(self.sb.files.remove, path, request_timeout=7) is None
        assert (await self.command("test ! -e " + path)).exit_code == 0

    async def D23_files_rename(self):
        before, after = self.path("before"), self.path("after")
        await self.write(before, "preserved")
        info = await call(self.sb.files.rename, before, after, request_timeout=7)
        assert (info.name, info.path) == ("after", after)
        assert await self.read(after) == b"preserved" and not await call(self.sb.files.exists, before)

    async def D24_files_make_dir(self):
        path = self.path("parent/child")
        assert await call(self.sb.files.make_dir, path, request_timeout=7) is True
        assert (await self.command("test -d " + path)).exit_code == 0
        assert await call(self.sb.files.make_dir, path, request_timeout=7) is False, "existing directory"

    async def watch_event(self, section):
        path = self.path(section)
        await call(self.sb.files.make_dir, path)
        events = []
        options = {"on_event": events.append, "timeout": 18} if self.mode == "async" else {}
        watcher = await call(self.sb.files.watch_dir, path, request_timeout=7, **options)
        try:
            await self.write(path + "/event.txt", "watch me")
            for _ in range(45):
                if self.mode == "sync":
                    events.extend(watcher.get_new_events(request_timeout=7))
                if any(PurePosixPath(ev.name).name == "event.txt"
                       and ev.type in (FilesystemEventType.CREATE, FilesystemEventType.WRITE) for ev in events):
                    return
                await asyncio.sleep(0.15)
            raise AssertionError("missing event for the written file")
        finally:
            await call(watcher.stop)

    async def D25_files_watch_dir(self):
        await self.watch_event("watch-main")

    async def H01_disconnect(self):
        handle = await self.command("exec sleep 25", background=True)
        await call(handle.disconnect)
        try:
            assert any(row.pid == handle.pid for row in await call(self.sb.commands.list))
        finally:
            await call(self.sb.commands.kill, handle.pid)

    async def H02_wait(self):
        out = []
        options = {"on_stdout": out.append} if self.mode == "async" else {}
        handle = await self.command("printf waiter", background=True, **options)
        options = {"on_stdout": out.append} if self.mode == "sync" else {}
        result = await call(handle.wait, **options)
        assert (result.stdout, result.exit_code, "".join(out)) == ("waiter", 0, "waiter")

    async def H03_kill(self):
        handle = await self.command("exec sleep 26", background=True)
        assert await call(handle.kill) is True
        await self.stopped(handle.pid)

    async def H04_send_stdin(self):
        handle = await self.command('read -r value; printf "handle-%s" "$value"', stdin=True, background=True)
        assert await call(handle.send_stdin, b"04\n", request_timeout=7) is None
        assert (await call(handle.wait)).stdout == "handle-04"

    async def H05_close_stdin(self):
        handle = await self.command('cat; printf "handle-eof"', stdin=True, background=True)
        assert await call(handle.close_stdin, request_timeout=7) is None
        assert (await call(handle.wait)).stdout == "handle-eof"

    async def H06_watch_stop(self):
        exits = []
        path = self.path("watch-stop")
        await call(self.sb.files.make_dir, path)
        options = {"on_event": lambda event: None, "on_exit": exits.append, "timeout": 18} if self.mode == "async" else {}
        watcher = await call(self.sb.files.watch_dir, path, request_timeout=7, **options)
        if self.mode == "async":
            await asyncio.sleep(0)
        assert await call(watcher.stop) is None
        if self.mode == "async":
            assert exits == [None], "async watcher did not notify clean termination"
        else:
            try:
                watcher.get_new_events()
            except SandboxException:
                return
            raise AssertionError("stopped watcher accepted another poll")

    async def H07_watch_get_new_events(self):
        await self.watch_event("watch-poll")

    async def H08_stream_close(self):
        path = self.path("stream-close")
        await self.write(path, b"stream")
        stream = self.sb.files.read(path, format="stream", request_timeout=7)
        stream.close()
        stream.close()
        try:
            next(stream)
        except (httpx.StreamClosed, StopIteration):
            return
        raise AssertionError("sync closed stream still yielded unread bytes")

    async def H09_stream_aclose(self):
        path = self.path("stream-aclose")
        await self.write(path, b"stream")
        stream = await self.sb.files.read(path, format="stream", request_timeout=7)
        await stream.aclose()
        await stream.aclose()
        try:
            await anext(stream)
        except (httpx.StreamClosed, StopAsyncIteration):
            return
        raise AssertionError("async closed stream still yielded unread bytes")

    async def H10_write_info_from_dict(self):
        info = WriteInfo.from_dict({"name": "payload", "path": "/work/payload", "type": "file"})
        assert (info.path, info.name, info.type) == ("/work/payload", "payload", FileType.FILE)
        try:
            WriteInfo.from_dict({"name": "missing-path"})
        except KeyError:
            return
        raise AssertionError("missing path accepted")


def error_detail(exc):
    detail = {"error": type(exc).__name__}
    if type(exc) is AssertionError and exc.args and isinstance(exc.args[0], str):
        # Only constant assertion messages from this module are reportable.
        if exc.args[0] in ("signed upload readback", "signed download readback", "envd health on resolved host", "existing directory",
                           "missing event for the written file", "async watcher did not notify clean termination",
                           "owned process still listed after kill", "sync closed stream still yielded unread bytes",
                           "async closed stream still yielded unread bytes"):
            detail["assertion"] = exc.args[0]
    if isinstance(getattr(exc, "status_code", None), int):
        detail["status_code"] = exc.status_code
    enum_code = getattr(exc, "code", None)
    if enum_code is not None and isinstance(getattr(enum_code, "name", None), str):
        detail["rpc_code"] = enum_code.name
    low = str(exc).lower()
    for term in ("unimplemented", "not found", "deadline exceeded", "not supported", "timed out",
                 "stream closed", "connection reset", "access denied", "invalid argument",
                 "server disconnected", "eof", "protocol", "connection refused", "too many",
                 "sandbox has been stopped", "502", "503", "504", "transport error", "request expired"):
        if term in low:
            detail["category"] = term
            break
    return detail


def bind_sandbox(source, mode):
    # Only per-instance data fields come from the actual service. The synthetic
    # POP envelope is a test input, never used for a cloud control call.
    direct = "https://49983-" + source["sandboxID"] + "." + source["domain"]
    plugin = E2BPlugin(envd_url=direct, envd_direct_url=direct, envd_version=source["envdVersion"])
    client = AgentSandbox(endpoint="sandbox." + source["region"] + ".aliyuncs.com", data_plane=plugin)
    meta = models.ApiMetadata(status_code=200, headers={})
    sandbox = models.SandboxConnectionInfo(
        api_metadata=meta, team_id="test-fixture-only", state="running", on_timeout="kill",
        auto_resume=False, sandbox_id=source["sandboxID"], domain=source["domain"],
        access_token=source["envdAccessToken"])
    binding = models.SandboxConnectionResult(
        api_metadata=meta, sandbox=sandbox, request_id="fixture", code="OK", message="")
    sandbox_type = client.AsyncSandbox if mode == "async" else client.Sandbox
    return sandbox_type(connection=binding), direct, "fixture-target-envelope-real-current-envd"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("sync", "async"), required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--only", nargs="+")
    options = parser.parse_args()
    if not __debug__:
        parser.error("run without Python optimization so assertions are enabled")
    method_names = {name.split("_", 1)[0]: name for name in vars(Checks)
                    if "_" in name and name[0] in "DH" and name[1:3].isdigit() and name[3] == "_"}
    if options.only and (set(options.only) - method_names.keys() or len(set(options.only)) != len(options.only)):
        parser.error("unknown or duplicate method ID")
    selected_ids = set(options.only or method_names)
    not_applicable = {"H07", "H08"} if options.mode == "async" else {"H09"}
    if not selected_ids - not_applicable:
        parser.error("none of the selected methods apply to this mode")
    source = json.load(sys.stdin)
    installed = version("agent-sandbox-python-sdk")
    sb, direct, method = bind_sandbox(source, options.mode)
    checks = Checks(sb, source, options.mode, direct)
    report = {"version": installed, "plugin": version("agent-sandbox-e2b"), "mode": options.mode, "binding": method,
              "envd_version": source["envdVersion"], "observations": checks.observations,
              "methods": {item: {"status": "N/A" if item in not_applicable else "NOT_RUN"}
                          for item in selected_ids}}

    def publish():
        destination = Path(options.output)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, indent=2, sort_keys=True))
        temporary.replace(destination)

    publish()
    try:
        await checks.command("mkdir -m 700 " + checks.root)
        for ident in sorted(selected_ids - not_applicable):
            try:
                await getattr(checks, method_names[ident])()
            except (Exception, asyncio.CancelledError) as exc:
                report["methods"][ident] = {"status": "FAIL", **error_detail(exc)}
            else:
                row = {"status": "PASS"}
                if ident == "H10":
                    row["scope"] = "local-output-model"
                if ident in ("D02", "D03"):
                    key = ident + "_url_only_http"
                    row["url_only_http"] = checks.observations[key]
                    row["authorized_http"] = checks.observations[ident + "_authorized_http"]
                report["methods"][ident] = row
            publish()
    finally:
        checks.http.close()
    applicable = [report["methods"][item] for item in selected_ids - not_applicable]
    return int(not applicable or any(row["status"] != "PASS" for row in applicable))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        sys.exit(asyncio.run(main()))
    except Exception as error:
        print(json.dumps(error_detail(error)), file=sys.stderr)
        sys.exit(2)
