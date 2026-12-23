# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk cb0c63a (Apache-2.0).
# Maintained here for the independently versioned E2B Python plugin.
"""Use E2B Git with operation-scoped HTTP credentials for the chosen remote."""

from functools import wraps
from inspect import isawaitable, signature
from shlex import quote
from urllib.parse import quote as url_quote, unquote, urlsplit, urlunsplit

from e2b import CommandExitException
from e2b.exceptions import GitUpstreamException, InvalidArgumentException
from e2b.sandbox._git import build_push_args, build_pull_args, build_upstream_error_message, shell_escape
from e2b.sandbox_sync.git import Git as NativeGit
from e2b.sandbox_async.git import Git as NativeAsyncGit

_RUN = ("envs", "user", "cwd", "timeout", "request_timeout")
_APPROVE = """printf '%s\\n' "protocol=$SDK_GIT_PROTOCOL" "host=$SDK_GIT_HOST" "username=$SDK_GIT_USERNAME" "password=$SDK_GIT_PASSWORD" '' | git credential approve"""


def _bind(method, self, args, kwargs):
    bound = signature(method).bind(self, *args, **kwargs)
    bound.apply_defaults()
    return {key: value for key, value in bound.arguments.items() if key != "self"}


def _run_options(params):
    return {name: params[name] for name in _RUN}


def _init(owner, params):
    args = ["init"]
    if params["initial_branch"]:
        args.extend(["--initial-branch", params["initial_branch"]])
    if params["bare"]:
        args.append("--bare")
    args.extend(["--", params["path"]])
    return owner._run_git(args, None, **_run_options(params))


def _validate_fields(*values):
    if any(any(char in value for char in "\x00\r\n") for value in values):
        raise InvalidArgumentException("Git credential fields cannot contain NUL or a line break.")


def _http_url(value):
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidArgumentException("Git username and password require an HTTP(S) repository URL.")
    return parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1])


def _redact(result, password):
    if not password:
        return result
    for field in ("stdout", "stderr", "error"):
        value = getattr(result, field)
        if value:
            for secret in {password, url_quote(password, safe="")}:
                if len(password) < 4:
                    value = value.replace(":" + secret + "@", ":[redacted]@")
                else:
                    value = value.replace(secret, "[redacted]")
            setattr(result, field, value)
    return result


def _private_command(commands, command, variables, password, envs, kwargs):
    try:
        result = commands.run(command, envs={**(envs or {}), **variables}, **kwargs)
    except CommandExitException as exc:
        _redact(exc, password)
        raise
    if isawaitable(result):
        async def finish():
            try:
                return _redact(await result, password)
            except CommandExitException as exc:
                _redact(exc, password)
                raise
        return finish()
    return _redact(result, password)


class _RemoteURLCommands:
    def __init__(self, commands, url, password):
        self.commands, self.url, self.password = commands, url, password

    def run(self, command, *, envs=None, **kwargs):
        # Each argument in the upstream command is independently shell-quoted.
        command = command.replace(shell_escape(self.url), '"$SDK_GIT_ORIGIN"')
        return _private_command(self.commands, command, {"SDK_GIT_ORIGIN": self.url}, self.password, envs, kwargs)


def _remote_add(native_class, owner, params):
    url = params["url"]
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and parts.password:
        owner = native_class(_RemoteURLCommands(owner._commands, url, unquote(parts.password)))
    return native_class.remote_add(owner, **params)


class _CredentialCommands:
    """Supply a helper only for this Git subprocess and this remote URL."""

    def __init__(self, commands, url, username, password, stored_origin=None):
        _validate_fields(username, password)
        scope = urlunsplit(_http_url(url)._replace(query="", fragment=""))
        helper = """!f() { if test "$1" = get; then printf '%s\\n' "username=$SDK_GIT_USERNAME" "password=$SDK_GIT_PASSWORD"; fi; }; f"""
        config = quote(f"credential.{scope}.helper={helper}")
        self.commands = commands
        self.variables = {"SDK_GIT_USERNAME": username, "SDK_GIT_PASSWORD": password}
        # E2B's clone argv starts with (clone, URL). Git selects the directory and
        # records the origin in the same operation, including for a host-root URL.
        if stored_origin is not None:
            self.variables["SDK_GIT_ORIGIN"] = stored_origin
            invoke = 'shift 2; set -- clone "$SDK_GIT_ORIGIN" "$@"; '
        else:
            invoke = ""
        self.prefix = f'git() {{ {invoke}command git -c credential.helper= -c {config} "$@"; }}; '

    def run(self, command, *, envs=None, **kwargs):
        return _private_command(self.commands, self.prefix + command, self.variables, self.variables["SDK_GIT_PASSWORD"], envs, kwargs)


def _clone_plan(native_class, owner, params):
    url = params["url"]
    parts = urlsplit(url)
    username, password = params["username"], params["password"]
    if password and not username:
        raise InvalidArgumentException("Git clone requires a username when a password is supplied.")
    embedded = parts.scheme in ("http", "https") and parts.username is not None
    if not password and not embedded:
        return owner
    if not password:
        username, password = unquote(parts.username or ""), unquote(parts.password or "")
    clean = _http_url(url)
    params.update(url=urlunsplit(clean), username=None, password=None)
    stored = None
    if params["dangerously_store_credentials"]:
        if embedded and parts.password is None and not password:
            userinfo = url_quote(username, safe="")
        else:
            userinfo = url_quote(username, safe="") + ":" + url_quote(password, safe="")
        stored = urlunsplit(clean._replace(netloc=userinfo + "@" + clean.netloc))
    return native_class(_CredentialCommands(owner._commands, params["url"], username, password, stored))


