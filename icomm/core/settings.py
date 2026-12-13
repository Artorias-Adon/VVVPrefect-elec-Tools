"""软件级设置。

分两层：

* **软件级**（本模块）—— 界面行为、示波器默认值、通信超时、持续发送默认周期、
  工程仓库位置等，存在 ``<程序目录>/settings.json``，换工程也生效；
* **工程级** —— 归档间隔、保留天数、库与参数表路径、通道连接参数等，
  存在工程文件里（见 :class:`icomm.core.models.Project`），跟着工程走。

软件目录只放软件：工程（配置 / 数据 / 报表）全部放在工程仓库 ``VVPproject`` 里，
位置由 :attr:`AppSettings.project_home` 指定，留空则启动时自动查找。

这里的默认值要保证"什么都不配也能正常用"，避免空配置文件导致行为异常。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from ipaddress import ip_address
from typing import Any

#: 配置文件相对程序目录的位置
SETTINGS_RELATIVE = "settings.json"
#: 老版本的设置文件位置（``data/settings.json``），新版本会读它做一次迁移
LEGACY_SETTINGS_RELATIVE = os.path.join("data", "settings.json")

#: 持续发送周期允许的范围（毫秒）。下限取 50ms，低于这个值在 Modbus 上也发不出来。
PERIODIC_MIN_MS = 50
PERIODIC_MAX_MS = 3_600_000


def startup_scope_address(value: Any) -> str:
    """只校验主机名或 IP，不解析 DNS，也不从 URL 猜测连接目标。"""
    if not isinstance(value, str):
        return ""
    host = value.strip()
    if not host or len(host) > 254 or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
        return ""
    try:
        return str(ip_address(host))
    except ValueError:
        pass
    # 排除无效 IPv4 和系统可能解释为缩写或十六进制 IP 的地址。
    name = host.removesuffix(".")
    parts = name.split(".")
    if len(name) > 253 or all(re.fullmatch(r"0[xX][a-fA-F0-9]+|[0-9]+", part) for part in parts):
        return ""
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    return host if all(re.fullmatch(label, part) for part in parts) else ""


def _valid_scope_port(port: Any) -> bool:
    return type(port) is int and 1 <= port <= 65535


def startup_scope_endpoint(host: Any, port: Any) -> tuple[str, int] | None:
    """自动识别必须有有效的主机与 TCP 端口，不向推测的目标发起连接。"""
    address = startup_scope_address(host)
    if not address or not _valid_scope_port(port):
        return None
    return address, port


@dataclass
class AppSettings:
    """软件级设置。"""

    # ---- 外观 ----
    #: 界面外观（配色/字体/字号/密度）。放在核心层只是为了随设置一起存；
    #: 具体结构定义在 icomm.ui.theme，这里按普通字典存，避免核心层依赖 UI。
    appearance: dict[str, Any] = field(default_factory=dict)

    # ---- 工程存放 ----
    #: 工程仓库（VVPproject）目录。留空 = 启动时自己找：
    #: 环境变量 → 从程序目录逐级向外找现成的 VVPproject → 文档目录 → 在软件目录旁新建。
    #: 软件目录本身不存工程，工程与测试结果都放在这里。
    project_home: str = ""
    #: 最近打开的工程；启动时默认重新打开它（命令行参数优先）。
    last_project: str = ""
    #: 最近工程列表，按最近使用顺序排列。
    recent_projects: list[str] = field(default_factory=list)
    #: 输出文件的默认保存位置：project = 当前工程报表目录，custom = 自选目录。
    export_location: str = "project"
    custom_export_directory: str = ""
    #: 上次停在设置窗口的哪个页签（0 界面外观 / 1 通信 / 2 软件设置 / 3 工程设置）
    settings_tab: int = 0
    #: 钉进左侧栏的工具名（按钉的顺序），下次启动自动恢复
    embedded_tools: list[str] = field(default_factory=list)

    # ---- 窗口 ----
    #: 记住窗口大小与位置（关窗口时存下来，下次启动还原）
    remember_window: bool = True
    #: 上次的窗口几何（Qt saveGeometry 的 base64，进制字符串；空 = 没记过）
    window_geometry: str = ""
    #: 全屏模式（不显示标题栏/边框，F11 或 Esc 切换；记住以后下次启动直接全屏）
    fullscreen: bool = False

    # ---- 启动行为 ----
    #: 首启载入哪个内置示例（留空则用第一个示例）
    default_sample: str = ""
    #: 首次播放记录属于当前软件设置文件，不随工程切换而重置。
    startup_animation: str = "first"
    startup_animation_seen: bool = False
    startup_animation_style: str = "aurora"
    preload_project_drivers: bool = False
    auto_identify_scope: bool = False
    startup_scope_host: str = ""
    startup_scope_port: int = 5025
    #: 启动后自动拉起内置仿真器（装在现场的机器应关掉）
    auto_start_simulator: bool = False
    #: 启动后自动开始采集
    auto_start_engine: bool = False
    #: 退出时若有未保存的改动，先询问
    confirm_on_exit: bool = True

    # ---- 通信 ----
    #: 断线后的最小重连间隔（秒）
    reconnect_interval_s: float = 3.0
    #: 单次写值的等待上限（秒）
    write_timeout_s: float = 3.0

    # ---- 持续发送 ----
    #: 持续发送的默认周期（毫秒）
    periodic_default_interval_ms: int = 1000
    #: 开始持续发送前二次确认（防止手滑往设备持续写值）
    periodic_confirm: bool = True

    # ---- 参数下发历史 ----
    #: 把下发历史自动留底到工程文件夹（``<工程>/data/params_history.jsonl``，一行一条只追加）。
    #: 关掉就只留在内存里；导出表格不受影响。
    params_history_auto: bool = True

    # ---- 示波器与趋势 ----
    #: 示波器默认时基（秒/格）
    scope_timebase_s: float = 5.0
    #: 示波器默认显示全部点位（关掉则只显示工程里标记过"示波器=是"的点位）
    scope_show_all_points: bool = False
    alarm_sound: bool = False
    #: 运行监视页每个点位的趋势缓存上限
    trend_max_points: int = 6000

    # ---- 表格与报文 ----
    #: 各列表页默认显示的最大行数
    table_rows_limit: int = 500
    #: 通信监视页保留的报文条数
    monitor_frames_limit: int = 2000

    # ---- 控制台 ----
    #: 用户手动加进设备控制台的点位（默认只显示参数表里带「命令」列的点位，
    #: 那些带位掩码的配置类点位一次展开上百个键太乱，需要点名加）
    panel_points: dict[str, Any] = field(default_factory=dict)

    #: 按键使用次数（按键标识 -> 次数）。「控制台 → 按键控制台 ▸」按它把常用的排前面，
    #: 用得多的自然浮上来，不写死顺序。
    key_usage: dict[str, int] = field(default_factory=dict)

    #: 右侧「按键控制台」停靠面板上次是不是开着
    keypad_dock_visible: bool = False
    watch_dock_visible: bool = False

    # ---- DSP 程序烧写 ----
    #: SCI 烧写协议参数（``sci_flash.SciProfile.to_dict()``；空 = 用内置档案）
    flash_profile: dict[str, Any] = field(default_factory=dict)
    #: 上次用的串口与波特率
    flash_port: str = ""
    flash_baudrate: int = 115200
    #: 上次是否勾了「模拟设备（自检）」
    flash_simulate: bool = False
    #: 上次烧写的文件
    flash_last_file: str = ""
    #: 最近导入/烧写过的文件（按最近使用排序）
    flash_recent_files: list[str] = field(default_factory=list)
    #: 外部烧写器（插件）配置：选中的工具、程序路径、参数模板
    flash_external_key: str = "custom"
    flash_external_exe: str = ""
    flash_external_args: str = "{exe} --port {port} --baud {baud} --file {file}"

    #: 运行监视页里各设备分组的显示顺序（设备分组键 -> 点号列表）
    display_order: dict[str, Any] = field(default_factory=dict)

    #: 运行监视页里设备分组的摆法：一行一个列表，同设备最多两个并排。
    display_group_rows: list[Any] = field(default_factory=list)

    # ---- 数据 ----
    #: 自动清理过久的历史数据，按工程的「历史保留天数」来（默认开）。
    #: 现场机器一跑几个月，历史库不清理迟早把硬盘写满；
    #: 要留底就把这里关掉（库会一直长大），或者把工程的「历史保留天数」调大。
    archive_auto_purge: bool = True
    #: 自动清理的检查间隔（分钟）
    archive_purge_interval_minutes: int = 30

    # -------------------------------------------------- 存取

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "AppSettings":
        """按字段名过滤后构造，忽略多余键以兼容旧版配置文件。"""
        if not isinstance(data, dict) or not data:
            return cls()
        allowed = {f.name for f in fields(cls)}
        known = {k: v for k, v in data.items() if k in allowed}
        if "startup_scope_port" not in data:
            known["auto_identify_scope"] = False
        # 老版本只有"启动时清理"一个开关，搬到新的自动清理开关上（老用户的选择不丢）
        if "purge_on_start" in data and "archive_auto_purge" not in data:
            known["archive_auto_purge"] = bool(data["purge_on_start"])
        settings = cls(**known)
        settings.clamp()
        return settings

    def clamp(self) -> None:
        """把数值限制在合理区间，避免配置文件里写出离谱的值。"""
        if not isinstance(self.appearance, dict):
            self.appearance = {}
        if not isinstance(self.project_home, str):
            self.project_home = ""
        if not isinstance(self.last_project, str):
            self.last_project = ""
        if not isinstance(self.recent_projects, (list, tuple)):
            self.recent_projects = []
        else:
            seen_projects: set[str] = set()
            recent: list[str] = []
            for path in self.recent_projects:
                if not isinstance(path, str) or not path.strip():
                    continue
                absolute = os.path.abspath(os.path.expanduser(path.strip()))
                key = os.path.normcase(absolute)
                if key not in seen_projects:
                    seen_projects.add(key)
                    recent.append(absolute)
                if len(recent) >= 8:
                    break
            self.recent_projects = recent
        if self.export_location not in ("project", "custom"):
            self.export_location = "project"
        if not isinstance(self.custom_export_directory, str):
            self.custom_export_directory = ""
        self.custom_export_directory = os.path.expanduser(
            self.custom_export_directory.strip()
        )
        if self.export_location == "custom" and not self.custom_export_directory:
            self.export_location = "project"
        self.settings_tab = _clamp_int(self.settings_tab, 0, 3, 0)
        if not isinstance(self.embedded_tools, (list, tuple)):
            self.embedded_tools = []
        else:
            names: list[str] = []
            for name in self.embedded_tools:
                if isinstance(name, str) and name.strip() and name not in names:
                    names.append(name.strip())
            self.embedded_tools = names[:12]
        if not isinstance(self.window_geometry, str):
            self.window_geometry = ""
        self.remember_window = bool(self.remember_window)
        self.fullscreen = bool(self.fullscreen)
        if self.startup_animation not in ("first", "always", "never"):
            self.startup_animation = "first"
        if self.startup_animation_style not in ("aurora", "pulse"):
            self.startup_animation_style = "aurora"
        # 任务必须由 JSON 布尔值 true 显式开启，不能把 "false" 等非空字符串当成授权。
        self.startup_animation_seen = self.startup_animation_seen is True
        self.preload_project_drivers = self.preload_project_drivers is True
        self.auto_start_simulator = self.auto_start_simulator is True
        self.auto_start_engine = self.auto_start_engine is True
        self.startup_scope_host = startup_scope_address(self.startup_scope_host)
        if not _valid_scope_port(self.startup_scope_port):
            self.startup_scope_port = 5025
            self.auto_identify_scope = False
        self.auto_identify_scope = self.auto_identify_scope is True and bool(self.startup_scope_host)
        # panel_points: 设备名 -> [点号]，顺手清掉不合形状的内容
        if not isinstance(self.panel_points, dict):
            self.panel_points = {}
        else:
            self.panel_points = {
                str(device): [str(pid) for pid in pids if isinstance(pid, str)]
                for device, pids in self.panel_points.items()
                if isinstance(pids, (list, tuple))
            }
        # key_usage: 按键标识 -> 次数。清掉负数/非数字，只留最多的 200 条，别让设置文件无限长
        if not isinstance(self.key_usage, dict):
            self.key_usage = {}
        else:
            usage: dict[str, int] = {}
            for key, count in self.key_usage.items():
                if not isinstance(key, str) or not key:
                    continue
                try:
                    times = int(count)
                except (TypeError, ValueError):
                    continue
                if times > 0:
                    usage[key] = min(times, 1_000_000)
            if len(usage) > 200:
                usage = dict(
                    sorted(usage.items(), key=lambda item: item[1], reverse=True)[:200]
                )
            self.key_usage = usage
        self.keypad_dock_visible = bool(self.keypad_dock_visible)
        self.watch_dock_visible = bool(self.watch_dock_visible)
        # 烧写：参数按字典存，坏内容一律清掉（协议层自己会再兜一层）
        if not isinstance(self.flash_profile, dict):
            self.flash_profile = {}
        if not isinstance(self.flash_port, str):
            self.flash_port = ""
        self.flash_baudrate = _clamp_int(
            self.flash_baudrate, 300, 3_000_000, 115200
        )
        self.flash_simulate = bool(self.flash_simulate)
        if not isinstance(self.flash_last_file, str):
            self.flash_last_file = ""
        if not isinstance(self.flash_recent_files, (list, tuple)):
            self.flash_recent_files = []
        else:
            recent_files: list[str] = []
            seen_files: set[str] = set()
            for path in self.flash_recent_files:
                if not isinstance(path, str) or not path.strip():
                    continue
                absolute = os.path.abspath(os.path.expanduser(path.strip()))
                key = os.path.normcase(absolute)
                if key in seen_files:
                    continue
                seen_files.add(key)
                recent_files.append(absolute)
                if len(recent_files) >= 10:
                    break
            self.flash_recent_files = recent_files
        if not isinstance(self.flash_external_key, str) or not self.flash_external_key:
            self.flash_external_key = "custom"
        if not isinstance(self.flash_external_exe, str):
            self.flash_external_exe = ""
        if not isinstance(self.flash_external_args, str):
            self.flash_external_args = ""
        self.reconnect_interval_s = _clamp_float(self.reconnect_interval_s, 0.2, 600.0, 3.0)
        self.write_timeout_s = _clamp_float(self.write_timeout_s, 0.2, 60.0, 3.0)
        self.periodic_default_interval_ms = _clamp_int(
            self.periodic_default_interval_ms, PERIODIC_MIN_MS, PERIODIC_MAX_MS, 1000
        )
        self.params_history_auto = bool(self.params_history_auto)
        self.scope_timebase_s = _clamp_float(self.scope_timebase_s, 0.1, 3600.0, 5.0)
        self.trend_max_points = _clamp_int(self.trend_max_points, 100, 200_000, 6000)
        self.table_rows_limit = _clamp_int(self.table_rows_limit, 20, 100_000, 500)
        self.monitor_frames_limit = _clamp_int(
            self.monitor_frames_limit, 100, 200_000, 2000
        )
        if not isinstance(self.display_order, dict):
            self.display_order = {}
        else:
            self.display_order = {
                str(group): [str(pid) for pid in pids if isinstance(pid, str)]
                for group, pids in self.display_order.items()
                if isinstance(pids, (list, tuple))
            }
        # 分组摆法：只收"列表套列表"，一行最多两个、名字不重复
        if not isinstance(self.display_group_rows, (list, tuple)):
            self.display_group_rows = []
        else:
            rows: list[list[str]] = []
            seen_groups: set[str] = set()
            for row in self.display_group_rows:
                if not isinstance(row, (list, tuple)):
                    continue
                kept = []
                for name in row:
                    if not isinstance(name, str) or not name.strip():
                        continue
                    if name in seen_groups:
                        continue
                    seen_groups.add(name)
                    kept.append(name)
                    if len(kept) == 2:
                        break
                if kept:
                    rows.append(kept)
            self.display_group_rows = rows
        self.archive_auto_purge = bool(self.archive_auto_purge)
        self.archive_purge_interval_minutes = _clamp_int(
            self.archive_purge_interval_minutes, 1, 24 * 60, 30
        )


def _clamp_float(value: Any, low: float, high: float, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if number != number:  # NaN
        return fallback
    return min(high, max(low, number))


def _clamp_int(value: Any, low: int, high: int, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return min(high, max(low, number))


def settings_path(base_dir: str) -> str:
    """软件设置文件路径。"""
    return os.path.join(base_dir, SETTINGS_RELATIVE)


def load_settings(base_dir: str) -> AppSettings:
    """读设置；文件不存在或损坏时回落到默认值（不抛异常，保证程序能起来）。

    新位置 ``<程序目录>/settings.json`` 没有、但老位置
    ``<程序目录>/data/settings.json`` 有时，读老文件（改一次保存就迁到新位置）。
    """
    path = settings_path(base_dir)
    if not os.path.exists(path):
        legacy = os.path.join(base_dir, LEGACY_SETTINGS_RELATIVE)
        if os.path.exists(legacy):
            path = legacy
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return AppSettings()
    if not isinstance(data, dict):
        return AppSettings()
    return AppSettings.from_dict(data)


def save_settings(settings: AppSettings, base_dir: str) -> str:
    """写设置，返回落盘路径。写入用临时文件 + 替换，避免写一半掉电留下坏文件。"""
    path = settings_path(base_dir)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(settings.to_dict(), fh, ensure_ascii=False, indent=2)
    os.replace(temp, path)
    return path
