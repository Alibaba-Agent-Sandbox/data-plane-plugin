# Contributing a data-plane plugin

Keep each package under `<protocol>/<language>/<plugin-version>/`. A version identifies the plugin distribution. The host SDK and the service protocol have separate versions.

Use the [public Python extension API](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/blob/e3a4c6be1853969c3df3a1db418e67da7bd34949/docs/client-options.md#为沙箱选择数据面插件). A plugin provides a sync and an async handle class plus two local constructors. Both constructors are ordinary functions. The async constructor returns a client with async operations. Use the connection for the current sandbox only and release local resources through `close` or `aclose` if needed.

The default `access="traffic"` passes the business credential only for a verified route. The instance protocol uses `access="instance"` to receive the separate instance credential. An optional `prepare` or `prepare_async` hook runs once after a successful remote create or connect. It receives the timeout for the current call and may return a new connection with a refined `service_version`. A bound reconnect preserves the timeout for future data requests. Keep the handle usable for cleanup on failure. Local binding and option views skip this remote preparation.

A template can expose just its business service. The following example provides a report URL without adding a file or command interface.

```python
from agent_sandbox_sdk import AsyncSandboxHandle, DataConnection, DataPlanePlugin, SandboxHandle

class Reports:
    def __init__(self, connection: DataConnection):
        self.url = f"https://{connection.get_host(8080)}/reports"

class ReportHandle(SandboxHandle[Reports]):
    @property
    def reports(self) -> Reports:
        return self.data

class AsyncReportHandle(AsyncSandboxHandle[Reports]):
    @property
    def reports(self) -> Reports:
        return self.data

plugin = DataPlanePlugin(sync=ReportHandle, asynchronous=AsyncReportHandle,
                         bind=Reports, bind_async=Reports)
```

Callers can now use `sb.reports.url` on handles created with `data_plane=plugin`. Only use trusted plugins. They execute in the same Python process as the caller. Keep credentials and control operations out of client constructors. A URL alone does not establish availability or authorization.

## Verify a Python package

From `e2b/python/1.0.0` run the following with uv 0.11.28 and Python 3.10 or 3.12.

```bash
uv sync --locked --group dev --python 3.12
uv build --wheel
uv pip install --python .venv/bin/python --no-deps --reinstall dist/*.whl
.venv/bin/python -I -m pytest -q tests
```

Keep runtime code independent of sibling directories. Pin the SDK source used to test the distribution in the package lock. Add an installed-wheel regression for new behavior. Use a feature branch and a pull request with the test scope, limitations and any required host changes. Retain attribution when adapting existing code.

The discovery, file metadata and test helpers are adapted from the [0.0.1 SDK](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/tree/1e210e38bd6cbf600352fe57550d0016728cac4d) under [Apache-2.0](LICENSE). The Git and transport helpers in E2B Python 1.0.0 are adapted from the [Agent Sandbox Python SDK](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/tree/cb0c63a7b0fbc6cac71267b842672a8441439417/src/agent_sandbox_sdk) under [Apache-2.0](LICENSE).