def _transfer(native_class, owner, action, params, remote, url, run):
    helper = native_class(_CredentialCommands(owner._commands, url, params["username"], params["password"]))
    if action == "push":
        args = build_push_args(remote, remote=params["remote"], branch=params["branch"], set_upstream=params["set_upstream"])
    else:
        args = build_pull_args(params["remote"], params["branch"], remote)
    return helper._run_git(args, params["path"], **run)


def _sync_transfer(action):
    native = getattr(NativeGit, action)

    @wraps(native)
    def call(self, *args, **kwargs):
        p = _bind(native, self, args, kwargs)
        if not (p["username"] and p["password"]):
            return native(self, *args, **kwargs)
        run = _run_options(p)
        if action == "pull" and not p["remote"] and not p["branch"] and not self._has_upstream(p["path"], **run):
            raise GitUpstreamException(build_upstream_error_message(action))
        remote = self._resolve_remote_name(p["path"], p["remote"], **run)
        argv = ["remote", "get-url", *(["--push"] if action == "push" else []), "--", remote]
        url = self._run_git(argv, p["path"], **run).stdout.strip()
        return _transfer(NativeGit, self, action, p, remote, url, run)

    return call


def _async_transfer(action):
    native = getattr(NativeAsyncGit, action)

    @wraps(native)
    async def call(self, *args, **kwargs):
        p = _bind(native, self, args, kwargs)
        if not (p["username"] and p["password"]):
            return await native(self, *args, **kwargs)
        run = _run_options(p)
        if action == "pull" and not p["remote"] and not p["branch"] and not await self._has_upstream(p["path"], **run):
            raise GitUpstreamException(build_upstream_error_message(action))
        remote = await self._resolve_remote_name(p["path"], p["remote"], **run)
        argv = ["remote", "get-url", *(["--push"] if action == "push" else []), "--", remote]
        url = (await self._run_git(argv, p["path"], **run)).stdout.strip()
        return await _transfer(NativeAsyncGit, self, action, p, remote, url, run)

    return call


def _approve_run(params):
    username, password = params["username"], params["password"]
    if not username or not password:
        raise InvalidArgumentException("Git username and password are required.")
    host = params["host"].strip() or "github.com"
    protocol = params["protocol"].strip() or "https"
    _validate_fields(username, password, host, protocol)
    run = _run_options(params)
    return {**run, "envs": {**(run["envs"] or {}), "SDK_GIT_USERNAME": username, "SDK_GIT_PASSWORD": password,
                            "SDK_GIT_HOST": host, "SDK_GIT_PROTOCOL": protocol}}


class Git(NativeGit):
    push = _sync_transfer("push")
    pull = _sync_transfer("pull")

    @wraps(NativeGit.init)
    def init(self, *args, **kwargs):
        return _init(self, _bind(NativeGit.init, self, args, kwargs))

    @wraps(NativeGit.remote_add)
    def remote_add(self, *args, **kwargs):
        return _remote_add(NativeGit, self, _bind(NativeGit.remote_add, self, args, kwargs))

    @wraps(NativeGit.clone)
    def clone(self, *args, **kwargs):
        params = _bind(NativeGit.clone, self, args, kwargs)
        client = _clone_plan(NativeGit, self, params)
        return NativeGit.clone(client, **params)

    @wraps(NativeGit.dangerously_authenticate)
    def dangerously_authenticate(self, *args, **kwargs):
        p = _bind(NativeGit.dangerously_authenticate, self, args, kwargs)
        approve = _approve_run(p)
        self.set_config("credential.helper", "store", scope="global", **_run_options(p))
        return self._run_shell(_APPROVE, **approve)


class AsyncGit(NativeAsyncGit):
    push = _async_transfer("push")
    pull = _async_transfer("pull")

    @wraps(NativeAsyncGit.init)
    async def init(self, *args, **kwargs):
        return await _init(self, _bind(NativeAsyncGit.init, self, args, kwargs))

    @wraps(NativeAsyncGit.remote_add)
    async def remote_add(self, *args, **kwargs):
        return await _remote_add(NativeAsyncGit, self, _bind(NativeAsyncGit.remote_add, self, args, kwargs))

    @wraps(NativeAsyncGit.clone)
    async def clone(self, *args, **kwargs):
        params = _bind(NativeAsyncGit.clone, self, args, kwargs)
        client = _clone_plan(NativeAsyncGit, self, params)
        return await NativeAsyncGit.clone(client, **params)

    @wraps(NativeAsyncGit.dangerously_authenticate)
    async def dangerously_authenticate(self, *args, **kwargs):
        p = _bind(NativeAsyncGit.dangerously_authenticate, self, args, kwargs)
        approve = _approve_run(p)
        await self.set_config("credential.helper", "store", scope="global", **_run_options(p))
        return await self._run_shell(_APPROVE, **approve)
