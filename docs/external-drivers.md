# VVPhmi 外部通道驱动 API v1

## 安装与启用

1. 在支持外部驱动的构建中打开「设置 → 安装并启用外部驱动…」，选择你信任的单个 `.py` 文件，再确认执行。
2. Windows 便携版把验证成功的文件复制到 `VVPhmi.exe` 旁的 `driver-plugins/`。该目录需要可写。菜单默认打开这个目录，方便下次选择。启用作用于本次程序运行，每次启动均需明确选择并确认。退出程序可停用当前驱动。
3. 打开或继续使用原工程，按原有驱动标识匹配。采集正在运行时，点击「控制台 → 重启采集」重新创建通道。缺驱动时，「设置 → 通信」和「设备与点位」保留原驱动名及参数，采集日志也会显示缺失的名称。

驱动在 VVPhmi 进程中按当前用户权限运行。工程只是数据。程序启动、打开工程以及导入配置都不会发现或执行驱动文件。工程的连接参数允许包含未显示在表单上的键，修改无关设置时会连同未知选项一起保留。

## 驱动文件

- 从 `icomm.core.drivers.plugin_api` 导入 `ChannelDriver`、`OptionField`、`PointResult`、`DriverError` 和 `DriverNotOpen`。用于类型标注的 `ChannelDef`、`DeviceDef`、`PointDef` 也在该模块公开。
- 文件声明字面量 `VVPHMI_DRIVER_API = 1`，并以 `DRIVERS = (MyDriver,)` 导出在本文件中定义的具体驱动类。一个文件可以包含多类。加载器校验接口版本和声明，重复标识会拒绝整份文件。使用工程已保存的稳定标识，例如由独立插件注册 `serial_frame`。不要调用内置驱动的 `register_driver` 装饰器。
- 声明 `driver_name`、非空 `link_types` 元组，以及供界面使用的 `description`、`multi_device`。元数据方法应返回确定的结果，且不建立连接。`option_schema(link)` 返回 `OptionField` 列表，类型可用 `str`、`port`、`int`、`float`、`bool` 或 `choice`。`point_areas()` 可返回 `[(值, 显示名)]`，`point_area_hint()` 提供填写提示。
- 实现 `open()`、`close()`、`is_open`、`read_points(device, points)` 和 `write_point(device, point, value)`。驱动构造接收 `ChannelDef`。读取按点号返回 `PointResult`，错误应明确标为 `ok=False` 并附原因。写入只有在实现按协议确认成功后才正常返回，失败抛 `DriverError`。插件负责处理帧边界、校验、地址匹配、超时，以及点位映射及写入约束。
- Windows 便携版使用内嵌 Python 和随包提供的库，例如 `pyserial` 的 `serial` 模块。插件采用单文件 Python 源码，使用宿主已包含的模块。用户系统的 Python、`pip` 安装的包及同目录其他脚本不会自动加入宿主的导入路径。交付前在目标便携包实测导入和通信。

单发写值在排队期间超时会被跳过。驱动已接手时，软件会提示设备结果未确认，应按实际协议读取设备状态确认是否生效。

仓库中的合成夹具以 `serial_frame` 演示此接口，数据和应答均在内存生成，覆盖常规读写、校验失败、半帧和超时。`read_fault` 与 `write_fault` 可选 `clean`、`checksum`、`partial` 或 `timeout`。安装夹具只用于隔离回归，它随源码提供，便携包不会一同安装。 [合成测试插件](../tests/fixtures/synthetic_serial_frame.py)
