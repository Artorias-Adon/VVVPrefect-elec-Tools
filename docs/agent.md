# VVPhmi 本机 AI Agent 接口

## 启用接口

打开工程后，从「设置 → AI Agent」选择模式。接口默认关闭，授权仅对本次运行有效。用完后可随时切回「关闭」。同一系统账户下的其他进程也能访问已启用的接口，请只在信任的环境中开启。

| 模式 | 用途 |
| --- | --- |
| 只读 | 查询工程、采集状态、点位缓存、历史记录、报警和当前界面。 |
| 控制 | 包含只读能力，还可切换页面、搜索点位、修改示波器视图、设置启动动画、启停采集和请求关闭空闲窗口。 |

**控制模式可启停真实采集。** `engine.start` 会按当前工程配置连接设备，`engine.stop` 会停止采集和持续发送。两种模式都不提供直接写点的 `point.write`。只需读取数据时请选择「只读」。

接口只通过本机管道或 Unix 域套接字通信。默认实例名为 `default`。运行多个实例时，为每个实例指定不同的 `--agent-name`，客户端用对应的 `--instance` 选择。实例名可使用 1 至 48 个英文字母、数字、下划线或短横线。

## Windows 命令行

完整解压便携包，在程序目录运行以下 PowerShell 命令。先启动 VVPhmi，再从另一个终端执行客户端命令。

```powershell
.\VVPhmi.exe --agent read --agent-name bench
```

```powershell
.\VVPhmiAgent.exe --instance bench list
.\VVPhmiAgent.exe --instance bench call project.info
```

`list` 返回当前实例允许的方法和参数。先用 `project.info` 核对工程。要搜索点位，请在同一个窗口的「设置 → AI Agent」中切换到「控制」，然后运行以下命令。它会打开运行监视，搜索 `PCS` 并返回匹配数量。传入空字符串可清除搜索。

```powershell
'{"query":"PCS"}' | .\VVPhmiAgent.exe --instance bench call ui.search -
```

`call` 的方法名后可直接传 JSON 对象，或用 `-` 从标准输入读取 UTF-8 JSON。使用中文参数时，请确认终端管道使用 UTF-8。命令执行结果为 UTF-8 JSON，退出码 `0` 表示成功，`1` 表示实例拒绝或操作失败，`2` 表示命令或参数错误，`3` 表示连接、超时或响应异常。控制请求超时后请先核对执行状态，避免重复操作。

源码运行时，分别用 `python main.py` 和 `python vvphmi_agent.py`，其后参数相同。

## MCP stdio 示例

这里使用支持 `mcpServers` JSON 配置的客户端。替换示例路径并保持实例名一致，启动 VVPhmi 后再连接。

```json
{
  "mcpServers": {
    "vvphmi": {
      "command": "D:\\Apps\\VVPhmi\\VVPhmiAgent.exe",
      "args": ["--instance", "bench", "mcp"]
    }
  }
}
```

客户端启动配套进程，用标准输入输出交换 MCP 消息。先用 `vvphmi_project_info` 核对工程。控制模式下，调用 `vvphmi_ui_search` 并传入 `{"query":"PCS"}` 即可搜索点位。连接不可用时，工具列表只显示 `vvphmi_api_describe`。启动实例或切换权限后，请在客户端刷新工具列表或重新连接。
