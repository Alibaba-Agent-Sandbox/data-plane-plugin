# Agent Sandbox data-plane plugins

[简体中文](README.md)

Use the Agent Sandbox SDK to create, connect to and release instances. Select one plugin per handle to call the service running inside the template.

| Template service | Language | Version | Plugin | Operations |
| --- | --- | --- | --- | --- |
| E2B-compatible envd | Python 3.10+ | [1.0.0](e2b/python/1.0.0/README.md) | `agent_sandbox_e2b.E2BPlugin` | Files, commands, terminal, Git, health and URLs |

Install the matching SDK and plugin from the root of this checkout in a fresh virtual environment. SDK tag `v0.0.1-preview.1` predates the plugin API.

```bash
python -m pip install "agent-sandbox-python-sdk @ git+https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk.git@5d6dafeff6f3aabe1313eb455adcd9b70400b846" ./e2b/python/1.0.0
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
