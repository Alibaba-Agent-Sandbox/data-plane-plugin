# E2B 数据面插件 1.0.0

用 Python 3.10 及以上版本通过 Agent Sandbox 实例对象操作 envd。文件、命令、终端等调用使用 E2B 2.51.0 的原生参数和返回类型。实例创建、重连和释放由 Agent Sandbox SDK 负责。

## 安装与配置

插件版本与 SDK 的版本号分别管理。以下命令固定了 SDK `0.0.1` 分支中提供 `DataPlanePlugin` 的提交。在本目录中激活新的虚拟环境后运行。

```bash
python -m pip install "agent-sandbox-python-sdk @ git+https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk.git@e3a4c6be1853969c3df3a1db418e67da7bd34949" .
```

已在本地取得配套 SDK 提交和插件源码时，也可以从 SDK 仓库根目录运行 `python -m pip install . ../data-plane-plugin/e2b/python/1.0.0`。安装不会修改模板，也不会为其他客户端自动选择插件。

从 [Agent Sandbox 控制台](https://console.aliyun.com/sandbox) 选择已开放 Sandbox `2026-12-15` 的地域和 Team。按[凭据配置指南](https://github.com/Alibaba-Agent-Sandbox/agent-sandbox-python-sdk/blob/e3a4c6be1853969c3df3a1db418e67da7bd34949/docs/configuration.md)配置 RAM 身份并设置以下环境变量。同步示例需要在该 Team 创建和删除实例的权限，异步示例需要连接指定实例的权限。客户端默认从阿里云凭据链取得签名凭据。

| 环境变量 | 用途 |
| --- | --- |
| `SANDBOX_POP_ENDPOINT` | 支持该版本的地域 POP 控制端点 |
| `SANDBOX_TEAM_ID` | 控制台中所选 Team 的 ID |
| `SANDBOX_TEMPLATE_ID` | 同一 Team 已就绪且运行 envd 的 Linux 模板 ID |

## 同步创建、调用与释放

下例会创建一台沙箱，写入文件并运行命令读取它。打印内容应为 `hello`。

```python
import os
from agent_sandbox_sdk import AgentSandbox
from agent_sandbox_e2b import E2BPlugin

team = os.environ["SANDBOX_TEAM_ID"]
client = AgentSandbox(
    endpoint=os.environ["SANDBOX_POP_ENDPOINT"],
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
        endpoint=os.environ["SANDBOX_POP_ENDPOINT"],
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

## 连接已有服务

未设置 `data_plane` 时，主 SDK 只管理实例。使用本版插件时，请安装上面固定的配套 SDK。较早的同版本源码可能缺少插件初始化接口。

普通地域连接使用 `E2BPlugin()`。需要自定义地址时，在插件构造时填写以下非必填参数。只向自己确认的当前实例地址发送实例令牌。

| 参数 | 类型 | 用途 |
| --- | --- | --- |
| `envd_url` | `str` | 命令、文件和健康检查的服务地址 |
| `envd_direct_url` | `str` | 生成文件上传、下载链接的实例直连地址。使用共享网关时单独提供 |
| `envd_version` | `str` | 回执缺少可识别版本时使用的实际服务版本，离线绑定不发送版本请求 |

直接从 `agent_sandbox_e2b` 导入 `EntryInfo`、`WriteInfo`、`ConnectionConfig`、`VolumeConnectionConfig` 或 `get_signature`。使用实例时也可通过 `sb.connection_config` 取得当前连接的配置副本。

## 可用操作和限制

- 可在客户端、`Sandbox.create` 或按 ID 连接的 `Sandbox.connect` 中传入 `data_plane=E2BPlugin()`。单次选择优先于客户端设置。显式传 `None` 可以只操作控制接口。异步入口相同。
- 一台实例可以有多个独立对象。对当前对象执行 `sb.connect()` 会沿用插件并更新连接信息。传入的 `request_timeout` 仅用于本次控制请求和必要的版本探测，后续数据操作保留原默认超时。版本探测最多等待 5 秒，超时设置为 0 时仍按 5 秒探测。重新从 `sb` 获取 `files`、`commands`、`pty`、`git` 等子对象。
- `sb.is_running()` 检查 envd 健康。服务不可用时，仍可以用控制方法查询或释放实例。当回执缺少可识别的 envd 版本且已有可信地址及实例令牌时，插件会尝试从 `/health` 响应头取得版本。如果插件仍缺少已确认的路由、envd 版本或所需令牌，数据访问会抛出 `DataConnectionUnavailable`。请保留实例 ID，无需重建。
- `sb.upload_url()` 和 `sb.download_url()` 需要实例直连地址。签名链接可能还需要实例访问令牌。请勿记录链接、令牌或完整回执。
- 文件和命令能力取决于模板中的 envd 版本。Git 需要模板中已安装 Git，MCP 需要模板中运行相应网关。`sb.get_mcp_url()` 只生成地址，`sb.get_mcp_token()` 尝试读取网关令牌文件。
- 如果模板内只有 execd 或自己的业务服务，请选择对应的客户端实现。插件不会切换协议、安装服务或执行额外的云端连接。
- `close()`、`aclose()` 以及退出上下文只结束本地数据会话。要停止自己创建的实例，请显式调用 `sb.kill()` 或 `await sb.kill()`，并处理云端返回的错误。

[许可证](LICENSE)
