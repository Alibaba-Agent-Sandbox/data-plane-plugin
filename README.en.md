# Agent Sandbox data-plane plugins

[简体中文](README.md)

Use the Agent Sandbox SDK to create, connect to and release instances. Select one plugin per handle to call the service running inside the template. An unconfigured client exposes control operations only, even when a plugin is installed.

| Template service | Language | Version | Plugin | Operations |
| --- | --- | --- | --- | --- |
| E2B-compatible envd | Python 3.10+ | [1.0.0](e2b/python/1.0.0/README.md) | `agent_sandbox_e2b.E2BPlugin` | Files, commands, terminal, Git, health and URLs |

Install the matching SDK and plugin from the root of this checkout in a fresh virtual environment. The pinned commit on the SDK’s `0.0.1` branch includes the plugin API. Use RAM credentials and a region serving the Sandbox `2026-12-15` control API.

```bash
python -m pip install "agent-sandbox-python-sdk @ git+https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk.git@d53334a1e7570030b16141f35106660a20484b2e" ./e2b/python/1.0.0
python -c "from agent_sandbox_e2b import E2BPlugin; print(E2BPlugin.__name__)"
```

With a configured client, Team ID and ready template ID, create and release an instance as follows.

```python
from agent_sandbox_e2b import E2BPlugin

sb = client.Sandbox.create(team_id=team_id, template_id=template_id, data_plane=E2BPlugin())
try:
    sb.files.write("/tmp/test.txt", "hello")
    print(sb.files.read("/tmp/test.txt"))
finally:
    sb.kill()
```

[Full sync and async examples in Chinese](e2b/python/1.0.0/README.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE)
