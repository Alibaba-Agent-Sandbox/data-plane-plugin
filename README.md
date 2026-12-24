# Agent Sandbox 数据面插件

[English](README.en.md)

用同一套 Agent Sandbox SDK 创建、连接和释放实例。模板中运行的业务服务决定可以使用哪些操作，应用在本地选择匹配的插件。每个沙箱对象最多选一个插件。安装后需要显式选择插件，未选择时只提供控制操作。

| 模板服务 | 语言 | 插件版本 | Python 入口 | 能力 |
| --- | --- | --- | --- | --- |
| E2B 兼容的 envd | Python 3.10+ | [1.0.0](e2b/python/1.0.0/README.md) | `agent_sandbox_e2b.E2BPlugin` | 文件、命令、终端、Git、健康检查和访问地址 |

### 从本地源码安装

进入本仓库根目录，使用新的 Python 虚拟环境安装配套的 SDK 源码和插件。选用含有插件接口的 SDK `0.0.1` 分支提交。实例管理需要支持 Sandbox `2026-12-15` 的地域和已授权的 RAM 身份。

```bash
python -m pip install "agent-sandbox-python-sdk @ git+https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk.git@d53334a1e7570030b16141f35106660a20484b2e" ./e2b/python/1.0.0
python -c "from agent_sandbox_e2b import E2BPlugin; print(E2BPlugin.__name__)"
```

已有配置好 Team 的 `client` 时，可以在创建单个实例时选择插件。运行下例会创建并释放一台沙箱。

```python
from agent_sandbox_e2b import E2BPlugin

sb = client.Sandbox.create(team_id=team_id, template_id=template_id, data_plane=E2BPlugin())
try:
    sb.files.write("/tmp/test.txt", "hello")
    print(sb.files.read("/tmp/test.txt"))
finally:
    sb.kill()
```

[完整同步和异步示例](e2b/python/1.0.0/README.md) · [如何开发自己的插件](CONTRIBUTING.md) · [Apache-2.0](LICENSE)
