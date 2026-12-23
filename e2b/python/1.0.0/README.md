# E2B 数据面插件 1.0.0

用 Python 3.10 及以上版本通过 Agent Sandbox 实例对象操作 envd。文件、命令、终端等调用使用 E2B 2.51.0 的原生参数和返回类型。实例创建、重连和释放由 Agent Sandbox SDK 负责。

## 安装与配置

使用含有 `DataPlanePlugin` 接口的 SDK 源码。可在本目录中创建干净的虚拟环境并运行以下命令。插件版本与 SDK 的版本号分别管理，旧标签 `v0.0.1-preview.1` 缺少这个接口。

```bash
python -m pip install "agent-sandbox-python-sdk @ git+https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk.git@5d6dafeff6f3aabe1313eb455adcd9b70400b846" .
```

已在本地取得两份源码时，也可以从 SDK 仓库根目录运行 `python -m pip install . ../data-plane-plugin/e2b/python/1.0.0`。安装不会修改模板，也不会为其他客户端自动选择插件。

从 [Agent Sandbox 控制台](https://console.aliyun.com/sandbox) 选择目标地域和 Team。按[凭据配置指南](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/blob/5d6dafeff6f3aabe1313eb455adcd9b70400b846/docs/configuration.md)准备以下运行环境变量。仅使用已有 Team API Key 调用示例，无需创建管理密钥。

| 环境变量 | 用途 |
| --- | --- |
| `SANDBOX_ENDPOINT` | 所选地域的控制端点，示例默认杭州 |
| `SANDBOX_TEAM_ID` | 控制台中所选 Team 的 ID |
| `SANDBOX_API_KEY` | 已获得的该 Team 的 Sandbox API Key，用于创建、连接和释放 |
| `SANDBOX_TEMPLATE_ID` | 同一 Team 已就绪且运行 envd 的 Linux 模板 ID |

## 同步创建、调用与释放

下例会创建一台沙箱，写入文件并运行命令读取它。打印内容应为 `hello`。

```python
import os
from agent_sandbox_sdk import AgentSandbox
from agent_sandbox_e2b import E2BPlugin

team = os.environ["SANDBOX_TEAM_ID"]
client = AgentSandbox(
    endpoint=os.getenv("SANDBOX_ENDPOINT", "sandbox.cn-hangzhou.aliyuncs.com"),
    api_key=os.environ["SANDBOX_API_KEY"],
    api_key_team_id=team,
    data_plane=E2BPlugin(),
)
sb = client.Sandbox.create(team_id=team, template_id=os.environ["SANDBOX_TEMPLATE_ID"], timeout=120)
try:
    sb.files.write("/tmp/test.txt", "hello")
    print(sb.commands.run("cat /tmp/test.txt").stdout)
finally:
    sb.kill()
```

## 异步连接已有实例

将 `SANDBOX_ID` 设为同一 Team 内仍然可用的实例 ID。以下示例在连接时选择插件。退出时只关闭本地会话，实例继续由原创建方管理并计费。

```python
import asyncio
import os
from agent_sandbox_sdk import AgentSandbox
from agent_sandbox_e2b import E2BPlugin

async def main():
    team = os.environ["SANDBOX_TEAM_ID"]
    client = AgentSandbox(
        endpoint=os.getenv("SANDBOX_ENDPOINT", "sandbox.cn-hangzhou.aliyuncs.com"),
        api_key=os.environ["SANDBOX_API_KEY"],
        api_key_team_id=team,
        data_plane=None,
    )
    sb = await client.AsyncSandbox.connect(
        os.environ["SANDBOX_ID"], team_id=team, data_plane=E2BPlugin(),
    )
    async with sb:
        await sb.files.write("/tmp/test.txt", "hello")
        print(await sb.files.read("/tmp/test.txt"))

asyncio.run(main())
```

## 可用操作和限制

- 可在客户端、`Sandbox.create` 或按 ID 的 `Sandbox.connect` 上传入 `data_plane=E2BPlugin()`。单次选择优先于客户端设置。显式传 `None` 可以只操作控制接口。异步入口相同。
- 一台实例可以有多个独立对象。对当前对象执行 `sb.connect()` 会沿用插件并更新连接信息。重新从 `sb` 获取 `files`、`commands`、`pty`、`git` 等子对象。
- `sb.is_running()` 检查 envd 健康。服务不可用时，仍可以用控制方法查询或释放实例。如果插件缺少已确认的路由、envd 版本或所需令牌，数据访问会抛出 `DataConnectionUnavailable`。请保留实例 ID，无需重建。
- `sb.upload_url()` 和 `sb.download_url()` 需要实例直连地址。签名链接可能还需要实例访问令牌。请勿记录链接、令牌或完整回执。
- 文件和命令能力取决于模板中的 envd 版本。Git 需要模板中已安装 Git，MCP 需要模板中运行相应网关。`sb.get_mcp_url()` 只生成地址，`sb.get_mcp_token()` 尝试读取网关令牌文件。
- 如果模板内只有 execd 或自己的业务服务，请选择对应的客户端实现。插件不会切换协议、安装服务或执行额外的云端连接。
- `close()`、`aclose()` 以及退出上下文只结束本地数据会话。要停止自己创建的实例，请显式调用 `sb.kill()` 或 `await sb.kill()`，并处理云端返回的错误。

[许可证](LICENSE)
