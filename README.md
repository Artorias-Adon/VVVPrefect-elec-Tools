# VVPhmi

VVPhmi 是面向电气设备联调和运行监视的开源上位机。按「通道 → 设备 → 点位」配置通信与参数表，采集 PLC、DSP 和仪表的数据，查看实时值、历史趋势、报警和波形。

## 下载与启动

**v1.29.0** 扩展外接示波器型号适配，加入 Tektronix DPO3034 自动识别，并改善运行监视与观察收藏栏。可在 GitHub 按平台下载。[下载 v1.29.0](https://github.com/Artorias-Adon/VVVPrefect-elec-Tools/releases/tag/v1.29.0)

| 平台 | 安装与启动 |
| --- | --- |
| Windows 11 x64 | 下载 `VVPhmi-<版本>-win11-x64.zip`，完整解压后运行 `VVPhmi.exe`。 |
| macOS Apple Silicon | 下载 `VVPhmi-<版本>-macos-arm64.dmg`，打开镜像，将 `VVPhmi.app` 拖到「应用程序」。 |
| macOS Intel | 下载 `VVPhmi-<版本>-macos-x86_64.dmg`，按相同步骤安装。 |

macOS 安装说明随镜像提供，也可在仓库查看。[macOS 安装说明](packaging/macos/install-notes.txt)

## 用内置仿真器试跑

1. 打开「文件 → 新建 / 示例 → 载入示例：SST 固态变压器」。
2. 勾选「控制台 → 启动内置仿真器」，再点「控制台 → ▶ 启动采集」。
3. 打开「运行监视」查看实时读数，在「示波器」查看数组点位的波形，在「报警记录」查看越限与恢复。
4. 试跑结束后点「控制台 → ■ 停止采集」，再取消勾选内置仿真器。

## 配置自己的工程

1. 在「文件 → 新建 / 示例」中新建空白工程或单设备调试工程。已有工程可用「文件 → 打开工程…」打开 `.iprj` 或 `project.json`。
2. 在「设置 → 通信…」配置通道，在「设备与点位」配置设备和点位。支持 Modbus TCP / RTU / RTU over TCP、CAN / CANopen、西门子 S7 和 IEC 61850 MMS。发行包中的 IEC 61850 驱动依赖目前随 Windows 版提供。
3. 点位可逐项编辑，也可通过「编辑 → 导入参数表…」导入 CSV 或 Excel。可从公开示例取一份点表参考。[示例参数表](examples/)
4. 核对通信地址、点位地址、数据类型和缩放，确认通道与设备已启用后启动采集。「通信监视」可查看原始报文与设备状态。「文件 → 保存为… → 保存整个工程…」可另存为工程目录或 `.iprj`。

## 安全与免责

**现场写值会直接影响设备。** 单发、持续发送、命令和自动化写值都要先核对点位、量程和工况。工艺联锁和人员保护由现场控制与保护装置承担。写值限幅、软件报警和录波仅供调试与排查，严禁用于安全关键控制。内置仿真和示例使用演示数据。软件按 GPL 条款以现状提供，不附带担保。 [许可全文](LICENSE)

## 常用功能

- **运行监视**按设备展示点位，再按参数表的「分组」列排列卡片。有多台设备时，从左侧选择单台设备，点击「运行监视」返回全览。用中键拖动同组卡片，或拖动组标题，调整同一设备内的组顺序和并排布局。
- **实时点位观察**可从点位右键菜单选择「在悬浮窗中观察」或「加入观察收藏栏」。从「控制台 → 观察收藏栏」打开按设备和分组排列的只读卡片。浮窗和收藏栏均显示实时值及通信质量，保存工程即可保留收藏项。
- **单设备调试**工作台集中显示通信状态、关键实时值和最近报警，可直接打开曲线或操作点位。已有单设备工程可用「选择 → 设备工作台设为主页」切换。
- **报警管理**从「编辑 → 报警规则…」配置越限、位状态、故障码和通信中断等规则。在「报警记录」查看当前报警、历史与统计，筛选、确认、定位趋势或导出记录。
- **工程点位示波器**用标量点位绘制趋势，用数组点位显示录波。多路曲线可共用 Y 轴、偏移叠加或自动分轨，双光标按通道读数，通道样式与视图可随工程保存。
- **小屏显示**在页面空间不足时提供滚动，主页优先保留主回路图的显示空间。悬停可读被省略的长标题和状态文字，按 `F11` 切换全屏，按 `Esc` 退出。

## 外接示波器

通过仪器的原始 TCP SCPI 接口预览一路模拟电压波形。可自动识别以下系列中的已登记型号。

| 厂商 | 适配范围 |
| --- | --- |
| SIGLENT | SDS3000X HD |
| Teledyne Test Tools | T3DSO3024HD 的 CH1 |
| RIGOL | DS1000Z、MSO1000Z、DS1000Z-E、DHO800 / DHO900 |
| Keysight / Agilent | InfiniiVision 2000 X、3000 X、3000T X、4000 X、6000 X |
| Tektronix | DPO3034、MDO3000、MDO4000/B/C、MSO4000B、DPO4000B |
| Rohde & Schwarz | RTB2002、RTB2004 |

1. 打开「工具 → 观察 → 外接示波器」，或在「示波器」页顶部切换到「外接示波器」数据源。
2. 输入仪器 IP 或主机名和实际 SCPI 端口，点「读取设备信息」。端口默认 `5025`。Tektronix 的 Socket Server 通常使用 `4000`，在仪器上选择 None 协议以读取二进制波形。
3. 匹配后选择一个模拟通道并点「读取单帧」。仪器设为 **Y-T** 模式，关闭分段采集和峰值包络，通道单位设为 **V**。识别出厂家但未匹配型号时，按仪器手册选择已确认兼容的同厂家驱动，手选模式先开放 CH1。没有适配项时可从弹窗打开仓库反馈入口。 [联系作者](https://github.com/Artorias-Adon/VVVPrefect-elec-Tools/issues)
4. 用滚轮缩放、中键拖动平移，用 A／B 光标测量相对触发时间、电压、时间差和电压差。长记录按固定间隔抽样预览，界面标出原始点数和抽样步长。

仪器控制采集启停。VVPhmi 临时调整波形传输设置，读完尝试恢复。不同系列读取屏幕数据、记录开头或抽样数据。新增适配使用合成波形测试，实际固件、标定和设置恢复仍需实机确认。

编程参考见各厂商手册。 [SIGLENT](https://www.siglent.com/sds3000x-hd-programming-guide/) · [RIGOL](https://rigoltechnologies.com/manual-downloads/) · [Keysight](https://www.keysight.com/us/en/assets/9023-40024/miscellaneous/3kT_X-Series_prog_guide.pdf) · [Tektronix DPO3000](https://download.tek.com/manual/MSO3000-and-DPO3000-Programmer-Manual.pdf) · [Tektronix MDO／DPO4000B](https://www.tek.com/en/oscilloscope/mso4000-dpo4000-manual/mdo4000c-mdo4000b-mdo4000-mso4000b-dpo4000b-and-mdo3000-0) · [Rohde & Schwarz](https://www.rohde-schwarz.com/nl/manual/rs-rtb2-rs-rtb2000-user-manual_78701-402707.html)

## 从源码运行

在仓库根目录使用 Python 3.12 安装依赖并启动演示。

```text
python -m pip install -r requirements.txt
python main.py --version
python main.py --sample "SST 固态变压器" --sim
```

## 文档与许可

- **操作手册**位于软件的「关于 → 帮助」，可搜索章节并另存为 HTML 或 Markdown。
- **版本记录与开发**见 [更新日志](CHANGELOG.md) 和 [贡献指南](CONTRIBUTING.md)。
- **许可**为 [GPL-3.0-or-later](LICENSE)，依赖及组件许可见 [第三方许可说明](THIRD-PARTY-LICENSES.md)。

VVPhmi 是个人开源项目。文中提及的商标属于各自权利人，本项目与相关厂商没有关联。
