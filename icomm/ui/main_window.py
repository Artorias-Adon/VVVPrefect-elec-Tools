"""主窗口。

负责把各页面与采集引擎装起来，并管理工程的打开/保存：
* 工程用 :mod:`icomm.core.project_store` 打开保存，支持**工程目录模式**、
  **松散模式**（库/参数表各自指定路径）与 **.iprj 单文件工程包**；
* 主页示意图上的节点点击后跳到对应设备详情或页面；
* 采集引擎、存储、各页面在切换工程时统一重建。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QDockWidget,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidgetItem,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from .. import APP_DESCRIPTION, APP_NAME, APP_SHORT, APP_VERSION, __copyright__, __license__
from ..api import Plant as ApiPlant
from ..api import build_service as build_api_service
from ..core import csv_table, project as project_io, project_store, sheetio, writers
from ..core import settings as app_settings
from ..core.automation import AutomationService
from ..core.drivers import DriverError
from ..core.drivers.plugins import PLUGIN_DIRECTORY, install_driver_plugin
from ..core.engine import AcquisitionEngine
from ..core.fault import FaultRecorder
from ..core.models import DISPLAY_BASES, Project, normalize_base, point_id
from ..core.params import ParamRecorder
from ..core.params import SOURCE_MANUAL
from ..core import params as param_book
from ..core.tags import TagValue
from ..storage import Storage
from . import theme
from . import tools as ui_tools
from .agent import WindowAgent
from .tools import param_record
from .bridge import EngineBridge
from .energy_service import EnergyService
from .notify import NotificationCenter
from .dialogs.alarm_rules import AlarmRulesDialog
from .dialogs.appearance_editor import AppearanceEditor  # noqa: F401  (供外部引用)
from .dialogs.automation_panel import AutomationPanel
from .dialogs.channel_editor import ChannelEditor  # noqa: F401
from .dialogs import control_panel
from .dialogs.periodic_panel import PeriodicPanel
from .dialogs.point_dialog import PointDialog
from .dialogs.save_as_dialog import SaveAsDialog
from .dialogs.settings_dialog import SettingsDialog
from .dialogs.sizing import fit_to_available_screen, scrollable_page
from .dialogs.write_limit_dialog import WriteLimitDialog
from .pages.alarms import AlarmPage
from .pages.dashboard import DashboardPage
from .pages.device_detail import DeviceDetailPage
from .pages.devices import DevicesPage
from .pages.monitor import MonitorPage
from .pages.overview import OverviewPage
from .pages.report import ReportPage
from .pages.scope import ScopePage
from .pages.trend import TrendPage
from .qtboot import prepare_qt
from .resources import line_icon
from .tool_dock import TOOL_PAGE_PREFIX, NavList, SourceNavEntry, install_page_grip
from .tools.mini_scope import MiniScopeWindow
from .widgets import ElidedLabel, WaveCard
from .watch_widgets import PointWatchWindow, WatchFavorites

NAV_ITEMS = ["主页", "运行监视", "示波器", "历史趋势", "报警记录", "通信监视", "设备与点位", "报告生成"]

#: 设置窗口的四个页签（顺序要与 SettingsDialog 里 addTab 的顺序一致）。
#: 「设置」菜单按这个表逐条列出，点一条就直接打开对应的那一页。
SETTINGS_TABS: tuple[tuple[str, str], ...] = (
    ("界面外观", "配色主题、字体、字号、界面密度与逐项颜色"),
    ("通信", "各通道的协议与连接参数（TCP / RTU），新建与删除通道"),
    ("软件设置", "工程存放位置、最近工程、导出位置、窗口、通信超时、示波器默认值"),
    ("工程设置", "工程名与文件夹名、归档间隔、历史保留天数、库与参数表路径"),
)
IPRJ_FILTER = f"{APP_SHORT} 工程包 (*{project_store.IPRJ_SUFFIX});;工程文件 (project.json);;所有文件 (*)"


class _WriteEmitter(QObject):
    """写值结果从工作线程回到界面线程。"""

    finished = Signal(str, bool, str)


class _PageStack(QStackedWidget):
    """只让当前页面的最小尺寸决定中央区域是否需要滚动。"""

    def __init__(self) -> None:
        super().__init__()
        self.currentChanged.connect(self.updateGeometry)

    def minimumSizeHint(self) -> QSize:
        page = self.currentWidget()
        if page is None:
            return QSize(0, 0)
        return page.minimumSizeHint().expandedTo(page.minimumSize())


class MainWindow(QMainWindow):
    def __init__(
        self,
        project: Project,
        paths: project_store.ProjectPaths,
        workdir: str = "",
        base_dir: str = "",
        parent: QWidget | None = None,
        *,
        defer_startup_windows: bool = False,
        agent: WindowAgent | None = None,
    ) -> None:
        super().__init__(parent)
        prepare_qt()
        self.project = project
        self.paths = paths
        self.workdir = workdir or project_store.default_workdir()
        #: 程序基准目录：软件设置（settings.json）放在这里
        self.base_dir = base_dir or self.workdir
        self.settings = app_settings.load_settings(self.base_dir)
        #: 「控制台 → 按键控制台 ▸」的按键使用次数（键 = control_panel.key_id）
        self._key_usage: dict[str, int] = dict(self.settings.key_usage)
        # 外观要在建控件之前套用，否则第一批控件用的是默认配色
        theme.apply(theme.Appearance.from_dict(self.settings.appearance))
        # 「跟随系统」时系统换了深色/浅色要跟着换（Qt 6.5+ 有 colorSchemeChanged）
        theme.watch_system_scheme(self._on_system_scheme_changed)
        self._apply_window_icon()
        self.storage: Storage | None = None
        self.engine: AcquisitionEngine | None = None
        #: 外部脚本接口：界面里也挂一套，跟脚本用的是同一份门面 + 方法表
        #: （写值路径仍是界面的写值通道，只读/可写跟软件一致）
        self.api_plant = ApiPlant(
            self.project, self.paths, base_dir=self.base_dir, workdir=self.workdir
        )
        self.api = build_api_service(self.api_plant)
        self.agent = agent or WindowAgent()
        self.agent.attach(self)
        #: 定期清理过久的历史数据（按设置的开关启停，间隔见设置里的分钟数）
        self.purge_timer = QTimer(self)
        self.purge_timer.setInterval(30 * 60 * 1000)
        self.purge_timer.timeout.connect(self._auto_purge)
        self.bridge = EngineBridge()
        self._simulator = None
        self._defer_startup_windows = defer_startup_windows
        self._pending_simulator_warning: tuple[str, str] | None = None
        #: CAN 虚拟总线装置 / IEC 61850 仿真装置（跟主仿真器开关一起起停）
        self._can_sim = None
        self._iec61850_sim = None
        self._s7_sim = None
        self._dirty = False
        self._point_dialog: PointDialog | None = None
        self._watch_windows: dict[str, PointWatchWindow] = {}
        #: 全屏状态（F11 / 设置里的「全屏模式」切换）
        self._fullscreen = False
        #: 进全屏前是不是最大化（退出全屏要还原）
        self._was_maximized = False
        #: 各设备上一次的在线状态（用来只在"掉线/恢复"那一刻通知，不刷屏）
        self._device_online: dict[str, bool] = {}
        #: 自动化核心：截屏/数据记录/录音/故障录波/定时赋值共用
        self.automation = AutomationService()
        #: 下发参数记录：写值成功后往里记，「参数记录」工具读它导给下一台设备
        self.param_recorder = ParamRecorder()
        #: 最近一次请求下发的值（写成功后按它记账）
        self._last_write_values: dict[str, Any] = {}
        #: 最近一次请求下发的来源（手动 / 导入），历史表里按它区分
        self._last_write_source: dict[str, str] = {}
        #: 下发历史写文件失败只提示一次（别每个点都弹）
        self._param_history_write_failed = False
        #: 故障录波的环形缓冲：每个采集批次喂一次（在 _on_tags 里），
        #: 触发与成段由「故障录波」工具配置
        self.fault_recorder = FaultRecorder()
        #: 电能与电费：跟着采集记账，工具窗口只是它的显示器
        self.energy = EnergyService(
            project=self.project,
            data_dir=self.paths.data_dir,
            base_dir=self.base_dir,
            tag_of=self._tag_of,
            engine_running=lambda: bool(self.engine is not None and self.engine.running),
            notify=self.notify,
            parent=self,
        )
        self._write_emitter = _WriteEmitter()
        self._write_emitter.finished.connect(self._on_write_finished)

        self.setWindowTitle("")
        self._fit_initial_size()
        self.setStyleSheet(theme.STYLESHEET)

        self._build_pages()
        self._build_menus()
        self._build_statusbar()
        self._style_shell()
        self._connect_bridge()
        self._attach_storage()
        self._attach_engine()
        self.scope_page.set_preferences(self.settings)
        self._show_home()
        self._update_title()
        self._remember_project_path()
        if not defer_startup_windows:
            self.restore_startup_windows()

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start(2000)

        # 时钟单独一个 1 秒的定时器：状态栏那个 2 秒刷新要查数据库，
        # 为了秒针不跳格就把它改成 1 秒不划算
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._refresh_clock)
        self._clock_timer.start(1000)
        self._refresh_clock()

        # 自动化触发判断：300ms 一次足够（现场条件是通道量，不是高频信号），
        # 再快也只是白烧 CPU。动作跑在界面线程，方便直接操作界面。
        self._automation_timer = QTimer(self)
        self._automation_timer.timeout.connect(self._tick_automation)
        self._automation_timer.start(300)

        # 界面全部建好之后才允许"系统配色变了"去重建页面
        self._appearance_ready = True

        # 下发历史：把工程文件夹里留的那份流水读回来（重启后还能查）
        self._load_param_history()

    def restore_startup_windows(self) -> None:
        """启动器在动画结束后再恢复可能显示窗口、浮动面板或提示框的操作。"""
        self._defer_startup_windows = False
        self.restore_embedded_tools()
        if self.settings.keypad_dock_visible:
            self.show_keypad_dock()
        elif self.settings.watch_dock_visible:
            self.show_watch_dock()
        if self.settings.fullscreen:
            self.set_fullscreen(True, remember=False)
        if self._pending_simulator_warning:
            title, message = self._pending_simulator_warning
            self._pending_simulator_warning = None
            QTimer.singleShot(0, self, lambda: QMessageBox.warning(self, title, message))

    # -------------------------------------------------- 界面搭建

    def _apply_window_icon(self) -> None:
        """套用程序图标（assets/icon.ico，打包后随 exe 同级或内嵌）。"""
        from .resources import app_icon

        icon = app_icon()
        if icon is not None and not icon.isNull():
            self.setWindowIcon(icon)

    def _fit_initial_size(self) -> None:
        """恢复上次的窗口大小，或按当前屏幕的逻辑工作区居中放置。"""
        if self._restore_window_geometry():
            return
        preferred_width, preferred_height = 1440, 900
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(preferred_width, preferred_height)
            return
        available = screen.availableGeometry()
        width = min(preferred_width, max(1, available.width() - 60))
        height = min(preferred_height, max(1, available.height() - 60))
        self.resize(width, height)
        self.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )

    def _restore_window_geometry(self) -> bool:
        """恢复上次的窗口大小与位置。不合适（屏幕变了/跑到屏幕外）就当没有。"""
        if not self.settings.remember_window or not self.settings.window_geometry:
            return False
        from PySide6.QtCore import QByteArray

        raw = QByteArray.fromBase64(self.settings.window_geometry.encode("ascii", "ignore"))
        if not self.restoreGeometry(raw):
            return False
        # 屏幕换了（外接显示器拔了）可能落到屏幕外，这时退回居中默认大小
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            frame = self.frameGeometry()
            if not screen.availableGeometry().intersects(frame):
                self.settings.window_geometry = ""
                return False
            # 比屏幕还大的旧记录也要压回来（以前版本可能存下过超宽的窗口）
            available = screen.availableGeometry()
            width = min(self.width(), available.width())
            height = min(self.height(), available.height())
            if (width, height) != (self.width(), self.height()):
                self.resize(width, height)
        return True

    def reset_window_size(self) -> None:
        """忘掉记住的窗口大小，按屏幕重新给一个合适的（窗口被弄乱了时用）。"""
        self.settings.window_geometry = ""
        self.set_fullscreen(False)
        self.showNormal()
        self._fit_initial_size()
        self._save_settings_quietly()
        self._log_status("已恢复默认窗口大小")

    # -------------------------------------------------- 全屏

    def set_fullscreen(self, enabled: bool, remember: bool = True) -> None:
        """进出全屏（设置里可以记住，下次启动直接全屏）。

        ``remember=False`` 只切状态、不写设置 —— 进全屏时用它，免得用户
        按一下 F11 就把"启动即全屏"永久打开。
        """
        enabled = bool(enabled)
        if enabled == self._fullscreen:
            if remember:
                self._store_fullscreen(enabled)
            return
        if enabled:
            # 记住现在是不是最大化，退出全屏时按原样还回去
            self._was_maximized = self.isMaximized()
            self._fullscreen = True
            self.window_action.setChecked(True)
            self.showFullScreen()
            self._log_status("已进入全屏（F11 或 Esc 退出）")
        else:
            self._fullscreen = False
            self.window_action.setChecked(False)
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self._was_maximized = False
            self._log_status("已退出全屏")
        if remember:
            self._store_fullscreen(enabled)

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self._fullscreen)

    def _store_fullscreen(self, enabled: bool) -> None:
        """把全屏偏好写进设置（用户主动切换/在设置里勾选时才落盘）。"""
        if self.settings.fullscreen == enabled:
            return
        self.settings.fullscreen = enabled
        self._save_settings_quietly()

    def is_fullscreen(self) -> bool:
        return self._fullscreen

    def keyPressEvent(self, event) -> None:  # noqa: item2
        # Esc 退出全屏（现场用触摸屏/键盘操作，没鼠标也能出来）
        if event.key() == Qt.Key_Escape and self._fullscreen:
            self.set_fullscreen(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def _remember_window_geometry(self) -> None:
        if not self.settings.remember_window or self._fullscreen:
            # 全屏时存下来的是"全屏那张脸"，下次非全屏启动会变成满屏 —— 不存
            return
        try:
            self.settings.window_geometry = bytes(self.saveGeometry().toBase64()).decode("ascii")
        except (ValueError, TypeError):
            self.settings.window_geometry = ""

    def _build_pages(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        #: 钉进左侧栏的工具页面：工具名 -> 页面控件
        self._embedded: dict[str, QWidget] = {}

        self.sidebar = QWidget()
        self.sidebar_layout = QVBoxLayout(self.sidebar)
        self.sidebar_layout.setContentsMargins(0, 0, 0, 0)
        self.sidebar_layout.setSpacing(0)
        layout.addWidget(self.sidebar)

        self.nav = NavList()
        self.nav.setObjectName("nav")
        self.nav.setAccessibleName("页面导航")
        self.nav.setContextMenuPolicy(Qt.CustomContextMenu)
        self.nav.customContextMenuRequested.connect(self._show_nav_menu)
        self.nav.toolDropped.connect(self.embed_tool)
        page_items = [self._add_nav_item(name, ("page", index)) for index, name in enumerate(NAV_ITEMS)]
        self._dashboard_nav_item = page_items[NAV_ITEMS.index("运行监视")]
        self.dashboard_nav = SourceNavEntry(self._dashboard_nav_item, self.nav)
        self.nav.setItemWidget(self._dashboard_nav_item, self.dashboard_nav)
        self.nav.setCurrentRow(0)
        self.nav.currentRowChanged.connect(self._on_nav)
        self.sidebar_layout.addWidget(self.nav, 1)

        self.stack = _PageStack()
        self._page_widgets: list[QWidget] = []
        self.scope_page = ScopePage(self.project, self.storage)
        self.scope_page.output_path = self.output_path
        self.scope_page.curveStyleChanged.connect(self._on_scope_curve_changed)
        self.scope_page.viewChanged.connect(self._scope_view_changed)
        self.dashboard_nav.activated.connect(lambda: self._show_dashboard_device(None))
        self.dashboard_nav.sourceSelected.connect(self._show_dashboard_device)
        self._create_pages()
        page_scroll = scrollable_page(self.stack)
        self.stack.currentChanged.connect(lambda _index: page_scroll.ensureVisible(0, 0))
        self.stack.currentChanged.connect(self._sync_dashboard_nav)
        self._update_dashboard_nav()
        layout.addWidget(page_scroll, 1)

    def _create_pages(self) -> None:
        """造 9 个页面挂进 stack（主题一变就整页重造，见 :meth:`_recreate_pages`）。

        页面必须占 stack 的头几个位置：导航项存的是 ``("page", 序号)``，
        点导航时按序号取 ``stack.widget(序号)``；钉进左侧栏的工具页排在它们后面。
        """
        self.overview_page = OverviewPage(self.project, self.paths.config_dir or self.paths.root)
        self.dashboard_page = DashboardPage(
            self.project, order=self.settings.display_order,
            group_rows=self.settings.display_group_rows,
        )
        self.trend_page = TrendPage(self.project, self.storage)
        self.alarm_page = AlarmPage(self.storage)
        self.monitor_page = MonitorPage(self.storage)
        self.devices_page = DevicesPage(self.project)
        # 报告生成排在「设备与点位」下面（导航项与 stack 下标必须一一对应：
        # 所以它要插在 device_detail 之前，device_detail 不进导航）
        self.report_page = ReportPage(self.project)
        # 主题切换会整页重造（storage 那时早就建好了），所以这里也接一次，
        # 免得重造后报告页以为"没有历史库"
        self.report_page.set_storage(self.storage)
        self.device_detail_page = DeviceDetailPage(self.project)

        self._page_widgets = [
            self.overview_page,
            self.dashboard_page,
            self.scope_page,
            self.trend_page,
            self.alarm_page,
            self.monitor_page,
            self.devices_page,
            self.report_page,
            # 设备详情不进导航栏，由示意图点击进入
            self.device_detail_page,
        ]
        for index, page in enumerate(self._page_widgets):
            self.stack.insertWidget(index, page)
        self._wire_pages()

    def _bind_overview_actions(self) -> None:
        """主页图元的右键菜单：接上写值、故障查询与编辑入口。"""
        self.overview_page.bind_actions(
            write_value=self._on_write_requested,
            engine_running=lambda: bool(self.engine is not None and self.engine.running),
            active_faults=self._node_faults,
            open_editor=self.open_diagram_editor,
            node_changed=self._on_diagram_node_changed,
        )

    def _node_faults(self, devices: list[str] | None = None) -> list[dict]:
        """某个图元相关的故障：未复位报警 + 离线设备（通讯中断也是故障）。"""
        rows = list(self.alarm_page.active_alarms(devices))
        known = {row.get("device") for row in rows}
        for name in devices or []:
            if self._device_online.get(name) is False and name not in known:
                rows.append(
                    {
                        "time": time.strftime("%H:%M:%S"),
                        "device": name,
                        "tag": "通讯",
                        "level": "critical",
                        "message": "设备通讯中断",
                        "value": None,
                        "state": "未恢复",
                    }
                )
        return rows

    def _on_diagram_node_changed(self) -> None:
        """右键里改了图元定义（挂哪些量、开关点）：标脏，不动别的页面。"""
        self._dirty = True
        self._update_title()
        self._log_status("示意图图元已更新（记得保存工程）")

    def open_diagram_editor(self) -> None:
        tool = ui_tools.find_tool("主回路图编辑")
        if tool is not None:
            self.run_tool(tool)

    def _wire_pages(self) -> None:
        """页面信号接到主窗口（页面会被整页重造，所以接线单独一段）。"""
        self.overview_page.nodeActivated.connect(self._on_diagram_action)
        self._bind_overview_actions()
        self.dashboard_page.writeRequested.connect(self._on_write_requested)
        self.dashboard_page.waveActivated.connect(self._open_point_in_scope)
        self.dashboard_page.orderChanged.connect(self._on_dashboard_order)
        self.dashboard_page.groupLayoutChanged.connect(self._on_dashboard_group_rows)
        self.device_detail_page.writeRequested.connect(self._on_write_requested)
        self.device_detail_page.backRequested.connect(self._show_diagram)
        self.device_detail_page.alarmRequested.connect(self._focus_alarm_device)
        self.device_detail_page.scopeRequested.connect(self._open_point_in_scope)
        self.device_detail_page.workbenchPointsRequested.connect(self._choose_workbench_points)
        for page in (self.dashboard_page, self.device_detail_page):
            page.editRequested.connect(self.open_point_dialog)
            page.contextRequested.connect(self.show_point_menu)
        self.device_detail_page.controlRequested.connect(self.show_device_control_panel)
        # 采集启停后设备详情页要立刻更新"为什么还没有通信状态"
        self.device_detail_page.bind_engine_running(
            lambda: bool(self.engine is not None and self.engine.running)
        )
        self.devices_page.projectChanged.connect(self._on_project_edited)
        self.devices_page.exportCsvRequested.connect(lambda: self.export_csv())
        self.devices_page.importCsvRequested.connect(lambda: self.import_csv())
        self.devices_page.generateCsvRequested.connect(lambda: self.generate_csv_template())
        self.devices_page.alarmRulesRequested.connect(self.open_alarm_rules)
        self.alarm_page.configureRequested.connect(self.open_alarm_rules)
        self.alarm_page.navigateRequested.connect(self._navigate_alarm)
        self.alarm_page.acknowledgeRequested.connect(self._acknowledge_alarms)
        self.alarm_page.resetRequested.connect(lambda event_id: self.engine and self.engine.reset_alarm(event_id))
        self.alarm_page.shelvesChanged.connect(self._sync_alarm_shelves)
        self.alarm_page.testClearRequested.connect(self._clear_alarm_tests)
        self.alarm_page.countChanged.connect(self._alarm_count_changed)
        self.alarm_page.set_devices([device.name for device in self.project.devices])
        # 报告生成：实时值/状态现取（读的是当前引擎），存盘后弹通知
        self.report_page.set_live_provider(self._report_live_data)
        self.report_page.set_output_dir_provider(self._report_output_dir)
        self.report_page.saved.connect(self._on_report_saved)
        self.report_page.failed.connect(lambda message: self._log_status(message))

    # -------------------------------------------------- 报告生成

    def _report_live_data(self) -> tuple[dict, list]:
        """报告用的实时数据：当前引擎的点位快照与设备状态（没采集就返回空）。"""
        if self.engine is None:
            return ({}, [])
        statuses = self.engine.device_summary()
        return (self.engine.tags.snapshot(), statuses)

    def _report_output_dir(self) -> str:
        """报告默认落在工程的 ``报表/documents`` 里（跟截图/录波同一套目录规则）。"""
        if self.paths is not None and (self.paths.report_dir or self.paths.root):
            return self.paths.report_subdir("documents")
        base = self.settings.custom_export_directory if (
            self.settings.export_location == "custom" and self.settings.custom_export_directory
        ) else (self.base_dir or os.getcwd())
        return os.path.join(base, project_store.report_kind_dir("documents"))

    def _on_report_saved(self, path: str) -> None:
        self._log_status(f"报告已保存：{path}")
        self.notify("info", "报告已生成", os.path.basename(path))

    def _recreate_pages(self) -> None:
        """主题换了：整页重造。

        页面里不少颜色是**构造时**写进内联样式的（``setStyleSheet(f"color: {theme.TEXT}")``），
        只换全局样式表它们不会跟着变 —— 从浅色切到深色后，主页标题还是深色，几乎看不见
        （实测过）。页面本身很轻，重建一次比给每个控件加一套"重新取色"接口省事得多。
        """
        current = self.stack.currentWidget()
        index = self.stack.indexOf(current) if current is not None else 0
        dashboard_device = self.dashboard_page.selected_device
        # 报文信号接的是**页面实例**，旧页面删掉后这条线就断了；重造后要接回来，
        # 否则换过主题以后「通信监视 → 原始报文」永远空白（采集其实照常在跑）。
        try:
            self.bridge.frameReceived.disconnect()
        except RuntimeError:
            pass  # 还没接过（构造中途）就当没这回事
        for page in self._page_widgets:
            self.stack.removeWidget(page)
            if page is not self.scope_page:
                page.setParent(None)
                page.deleteLater()
        self._page_widgets = []
        self._create_pages()
        self._connect_page_signals()
        if 0 <= index < self.stack.count():
            self.stack.setCurrentIndex(index)
        self._rebuild_pages(rebuild_scope=False)
        self.dashboard_page.select_device(dashboard_device)
        self._sync_dashboard_nav()
        self.scope_page.refresh_appearance()
        if self.nav.currentRow() == 0 and self.project.home_view == "device":
            self._show_home()

    def _refresh_mini_scope_styles(self) -> None:
        for mini in self.findChildren(MiniScopeWindow):
            if mini.context.project is self.project:
                mini.canvas.refresh_styles()

    def _on_scope_curve_changed(self, pid: str) -> None:
        self._dirty = True
        self._update_title()
        self._refresh_mini_scope_styles()
        for card in self.findChildren(WaveCard):
            if card.pid == pid:
                card.update()


    def _build_menus(self) -> None:
        """左上角菜单栏：文件 / 编辑 / 选择 / 工具 / 控制台 / 设置 / 关于。

        动作对象（``self.action_start`` 等）照旧挂在窗口上，菜单只管摆放位置 ——
        这样老代码、界面探针、测试里对 ``action_*`` 的引用都不会因为改布局而失效。
        """
        # ---------------------------------------------- 动作对象
        self.action_start = QAction("▶ 启动采集", self)
        self.action_start.triggered.connect(self.start_engine)

        self.action_stop = QAction("■ 停止采集", self)
        self.action_stop.triggered.connect(self.stop_engine)
        self.action_stop.setEnabled(False)

        self.action_restart = QAction("⟳ 重启采集", self)
        self.action_restart.triggered.connect(self.restart_engine)

        self.action_open = QAction("打开工程…", self)
        self.action_open.setShortcut(QKeySequence.Open)
        self.action_open.setToolTip("打开工程包 / 工程文件 / 工程目录")
        self.action_open.triggered.connect(self.open_project)

        self.action_save = QAction("保存工程", self)
        self.action_save.setShortcut(QKeySequence.Save)
        self.action_save.setToolTip("把整个工程保存到当前位置（含参数表、历史库）")
        self.action_save.triggered.connect(self.save_project)

        self.action_sim = QAction("启动内置仿真器", self)
        self.action_sim.setToolTip(
            "按启用通道启动本机仿真器：Modbus TCP、S7、IEC 61850 仅监听 127.0.0.1，CAN 仅支持虚拟总线"
        )
        self.action_sim.setCheckable(True)
        self.action_sim.toggled.connect(self._toggle_simulator)

        self.action_periodic = QAction("持续发送…", self)
        self.action_periodic.setToolTip("查看并管理正在周期性写入设备的点位")
        self.action_periodic.triggered.connect(self.show_periodic_overview)

        self.action_automation = QAction("自动化任务…", self)
        self.action_automation.setToolTip(
            "查看所有「满足条件就做点什么」的任务（截屏、数据记录等）"
        )
        self.action_automation.triggered.connect(self.show_automation_overview)

        self.action_control = QAction("按键控制台", self)
        self.action_control.setToolTip(
            "在主窗口右侧展开按键面板（设备下拉 + 常用按键 + 全部命令键 / 位键）\n"
            "面板可以拖出来浮动，点按键不会弹窗打断操作"
        )
        self.action_control.setCheckable(True)
        self.action_control.toggled.connect(self.set_keypad_dock_visible)

        self.action_settings = QAction("全部设置…", self)
        self.action_settings.setToolTip("界面外观、通信参数、软件与工程设置（打开上次停留的那一页）")
        # triggered 会带一个 bool，别让它被当成页签号
        self.action_settings.triggered.connect(lambda: self.open_settings())

        self.action_about = QAction("关于", self)
        self.action_about.setToolTip("软件说明、版本、许可与第三方组件")
        self.action_about.triggered.connect(self._show_about)

        self.action_standards = QAction("标准", self)
        self.action_standards.setToolTip("标准与规范条目索引 + 本地标准库（正文自己导入）")
        self.action_standards.triggered.connect(self._show_standards)

        self.action_manual_help = QAction("帮助", self)
        self.action_manual_help.setToolTip("内置操作手册：21 章，可搜索，能另存 HTML / Markdown")
        self.action_manual_help.triggered.connect(self._show_manual)

        # 全屏：菜单里可点、F11 可切，Esc 可退
        self.window_action = QAction("全屏模式（F11）", self)
        self.window_action.setToolTip("不显示标题栏与边框，整个屏幕都给画面；Esc 退出")
        self.window_action.setCheckable(True)
        self.window_action.setShortcut(QKeySequence("F11"))
        self.window_action.triggered.connect(lambda: self.toggle_fullscreen())

        # ---------------------------------------------- 菜单栏
        bar = self.menuBar()
        bar.setObjectName("mainMenuBar")

        # ---- 文件：工程的新建 / 打开 / 保存都收在这一处
        file_menu = bar.addMenu("文件(&F)")
        file_menu.addAction(self.action_open)
        file_menu.addAction(self.action_save)
        self.recent_menu = file_menu.addMenu("最近打开的工程")
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self._refresh_recent_projects_menu)
        self._refresh_recent_projects_menu()
        save_as_menu = file_menu.addMenu("保存为…")
        self._menu_action(
            save_as_menu,
            "保存参数设置…",
            self.save_parameters_as,
            "只存点位定义（地址/类型/报警…），可选 CSV / TXT / JSON",
        )
        self._menu_action(
            save_as_menu,
            "保存整个工程…",
            self.save_project_as,
            "工程定义 + 参数表 + 历史库，可选工程目录或 .iprj 单文件",
        )
        save_as_menu.addSeparator()
        self._menu_action(
            save_as_menu,
            "保存参数下发历史…",
            self.save_param_history,
            "把上位机下发过的每一个参数（含下发时间、来源）导出成表格，事后可查",
        )
        self._menu_action(
            save_as_menu,
            "导入参数下发历史…",
            self.import_param_history,
            "读一份下发历史表格，按每个参数的最后一次值自动写入并下发",
        )
        file_menu.addSeparator()
        new_menu = file_menu.addMenu("新建 / 示例")
        self._menu_action(new_menu, "新建空白工程", self.new_blank_project)
        self._menu_action(new_menu, "新建单设备调试工程", self.new_single_device_project)
        new_menu.addSeparator()
        for name in project_io.BUILTIN_SAMPLES:
            self._menu_action(
                new_menu,
                f"载入示例：{name}",
                lambda _checked=False, sample=name: self.load_sample(sample),
            )
        file_menu.addSeparator()
        self._menu_action(
            file_menu,
            "打开工程所在文件夹",
            self._open_project_folder,
            "在文件资源管理器里定位当前工程目录",
        )
        file_menu.addSeparator()
        self._menu_action(file_menu, "退出", self.close, "退出前会先把设置与工程收好")

        # ---- 编辑：点位 / 参数表这一层
        edit_menu = bar.addMenu("编辑(&E)")
        self._menu_action(
            edit_menu, "导入参数表…", self.import_parameters, "按扩展名自动识别格式（CSV / JSON）"
        )
        self._menu_action(
            edit_menu, "导出参数表模板", self.generate_csv_template, "给同事照着填的空表"
        )
        self._menu_action(edit_menu, "导出参数表（当前点位）", self.export_csv)
        self._menu_action(edit_menu, "报警规则…", self.open_alarm_rules)
        edit_menu.addSeparator()
        self._menu_action(
            edit_menu,
            "设备与点位配置",
            lambda: self.nav.setCurrentRow(NAV_ITEMS.index("设备与点位")),
            "增删通道 / 设备 / 点位，改地址与报警",
        )
        self._menu_action(
            edit_menu,
            "生成报告…",
            lambda: self.nav.setCurrentRow(NAV_ITEMS.index("报告生成")),
            "把工程/设备/点位/实时值/报警整理成一份文档（骨架，内容待补）",
        )

        # ---- 选择：去哪个页面 / 看哪个点位
        select_menu = bar.addMenu("选择(&S)")
        self._menu_action(select_menu, "主回路视图", self._show_diagram)
        self._menu_action(select_menu, "设备工作台设为主页", lambda: self._set_home_view("device"))
        self._menu_action(select_menu, "主回路设为主页", lambda: self._set_home_view("diagram"))
        select_menu.addSeparator()
        for index, name in enumerate(NAV_ITEMS):
            self._menu_action(
                select_menu,
                name,
                lambda _checked=False, row=index: self.nav.setCurrentRow(row),
            )
        select_menu.addSeparator()
        self._menu_action(select_menu, "上一个页面", lambda: self._step_page(-1))
        self._menu_action(select_menu, "下一个页面", lambda: self._step_page(1))

        # ---- 工具：完全由注册表生成，加工具不用改这个文件
        tools_menu = bar.addMenu("工具(&T)")
        self.fill_tools_menu(tools_menu)

        # ---- 控制台：采集启停 + 各种"运行期窗口"
        console_menu = bar.addMenu("控制台(&C)")
        self.console_menu = console_menu
        console_menu.addAction(self.action_start)
        console_menu.addAction(self.action_stop)
        console_menu.addAction(self.action_restart)
        console_menu.addSeparator()
        console_menu.addAction(self.action_sim)
        console_menu.addSeparator()
        self._build_keypad_menu(console_menu)
        console_menu.addAction(self.action_periodic)
        console_menu.addAction(self.action_automation)
        console_menu.addSeparator()
        self._menu_action(
            console_menu,
            "通信监视",
            lambda: self.nav.setCurrentRow(NAV_ITEMS.index("通信监视")),
            "看原始请求/响应报文",
        )

        # ---- 设置：四个分块直接摆在菜单里，点哪块就打开哪一页
        settings_menu = bar.addMenu("设置(&O)")
        for index, (title, tip) in enumerate(SETTINGS_TABS):
            self._menu_action(
                settings_menu,
                f"{title}…",
                lambda _checked=False, tab=index: self.open_settings(tab),
                tip,
            )
        settings_menu.addSeparator()
        settings_menu.addAction(self.action_settings)
        self.agent.install_menu(settings_menu)
        self._menu_action(
            settings_menu,
            "安装并启用外部驱动…",
            self.install_external_driver,
            "选择受信的 Python 驱动文件并在本次运行中启用",
        )
        settings_menu.addSeparator()
        self._menu_action(
            settings_menu, "恢复默认外观", self._restore_default_appearance, "换回「天蓝」主题与默认字号"
        )
        self._menu_action(settings_menu, "重置窗口大小", self.reset_window_size)
        settings_menu.addSeparator()
        settings_menu.addAction(self.window_action)

        # ---- 关于：三块内容分开给三个入口，各开各的窗口（不再挤在一个三页签对话框里）
        about_menu = bar.addMenu("关于(&A)")
        about_menu.addAction(self.action_about)
        about_menu.addAction(self.action_standards)
        about_menu.addAction(self.action_manual_help)

        self._build_project_header()
        # 右上角复用同一份「控制台」菜单，点开后再选操作，避免误触即启停。
        self.notifications = NotificationCenter(self)
        self.notifications.alarmAction.connect(self._on_notice_alarm)
        self.mode_label = QLabel("未运行")
        self.mode_dot = QLabel()
        self.console_button = QToolButton()
        self.console_button.setObjectName("consoleMenu")
        self.console_button.setText("采集控制")
        self.console_button.setToolTip("打开控制台菜单，启动、停止或重启采集")
        self.console_button.setPopupMode(QToolButton.InstantPopup)
        self.console_button.setMenu(self.console_menu)
        self.console_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.console_button.setIconSize(QSize(15, 15))
        self.corner_box = QWidget(bar)
        self.corner_box.setObjectName("menuCorner")
        corner_row = QHBoxLayout(self.corner_box)
        corner_row.setContentsMargins(0, 0, 8, 0)
        corner_row.setSpacing(0)
        corner_row.addWidget(self.notifications)
        corner_row.addSpacing(6)
        corner_row.addWidget(self.mode_dot)
        corner_row.addWidget(self.mode_label)
        corner_row.addSpacing(10)
        corner_row.addWidget(self.console_button)
        bar.setCornerWidget(self.corner_box, Qt.TopRightCorner)

    def _build_project_header(self) -> None:
        header = QWidget()
        header.setObjectName("projectHeader")
        header.setAttribute(Qt.WA_StyledBackground)
        root = QVBoxLayout(header)
        root.setContentsMargins(13, 6, 9, 10)
        root.setSpacing(1)
        row = QHBoxLayout()
        row.setSpacing(2)
        self.project_state = QLabel()
        self.project_state.setObjectName("projectState")
        self.project_state.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.project_state, 1)
        for action in (self.action_open, self.action_save):
            shortcut = action.shortcut().toString(QKeySequence.NativeText)
            action.setToolTip(f"{action.text()}  {shortcut}\n{action.toolTip()}")
            button = QToolButton()
            button.setObjectName("projectAction")
            button.setDefaultAction(action)
            button.setAccessibleName(action.text())
            row.addWidget(button)
        root.addLayout(row)
        self.project_name = ElidedLabel()
        self.project_name.setObjectName("projectName")
        self.project_name.setTextFormat(Qt.PlainText)
        root.addWidget(self.project_name)
        self.sidebar_layout.insertWidget(0, header)

    def _style_shell(self) -> None:
        """重用现有动作与列表项，主题切换时不丢掉选中的页面或工具。"""
        appearance = theme.appearance()
        icon_size = max(16, appearance.font_size + 4)
        self.nav.setIconSize(QSize(icon_size, icon_size))
        self.dashboard_nav.title.setIconSize(self.nav.iconSize())
        for row in range(self.nav.count()):
            self._style_nav_item(self.nav.item(row))
        self.dashboard_nav.title.setIcon(self._dashboard_nav_item.icon())
        self.action_open.setIcon(line_icon("打开", theme.TEXT_DIM))
        self.action_save.setIcon(line_icon("保存", theme.TEXT_DIM))
        self.console_button.setIcon(line_icon("展开", theme.TEXT))
        self._style_mode_label()
        self._fit_shell()

    def _fit_shell(self) -> None:
        # 小屏把空间留给画布，大字号仍需读全最长的一级页面名。
        font_size = theme.appearance().font_size
        width = min(174, self.width() // 7)
        target = max(width, 86 + 6 * font_size)
        if self.sidebar.minimumWidth() != target:
            self.sidebar.setFixedWidth(target)
        # 窄窗口给最近一条操作信息留出空间，完整路径仍在工程名提示里。
        self.status_path.setVisible(self.width() >= 58 * font_size)

    def resizeEvent(self, event) -> None:  # noqa: item2
        super().resizeEvent(event)
        if hasattr(self, "status_path"):
            self._fit_shell()

    def _menu_action(self, menu: QMenu, text: str, slot, tip: str = "") -> QAction:
        """往菜单里加一条动作。

        菜单项一多，逐条 ``QAction(...) + connect + addAction`` 会写成一长串，
        这里收成一行，读起来就是"菜单里有哪些项"。
        """
        action = QAction(text, self)
        if tip:
            action.setToolTip(tip)
            action.setStatusTip(tip)
        action.triggered.connect(slot)
        menu.addAction(action)
        return action

    def _step_page(self, delta: int) -> None:
        """在导航栏那几页之间往前/往后翻（设备详情页不在循环里，工具页算在内）。"""
        count = self.nav.count()
        if count <= 0:
            return
        current = self.nav.currentRow()
        if current < 0:
            current = 0
        self.nav.setCurrentRow((current + delta) % count)

    def _open_project_folder(self) -> None:
        """在文件资源管理器里定位当前工程目录（交付/找文件时最常用的一步）。"""
        target = self.paths.root or self.base_dir or ""
        if not target or not os.path.isdir(target):
            self._log_status(f"找不到工程目录：{target or '（未保存）'}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _restore_default_appearance(self) -> None:
        """把外观恢复成默认主题（改乱了、或者想回到出厂样子）。"""
        theme.apply_preset(theme.DEFAULT_PRESET)
        self.settings.appearance = theme.Appearance()
        self._save_settings_quietly()
        self._refresh_appearance()
        self._log_status(f"外观已恢复默认（{theme.DEFAULT_PRESET}）")

    def _build_statusbar(self) -> None:
        self.status_device = QLabel()
        self.status_device.setObjectName("deviceCount")
        self.status_storage = ElidedLabel("归档 0 条")
        self.status_storage.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.status_alarms = QPushButton("报警 0")
        self.status_alarms.setObjectName("alarmSummary")
        self.status_alarms.setToolTip("打开报警记录")
        self.status_alarms.clicked.connect(lambda: self.nav.setCurrentRow(NAV_ITEMS.index("报警记录")))
        # 这里放的是完整工程路径，很长 —— 用会省略的标签，别让它把窗口顶宽
        self.status_path = ElidedLabel("", elide=Qt.ElideMiddle)
        self.status_path.setTextFormat(Qt.PlainText)
        self.status_last = ElidedLabel("就绪")
        self.status_last.setTextFormat(Qt.PlainText)
        self.status_last.setObjectName("lastEvent")
        # 现场对时间用得多：状态栏常驻一个时钟，做试验时不用切窗口看
        self.status_clock = QLabel("")
        self.status_clock.setObjectName("clock")
        bar = self.statusBar()
        bar.addWidget(self.status_device)
        bar.addWidget(self.status_alarms)
        bar.addWidget(self.status_storage)
        bar.addPermanentWidget(self.status_path, 1)
        bar.addPermanentWidget(self.status_last, 2)
        bar.addPermanentWidget(self.status_clock)

    def _style_mode_label(self) -> None:
        running = self.engine is not None and self.engine.running
        color = theme.QUALITY_GOOD if running else theme.TEXT_DIM
        self.mode_dot.setPixmap(line_icon("状态", color).pixmap(17, 17))
        self.mode_label.setStyleSheet(f"color: {theme.TEXT if running else theme.TEXT_DIM};")
        self._refresh_device_count()

    def _refresh_device_count(self) -> None:
        if self.engine is not None and self.engine.running:
            online, total = self.engine.online_count()
            self.status_device.setText(f"设备 {online}/{total} 在线")
        else:
            self.status_device.setText(f"设备 {len(self.project.devices)} 台")

    def _connect_bridge(self) -> None:
        self.bridge.tagsUpdated.connect(self._on_tags)
        self.bridge.deviceStateChanged.connect(self._on_device_state)
        self.bridge.alarmRaised.connect(self._on_alarm)
        self.bridge.logReceived.connect(self._on_log)
        self._connect_page_signals()

    def _connect_page_signals(self) -> None:
        """接上**与页面实例绑定**的信号。

        这类连接在页面整页重造（换主题）时会随旧页面一起失效，所以单独一处，
        方便 :meth:`_recreate_pages` 重建页面后再接一次。
        """
        self.bridge.frameReceived.connect(self.monitor_page.on_frame)

    # -------------------------------------------------- 存储与引擎

    def _attach_storage(self) -> None:
        self._detach_storage()
        self.storage = Storage(self.paths.db_file)
        self.storage.start()
        # 外部脚本接口跟着换工程/换库（界面与脚本共用同一份）
        self.api_plant.set_project(self.project, self.paths)
        self.api_plant.attach_storage(self.storage)
        # 报告页的数据源也跟着换（换工程后别拿着旧库出报告）
        if hasattr(self, "report_page"):
            self.report_page.set_project(self.project)
            self.report_page.set_storage(self.storage)
        self._auto_purge()
        self._sync_purge_timer()

        for page in (self.scope_page, self.trend_page, self.alarm_page, self.monitor_page):
            page.set_storage(self.storage)
        self._attach_energy()

    def _attach_energy(self) -> None:
        """电能账本跟着工程走：换工程/换位置就换账本，旧账先存好。"""
        service = getattr(self, "energy", None)
        if service is None:
            return
        service.set_context(self.project, self.paths.data_dir, self.base_dir)
        service.start()

    def _detach_storage(self) -> None:
        self.purge_timer.stop()
        if hasattr(self, "alarm_page"):
            self.alarm_page.set_storage(None)
        if self.storage is not None:
            self.storage.stop()
            self.storage = None
        if hasattr(self, "api_plant"):
            self.api_plant.attach_storage(None)

    def _sync_purge_timer(self) -> None:
        """按设置决定要不要周期性清理历史数据（关掉开关立刻停）。"""
        if not self.settings.archive_auto_purge:
            self.purge_timer.stop()
            return
        minutes = max(1, int(self.settings.archive_purge_interval_minutes))
        self.purge_timer.setInterval(minutes * 60 * 1000)
        if self.storage is not None:
            self.purge_timer.start()

    def _auto_purge(self) -> None:
        """按工程的「历史保留天数」清掉过久的历史数据。

        现场机器一跑几个月，历史库不清理迟早把硬盘写满。清理失败只记一条日志，
        不影响采集 —— 库被别的进程占着之类的情况不该把整个软件拖住。
        """
        if self.storage is None or not self.settings.archive_auto_purge:
            return
        days = int(self.project.history_retention_days or 0)
        if days <= 0:
            return
        try:
            removed = self.storage.purge(days)
        except Exception as error:  # noqa: BLE001 - 清理失败不能影响采集
            self._log_status(f"自动清理历史数据失败：{error}")
            return
        if removed:
            self.storage.log(
                "软件", "info", f"自动清理：删除 {removed} 条超过 {days} 天的历史数据"
            )
            self._log_status(f"已自动清理 {removed} 条历史数据（保留 {days} 天）")

    def _attach_engine(self) -> None:
        self.engine = AcquisitionEngine(
            self.project,
            storage=self.storage,
            reconnect_interval_s=self.settings.reconnect_interval_s,
            write_timeout_s=self.settings.write_timeout_s,
        )
        self.bridge.attach(self.engine)
        # 脚本接口接上同一个引擎：引擎回调照常喂界面，同时往 API 事件总线发一份
        self.api_plant.attach_engine(self.engine)
        self.engine.restore_alarms()

    def start_engine(self) -> None:
        if self.engine is None or self.engine.running:
            return
        self.engine.restart(self.project)
        self.action_start.setEnabled(False)
        self.action_stop.setEnabled(True)
        self.mode_label.setText("采集中")
        self._style_mode_label()
        active = self.engine.running_channels()
        if active:
            self._log_status(f"采集已启动（{len(active)} 条通道运行）")
        else:
            self._log_status("采集已启动，但没有可运行的通道（检查通道/设备是否已启用）")
            self.notify(
                "warning",
                "采集没有可运行的通道",
                "请在「设备与点位」里勾选通道与设备的「启用」后重新启动采集",
            )
        self.device_detail_page.refresh_status_hint()

    def stop_engine(self) -> None:
        if self.engine is not None:
            self.engine.stop()
        self.action_start.setEnabled(True)
        self.action_stop.setEnabled(False)
        self.mode_label.setText("已停止")
        self._style_mode_label()
        self._log_status("采集已停止")
        self.device_detail_page.refresh_status_hint()

    def restart_engine(self) -> None:
        self.stop_engine()
        self.start_engine()

    # -------------------------------------------------- 数据分发

    def _on_tags(self, values: dict) -> None:
        # 故障录波要按采集节奏往回记，所以挂在标签更新上（比自动化那 300ms 更细）
        self.fault_recorder.feed(values)
        self.dashboard_page.on_tags(values)
        self.scope_page.on_tags(values)
        self.trend_page.on_tags(values)
        self.device_detail_page.on_tags(values)
        self.overview_page.set_values(values)
        # 队列中可能还有旧工程的通知，只从当前引擎的点表读取观察值。
        for pid in self.project.watch_favorites:
            if pid in values:
                self.watch_panel.update_value(pid, self._tag_of(pid))
        for pid, window in self._watch_windows.items():
            if pid in values:
                window.update_value(self._tag_of(pid))

    def _on_device_state(self, status) -> None:
        self.dashboard_page.on_device_state(status)
        self.device_detail_page.on_device_state(status)
        self.monitor_page.on_device_state(status, self._channel_of_device(status.name))
        # 掉线/恢复各通知一次（引擎每次状态变化都会回调，这里做去重）
        was_online = self._device_online.get(status.name)
        now_online = bool(status.connected)
        self._device_online[status.name] = now_online
        if now_online and was_online is False:
            self.notify("info", "设备恢复", f"{status.name} 已恢复连接")
        elif not now_online and was_online is not False:
            reason = f"：{status.error}" if getattr(status, "error", "") else ""
            self.notify("critical", "设备离线", f"{status.name} 通讯中断{reason}")

    def _channel_of_device(self, device_name: str) -> str:
        device = self.project.device(device_name)
        return device.channel if device is not None else ""

    def _on_alarm(self, event) -> None:
        self.alarm_page.on_alarm(event)
        if getattr(event, "transition", "raised") in ("ready", "resumed"):
            return
        self._log_status(event.message)
        prefix = "测试 · " if getattr(event, "source", "runtime") == "test" else ""
        if event.active:
            self.notifications.add(
                event.level, f"{prefix}{event.device} 报警", event.message,
                alarm_device=event.device, alarm_event_id=getattr(event, "event_id", ""),
            )
            if self.settings.alarm_sound and os.name == "nt" and event.level in ("warning", "critical"):
                import winsound
                winsound.MessageBeep(winsound.MB_ICONHAND if event.level == "critical" else winsound.MB_ICONEXCLAMATION)
        else:
            self.notify("info", f"{prefix}报警复位", event.message)

    def open_alarm_rules(self, pid="") -> None:
        dialog = AlarmRulesDialog(
            self.project, self._alarm_rules_changed,
            lambda device, point, value: self.engine and self.engine.test_alarm_value(device, point, value),
            self, pid if isinstance(pid, str) else "",
        )
        fit_to_available_screen(dialog)
        dialog.exec()

    def _alarm_rules_changed(self) -> None:
        self._dirty = True
        self._update_title()
        self.devices_page.refresh_tree()

    def _navigate_alarm(self, action, row) -> None:
        if action == "point":
            self.open_point_dialog(row["pid"])
        elif action == "device":
            self.show_device_detail(row["device"])
        else:
            self.nav.setCurrentRow(NAV_ITEMS.index("历史趋势"))
            self.trend_page.show_alarm_period(row["pid"], row["ts"], row.get("clear_ts"))

    def _acknowledge_alarms(self, ids, operator, note) -> None:
        if self.engine is not None:
            self.engine.acknowledge_alarms(ids, operator, note)

    def _sync_alarm_shelves(self) -> None:
        if self.storage is not None and self.engine is not None:
            self.engine.alarms.set_shelves(self.storage.alarm_shelves())

    def _clear_alarm_tests(self) -> None:
        if self.engine is not None:
            self.engine.test_alarms.clear()
        if self.storage is not None:
            self.storage.purge_test_alarms()

    def _alarm_count_changed(self, count, unacked) -> None:
        if hasattr(self, "status_alarms"):
            label = f"报警 {count}"
            if unacked:
                label += f"（未确认 {unacked}）"
            self.status_alarms.setText(label)
            self._set_flag(self.status_alarms, "attention", bool(unacked))
        rows = self.alarm_page.active_alarms()
        grouped = {}
        for record in rows:
            if not record["acked"]:
                grouped.setdefault(record["device"], []).append(record["level"])
        self.devices_page.set_alarm_badges(grouped)
        self.overview_page.canvas.set_alarm_badges(grouped)
        if not self.device_detail_page.workbench.isHidden():
            name = self.device_detail_page.device_name
            recent = self.storage.query_alarms(limit=12, devices=(name,), source="runtime") if self.storage else []
            self.device_detail_page.update_workbench_alarms(recent or [r for r in rows if r["device"] == name])

    def notify(self, level: str, title: str, text: str = "") -> None:
        """往右上角通知中心加一条（故障/报警级别会让红点闪烁）。"""
        center = getattr(self, "notifications", None)
        if center is None:
            return
        center.add(level, title, text)

    def _on_log(self, channel: str, level: str, message: str) -> None:
        self.monitor_page.on_log(channel, level, message)
        if level in ("warning", "error"):
            self._log_status(f"[{channel}] {message}")

    def _log_status(self, text: str) -> None:
        self.status_last.setText(f"{time.strftime('%H:%M:%S')} {text}")

    # -------------------------------------------------- 导航

    def _show_dashboard_device(self, device: str | None) -> None:
        self.dashboard_page.select_device(device)
        self.nav.setCurrentItem(self._dashboard_nav_item)
        self.stack.setCurrentWidget(self.dashboard_page)
        self._sync_dashboard_nav()

    def _update_dashboard_nav(self) -> None:
        sources = self.dashboard_page.device_sources
        self.dashboard_nav.set_sources(tuple((name, name) for name in sources) if len(sources) > 1 else ())
        self._sync_dashboard_nav()

    def _sync_dashboard_nav(self) -> None:
        active = self.stack.currentWidget() is self.dashboard_page
        self.dashboard_nav.set_selection(active, self.dashboard_page.selected_device)

    def _add_nav_item(self, text: str, data: tuple) -> QListWidgetItem:
        """往左侧栏加一条。``data`` 决定这一条是什么：``("page", 序号)`` 或 ``("tool", 工具名)``。"""
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, data)
        self._style_nav_item(item)
        if data[0] == "tool":
            item.setToolTip(f"工具页「{data[1]}」　右键可以移出左侧栏")
        self.nav.addItem(item)
        return item

    def _style_nav_item(self, item: QListWidgetItem) -> None:
        name = item.text() if item.data(Qt.UserRole)[0] == "page" else "工具"
        item.setIcon(line_icon(name, theme.TEXT_DIM, theme.ACCENT))

    def _nav_row_of_tool(self, name: str) -> int:
        for row in range(self.nav.count()):
            item = self.nav.item(row)
            if item is not None and item.data(Qt.UserRole) == ("tool", name):
                return row
        return -1

    def _on_nav(self, row: int) -> None:
        item = self.nav.item(row) if row >= 0 else None
        if item is None:
            return
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            kind, value = data
            if kind == "page":
                if int(value) == 0:
                    self._show_home()
                    return
                page = self.stack.widget(int(value))
                if page is not None:
                    self.stack.setCurrentWidget(page)
                return
            if kind == "tool":
                page = self._embedded.get(str(value))
                if page is not None:
                    self.stack.setCurrentWidget(page)
                return
        self.stack.setCurrentWidget(self.stack.widget(row))

    # -------------------------------------------------- 工具页（钉进左侧栏）

    def _show_nav_menu(self, pos) -> None:
        """左侧栏右键：移出工具页 / 把某个工具钉进来。"""
        row = self.nav.indexAt(pos).row()
        item = self.nav.item(row) if row >= 0 else None
        data = item.data(Qt.UserRole) if item is not None else None

        menu = QMenu(self)
        if isinstance(data, tuple) and data[0] == "tool":
            name = str(data[1])
            open_action = menu.addAction("切到这个工具页")
            open_action.triggered.connect(lambda: self.show_tool_page(name))
            remove = menu.addAction(f"把「{name}」移出左侧栏")
            remove.triggered.connect(lambda: self.remove_tool_page(name))
            menu.addSeparator()

        candidates = [tool for tool in ui_tools.tools() if tool.non_modal]
        if candidates:
            submenu = menu.addMenu("把工具钉到左侧栏")
            for tool in candidates:
                action = submenu.addAction(tool.name)
                if tool.name in self._embedded:
                    action.setEnabled(False)
                    action.setText(f"{tool.name}（已在左侧栏）")
                else:
                    action.triggered.connect(
                        lambda _checked=False, name=tool.name: self.embed_tool(name)
                    )
        if menu.actions():
            menu.exec(self.nav.mapToGlobal(pos))

    def embed_tool(self, name: str) -> bool:
        """把一个非模态工具钉成左侧栏里的页面（拖进来或点「钉住」都走这里）。"""
        tool = ui_tools.find_tool(name)
        if tool is None:
            self._log_status(f"没有叫「{name}」的工具")
            return False
        if not tool.non_modal:
            QMessageBox.information(
                self,
                "这个工具不能钉",
                f"「{name}」是对话框类工具（打开时不能操作主界面），\n所以只能单独打开，不能放到左侧栏。",
            )
            return False
        if name in self._embedded:
            self.show_tool_page(name)
            return True

        try:
            page = tool.build(self.tool_context())
        except Exception as exc:  # 单个工具出问题不该把主窗口带崩
            QMessageBox.critical(self, "工具出错", f"「{name}」打开失败：\n{exc}")
            return False

        self.stack.addWidget(page)
        self._embedded[name] = page
        self._add_nav_item(f"{TOOL_PAGE_PREFIX}{name}", ("tool", name))
        self._remember_embedded_tools()

        # 浮动窗口还开着就关掉，免得同一份内容有两处
        floating = type(tool)._window
        if floating is not None:
            try:
                floating.close()
            except RuntimeError:
                pass
            type(tool)._window = None

        self.show_tool_page(name)
        self._log_status(f"「{name}」已钉到左侧栏（右键可移出）")
        return True

    def show_tool_page(self, name: str) -> bool:
        page = self._embedded.get(name)
        row = self._nav_row_of_tool(name)
        if page is None or row < 0:
            return False
        self.nav.setCurrentRow(row)
        self.stack.setCurrentWidget(page)
        return True

    def remove_tool_page(self, name: str) -> bool:
        page = self._embedded.pop(name, None)
        row = self._nav_row_of_tool(name)
        if row >= 0:
            self.nav.takeItem(row)
        if page is not None:
            if self.stack.currentWidget() is page:
                self.nav.setCurrentRow(0)
            self.stack.removeWidget(page)
            page.deleteLater()
        self._remember_embedded_tools()
        if page is not None:
            self._log_status(f"「{name}」已移出左侧栏")
            return True
        return False

    def _remember_embedded_tools(self) -> None:
        self.settings.embedded_tools = list(self._embedded)
        self._save_settings_quietly()

    def restore_embedded_tools(self) -> None:
        """按设置里记的名单把工具页恢复回来（启动时、换工程后各调一次）。"""
        for name in list(self.settings.embedded_tools):
            if name in self._embedded:
                continue
            tool = ui_tools.find_tool(name)
            if tool is None or not tool.non_modal:
                continue
            try:
                page = tool.build(self.tool_context())
            except Exception:  # noqa: BLE001 - 工具坏了不该拖垮启动
                continue
            self.stack.addWidget(page)
            self._embedded[name] = page
            self._add_nav_item(f"{TOOL_PAGE_PREFIX}{name}", ("tool", name))

    def _rebuild_embedded_tools(self) -> None:
        """工程对象整个换掉后，工具页里拿着的是旧工程，重建一遍。"""
        names = list(self._embedded)
        for name in names:
            page = self._embedded.pop(name, None)
            row = self._nav_row_of_tool(name)
            if row >= 0:
                self.nav.takeItem(row)
            if page is not None:
                self.stack.removeWidget(page)
                page.deleteLater()
        self.restore_embedded_tools()

    def _on_diagram_action(self, action: str, target: str) -> None:
        if action == "device":
            self.show_device_detail(target)
        elif action == "page":
            if target in NAV_ITEMS:
                self.nav.setCurrentRow(NAV_ITEMS.index(target))
            else:
                QMessageBox.information(self, "提示", f"页面「{target}」不存在")
        elif action == "point":
            self._open_point_in_scope(target)
        elif action == "alarm":
            self._focus_alarm_device(target)
        else:
            QMessageBox.information(self, "提示", f"节点未配置跳转行为（action={action}）")

    def show_device_detail(self, device_name: str) -> None:
        self.device_detail_page.show_device(device_name)
        self.stack.setCurrentWidget(self.device_detail_page)
        self.nav.setCurrentRow(-1)  # 取消导航高亮，避免误导
        if self.device_detail_page.table.rowCount() == 0:
            self._log_status(f"设备「{device_name}」没有点位")

    def _scope_view_changed(self) -> None:
        self._dirty = True
        self._update_title()

    def _focus_alarm_device(self, name: str) -> None:
        self.nav.setCurrentRow(NAV_ITEMS.index("报警记录"))
        self.alarm_page.focus_device(name)

    def _on_notice_alarm(self, device: str, event_id: str, acknowledge: bool) -> None:
        self._focus_alarm_device(device)
        if acknowledge:
            self.alarm_page.confirm_event(event_id)

    def _show_diagram(self) -> None:
        self.nav.setCurrentRow(0)
        self.stack.setCurrentWidget(self.overview_page)

    def _set_home_view(self, mode: str) -> None:
        if mode == "device" and len(self.project.devices) != 1:
            self._log_status("设备工作台主页适用于只有一台设备的工程")
            return
        self.project.home_view = mode
        self._dirty = True
        self.nav.setCurrentRow(0)
        self._show_home()
        self._update_title()

    def _show_home(self) -> None:
        if self.project.home_view != "device" or len(self.project.devices) != 1:
            self.stack.setCurrentWidget(self.overview_page)
            if len(self.project.devices) == 1 and hasattr(self, "status_last"):
                self.status_last.setText("单设备工程可在「选择」中切换设备工作台")
            return
        device = self.project.devices[0]
        tags = self.engine.tags.snapshot() if self.engine else {}
        recent = self.storage.query_alarms(limit=12, devices=(device.name,), source="runtime") if self.storage else []
        self.device_detail_page.show_workbench(device, self.project.workbench_points, tags, recent)
        self.stack.setCurrentWidget(self.device_detail_page)

    def _choose_workbench_points(self) -> None:
        device = self.project.device(self.device_detail_page.device_name)
        if device is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("选择关键实时值（最多 12 项）")
        layout = QVBoxLayout(dialog)
        points = QListWidget()
        for point in device.points:
            key = point_id(device.name, point.name)
            item = QListWidgetItem(point.title, points)
            item.setData(Qt.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if key in self.project.workbench_points else Qt.Unchecked)
        layout.addWidget(points)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.Accepted:
            self.project.workbench_points = [points.item(i).data(Qt.UserRole) for i in range(points.count())
                                             if points.item(i).checkState() == Qt.Checked][:12]
            self._scope_view_changed()
            self._show_home()

    # -------------------------------------------------- 点位操作（双击 / 右键）

    def _open_external_scope(self) -> None:
        self.scope_page.select_source("external")
        self.nav.setCurrentRow(NAV_ITEMS.index("示波器"))
        self.stack.setCurrentWidget(self.scope_page)

    def _open_point_in_scope(self, pid: str) -> None:
        """在示波器里显示某个点位。

        任意点位都能加进来，不限于参数表里标了「示波器=是」的：
        现场临时想看某个量是常事。
        """
        self.nav.setCurrentRow(NAV_ITEMS.index("示波器"))
        if not self.scope_page.add_point(pid):
            self._log_status(f"工程里没有点位 {pid}")

    def _tag_of(self, pid: str) -> TagValue:
        if self.engine is not None:
            return self.engine.tags.get(pid)
        return TagValue(pid=pid)

    def _periodic_of(self, pid: str):
        """该点位正在运行的持续发送任务（没在发则为 None）。"""
        if self.engine is None:
            return None
        for task in self.engine.periodic_tasks():
            if task.pid == pid:
                return task
        return None

    def open_point_dialog(self, pid: str) -> None:
        """双击点位控件：打开参数对话框（改值 / 单发 / 持续发送 / 看位状态）。"""
        found = self.project.find_point(pid)
        if found is None:
            self._log_status(f"工程里没有点位 {pid}")
            return
        _device, point = found

        if self._point_dialog is not None:
            self._point_dialog.close()
            self._point_dialog = None

        dialog = PointDialog(
            pid,
            point,
            value_of=self._tag_of,
            periodic_of=self._periodic_of,
            default_interval_ms=self.settings.periodic_default_interval_ms,
            parent=self,
        )
        dialog.set_project_entry(self.project.periodic_write(pid))
        dialog.writeRequested.connect(self._on_write_requested)
        dialog.periodicRequested.connect(self._start_periodic)
        dialog.periodicStopRequested.connect(self._stop_periodic)
        dialog.definitionRequested.connect(self._reveal_point_definition)
        dialog.alarmRequested.connect(self.open_alarm_rules)
        dialog.finished.connect(self._on_point_dialog_closed)
        self._point_dialog = dialog
        fit_to_available_screen(dialog)
        dialog.show()

    def _on_point_dialog_closed(self, _result: int) -> None:
        self._point_dialog = None

    def _reveal_point_definition(self, pid: str) -> None:
        """到「设备与点位」页选中这个点位的定义，方便改地址/类型/量程。"""
        self.nav.setCurrentRow(NAV_ITEMS.index("设备与点位"))
        if not self.devices_page.select_point(pid):
            self._log_status(f"在配置树里没找到 {pid}")

    # -------------------------------------------------- 工具（可插拔）

    def build_tools_menu(self, parent: QWidget | None = None) -> QMenu:
        """按注册表生成「工具」菜单（右键菜单、工具按钮等处用）。

        工具只在 ``icomm/ui/tools/`` 里注册，这里不出现任何具体工具的名字 ——
        以后加工具不用改这个文件。
        """
        menu = QMenu(parent or self)
        self.fill_tools_menu(menu)
        return menu

    def fill_tools_menu(self, menu: QMenu) -> None:
        """把工具注册表里的条目填进**已有的**菜单。

        菜单栏的「工具」直接调这个，而不是"先 build 一个再搬动作"：
        ``addAction(text)`` 建出来的动作，Qt 父对象是那个菜单，搬到别的菜单之后
        原来的菜单一析构就会把动作删掉，菜单栏上留下悬空指针 —— 退出时直接崩。
        """
        grouped = ui_tools.tools_by_group()
        if not grouped:
            empty = menu.addAction("（没有可用工具）")
            empty.setEnabled(False)
            return

        first = True
        for group, tools in grouped.items():
            if not first:
                menu.addSeparator()
            first = False
            submenu = menu
            if len(grouped) > 1:
                submenu = menu.addMenu(group)
            for tool in tools:
                action = submenu.addAction(tool.name)
                if tool.description:
                    action.setToolTip(tool.description)
                action.triggered.connect(
                    lambda _checked=False, t=tool: self.run_tool(t)
                )

    def tool_context(self) -> ui_tools.ToolContext:
        """组装工具上下文。

        工具只拿这个对象，不直接碰主窗口内部结构 —— 这样主窗口怎么改都不会
        把工具弄坏。新增工具需要的公共能力就加到 :class:`ToolContext` 上。
        """
        report_dir = self.paths.report_dir or self.base_dir
        if self.settings.export_location == "custom":
            report_dir = self.settings.custom_export_directory or report_dir
        return ui_tools.ToolContext(
            project=self.project,
            window=self,
            settings=self.settings,
            tag_of=self._tag_of,
            write=lambda pid, value: self._on_write_requested(pid, value),
            log=lambda level, message: self._log_status(f"[{level}] {message}"),
            engine_running=lambda: bool(self.engine is not None and self.engine.running),
            base_dir=self.base_dir,
            report_dir=report_dir,
            data_dir=self.paths.data_dir or self.base_dir,
            storage=self.storage,
            save_settings=self._save_settings_quietly,
            project_changed=self._on_project_edited,
            reveal_point=self._reveal_point_definition,
            add_to_scope=self._open_point_in_scope,
            open_external_scope=self._open_external_scope,
            set_write_limit=self.set_point_write_limit,
            set_decimals=self.set_point_decimals,
            title_of=self.point_title,
            pin_tool=self.embed_tool,
            notify=lambda level, title, text="": self.notify(level, title, text),
            param_recorder=self.param_recorder,
            param_history_path=self.param_history_path,
            services={"automation": self.automation, "fault": self.fault_recorder,
                      "energy": self.energy, "api": self.api},
        )

    def run_tool(self, tool) -> None:
        """打开一个工具。

        已经钉在左侧栏的工具，这里只是切过去，不再另开一个浮动窗口。
        """
        if self.show_tool_page(tool.name):
            self._log_status(f"已切到工具页：{tool.name}")
            return
        try:
            window = tool.launch(self.tool_context())
        except Exception as exc:  # 单个工具出问题不该把主窗口带崩
            QMessageBox.critical(self, "工具出错", f"「{tool.name}」打开失败：\n{exc}")
            return
        if window is not None and tool.non_modal:
            self._log_status(f"已打开工具：{tool.name}")

    def _save_settings_quietly(self) -> None:
        try:
            app_settings.save_settings(self.settings, self.base_dir)
        except OSError as exc:
            self._log_status(f"设置未保存：{exc}")

    def output_path(self, kind: str, filename: str) -> str:
        root = self.paths.report_dir or self.paths.root or self.base_dir
        if self.settings.export_location == "custom":
            root = self.settings.custom_export_directory or root
        directory = os.path.join(root, project_store.report_kind_dir(kind))
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, filename)

    def point_title(self, pid: str) -> str:
        found = self.project.find_point(pid)
        if found is None:
            return pid
        device, point = found
        return f"{device.name}.{point.title}"

    # -------------------------------------------------- 自动化

    def _tick_automation(self) -> None:
        """把实时值喂给自动化核心（触发判断跑在界面线程，动作可以碰界面）。"""
        if self.engine is None:
            return
        snapshot = self.engine.tags.snapshot()
        if not snapshot:
            return
        try:
            self.automation.tick(snapshot)
        except Exception as exc:  # 自动化出错不能影响采集显示
            self._log_status(f"自动化任务出错：{exc}")

    def show_automation_overview(self) -> None:
        """看有哪些自动化任务在跑，可手动触发或删除。"""
        panel = AutomationPanel(self.automation, parent=self)
        fit_to_available_screen(panel)
        panel.exec()
        if panel.changed and self.engine is not None:
            self._log_status(f"自动化任务：{len(self.automation.tasks)} 个")

    # -------------------------------------------------- 点位写值限幅 / 小数位

    def set_point_write_limit(self, pid: str, low, high) -> bool:
        """设置某个点位的写值上下限（None = 不限）。"""
        found = self.project.find_point(pid)
        if found is None:
            return False
        _device, point = found
        point.write_min = None if low is None else float(low)
        point.write_max = None if high is None else float(high)
        self._on_project_edited()
        self._log_status(f"{pid} 写值限幅设为 {point.write_limit_text()}")
        return True

    def set_point_decimals(self, pid: str, decimals: int) -> bool:
        """设置某个点位的显示小数位数。"""
        found = self.project.find_point(pid)
        if found is None:
            return False
        _device, point = found
        point.decimals = max(0, min(6, int(decimals)))
        self._on_project_edited()
        self._log_status(f"{pid} 显示小数位改为 {point.decimals}")
        return True

    def set_point_display_base(self, pid: str, base) -> bool:
        """设置某个点位的显示进制（10 / 16 / 2 / 8）。

        只改界面怎么显示，读到/写下去的原始值不变；非十进制按整数取整显示
        （看状态字、寄存器最常用）。
        """
        found = self.project.find_point(pid)
        if found is None:
            return False
        _device, point = found
        point.display_base = normalize_base(base)
        self._on_project_edited()
        self._log_status(
            f"{pid} 显示进制改为 {DISPLAY_BASES.get(point.display_base, '十进制')}"
        )
        return True

    def edit_point_write_limit(self, pid: str) -> None:
        """右键菜单入口：改写值限幅。"""
        found = self.project.find_point(pid)
        if found is None:
            return
        _device, point = found
        dialog = WriteLimitDialog(pid, point, parent=self)
        fit_to_available_screen(dialog)
        if dialog.exec() != WriteLimitDialog.Accepted:
            return
        low, high = dialog.values()
        self.set_point_write_limit(pid, low, high)

    def edit_point_decimals(self, pid: str) -> None:
        """右键菜单入口：改显示小数位数。"""
        found = self.project.find_point(pid)
        if found is None:
            return
        _device, point = found
        value, ok = QInputDialog.getInt(
            self,
            "显示小数位数",
            f"{point.title}（{pid}）\n当前 {point.decimals} 位",
            point.decimals,
            0,
            6,
            1,
        )
        if ok:
            self.set_point_decimals(pid, value)

    # -------------------------------------------------- 小窗口按键控制

    def _panel_kwargs(self) -> dict:
        """所有控制面板共用的取值与状态查询函数。"""
        return {
            "value_of": self._tag_of,
            "periodic_of": self._periodic_of,
            "engine_running": lambda: bool(self.engine is not None and self.engine.running),
        }

    def panel_points_for(self, device_name: str) -> list[str]:
        """软件设置里记着的、用户手动加进该设备控制台的点位。"""
        stored = self.settings.panel_points.get(device_name)
        return list(stored) if isinstance(stored, (list, tuple)) else []

    def _connect_panel(self, panel) -> None:
        panel.writeRequested.connect(self._on_write_requested)
        panel.periodicRequested.connect(self._start_periodic)
        panel.periodicStopRequested.connect(self._stop_periodic)
        panel.dialogRequested.connect(self.open_point_dialog)

    def show_point_control_panel(self, pid: str) -> None:
        """给单个点位调出小窗口按键面板。"""
        try:
            panel = control_panel.open_point_panel(
                self, project=self.project, pid=pid, **self._panel_kwargs()
            )
        except ValueError as exc:
            self._log_status(str(exc))
            return
        self._connect_panel(panel)
        self._log_status(f"已调出 {pid} 的按键面板")

    def show_device_control_panel(self, device_name: str) -> None:
        """调出某台设备的控制台（默认列出参数表里的命令点位）。"""
        try:
            panel = control_panel.open_device_panel(
                self,
                project=self.project,
                device_name=device_name,
                extra_pids=self.panel_points_for(device_name),
                on_pick_points=self.pick_panel_points,
                **self._panel_kwargs(),
            )
        except ValueError as exc:
            self._log_status(str(exc))
            return
        self._connect_panel(panel)
        self._log_status(f"已调出「{device_name}」控制台")

    def pick_panel_points(self, device_name: str, selected: list[str]) -> None:
        """选择控制台上还要显示哪些点位，选完重建面板。"""
        device = self.project.device(device_name)
        if device is None:
            return
        dialog = control_panel.PanelPointPicker(device, selected, parent=self)
        fit_to_available_screen(dialog)
        if dialog.exec() != control_panel.PanelPointPicker.Accepted:
            return
        self.settings.panel_points[device_name] = dialog.selected()
        try:
            app_settings.save_settings(self.settings, self.base_dir)
        except OSError as exc:
            self._log_status(f"控制台点位选择未保存：{exc}")
        control_panel.close_device_panel(device_name)
        self.show_device_control_panel(device_name)
        self._log_status(
            f"「{device_name}」控制台显示 {len(dialog.selected())} 个额外点位"
        )

    #: 「按键控制台」勾选项（勾上 = 主窗口右侧出面板）
    def _build_keypad_menu(self, console_menu: QMenu) -> None:
        """「控制台 → 按键控制台」：勾选就打开主窗口右侧的停靠面板。

        以前试过两种"更快"的做法 —— 把面板塞进菜单（鼠标一停就展开）和点菜单项直接开
        置顶小窗 —— 现场都反馈会卡住：菜单还开着的时候弹窗/抢焦点，主窗口就点不动了。
        现在只留一个开关，面板是主窗口的一部分（可拖动、可拖出去浮动），
        点按键不弹任何模态框。
        """
        self.keypad_dock = QDockWidget("控制台", self)
        self.keypad_dock.setObjectName("keypadDock")
        self.keypad_dock.setAllowedAreas(
            Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea
        )
        self.keypad_dock.setFeatures(
            QDockWidget.DockWidgetClosable
            | QDockWidget.DockWidgetMovable
            | QDockWidget.DockWidgetFloatable
        )
        self.addDockWidget(Qt.RightDockWidgetArea, self.keypad_dock)
        self.console_tabs = QTabWidget(self.keypad_dock)
        self.keypad_dock.setWidget(self.console_tabs)
        self._build_keypad_dock()
        self.watch_panel = WatchFavorites(self.console_tabs)
        self.console_tabs.addTab(self.watch_panel, "观察收藏栏")
        self.watch_panel.removeRequested.connect(self._remove_watch_favorite)
        self.watch_panel.set_project(self.project, self._tag_of)
        self.keypad_dock.hide()
        console_menu.addAction(self.action_control)
        self.action_watch = console_menu.addAction("观察收藏栏")
        self.action_watch.setCheckable(True)
        self.action_watch.toggled.connect(self._set_watch_dock_visible)
        self.console_tabs.currentChanged.connect(self._sync_console_actions)
        self.keypad_dock.visibilityChanged.connect(self._sync_console_actions)

    def _build_keypad_dock(self) -> None:
        dock = control_panel.KeypadDock(
            self.project,
            **self._panel_kwargs(),
            extra_pids_of=self.panel_points_for,
            on_pick_points=self.pick_keypad_points,
            parent=self.keypad_dock,
        )
        dock.writeRequested.connect(self._on_write_requested)
        dock.periodicRequested.connect(self._start_periodic)
        dock.periodicStopRequested.connect(self._stop_periodic)
        dock.dialogRequested.connect(self.open_point_dialog)
        dock.keyUsed.connect(self._on_key_used)
        dock.floatRequested.connect(self.show_device_control_panel)
        self.keypad_panel = dock
        self.console_tabs.insertTab(0, dock, "按键控制台")
        dock.refresh_frequent(self._key_usage)

    def _rebuild_keypad_dock(self) -> None:
        """换主题 / 换工程后重建面板（内联颜色和旧工程的点位都要换掉）。"""
        if not hasattr(self, "keypad_dock"):
            return
        active = self.console_tabs.currentIndex()
        old = self.keypad_panel
        self.console_tabs.blockSignals(True)
        self.console_tabs.removeTab(0)
        old.deleteLater()
        self._build_keypad_dock()
        self.console_tabs.setCurrentIndex(active)
        self.console_tabs.blockSignals(False)

    def show_keypad_dock(self) -> None:
        """打开右侧「按键控制台」（常用按键按使用次数重排）。"""
        self.keypad_panel.refresh_frequent(self._key_usage)
        self.console_tabs.setCurrentWidget(self.keypad_panel)
        self.keypad_dock.show()
        self.keypad_dock.raise_()
        self._sync_console_actions()

    def set_keypad_dock_visible(self, visible: bool) -> None:
        """菜单勾选状态的唯一入口（勾上=显示面板，取消=收起）。"""
        if visible:
            self.show_keypad_dock()
        else:
            self.keypad_dock.hide()
            self._sync_console_actions()

    def keypad_dock_visible(self) -> bool:
        # 用 isHidden() 而不是 isVisible()：窗口还没显示（含测试/启动早期）时
        # isVisible() 一定是 False，但"用户是不是开着面板"要看有没有被显式藏起来
        return not self.keypad_dock.isHidden() and self.console_tabs.currentWidget() is self.keypad_panel

    def _sync_console_actions(self, *_args) -> None:
        keypad = self.keypad_dock_visible()
        watch = not self.keypad_dock.isHidden() and self.console_tabs.currentWidget() is self.watch_panel
        for action, checked in ((self.action_control, keypad), (self.action_watch, watch)):
            action.blockSignals(True)
            action.setChecked(checked)
            action.blockSignals(False)
        self.settings.keypad_dock_visible = keypad
        self.settings.watch_dock_visible = watch

    def _set_watch_dock_visible(self, visible: bool) -> None:
        if visible:
            self.show_watch_dock()
        else:
            self.keypad_dock.hide()
            self._sync_console_actions()

    def show_watch_dock(self) -> None:
        self.console_tabs.setCurrentWidget(self.watch_panel)
        self.keypad_dock.show()
        self.keypad_dock.raise_()
        self._sync_console_actions()

    def _add_watch_favorite(self, pid: str) -> None:
        if self.project.find_point(pid) is None:
            return
        if pid not in self.project.watch_favorites:
            self.project.watch_favorites.append(pid)
            self._watch_favorites_changed()
        self.show_watch_dock()

    def _remove_watch_favorite(self, pid: str) -> None:
        if pid in self.project.watch_favorites:
            self.project.watch_favorites.remove(pid)
            self._watch_favorites_changed()

    def _watch_favorites_changed(self) -> None:
        self.watch_panel.set_project(self.project, self._tag_of)
        self._dirty = True
        self._update_title()

    def _show_point_watch(self, pid: str) -> None:
        found = self.project.find_point(pid)
        if found is None:
            return
        window = self._watch_windows.get(pid)
        if window is None:
            window = PointWatchWindow(pid, self)
            self._watch_windows[pid] = window
            window.finished.connect(lambda _result: self._watch_windows.pop(pid, None))
        window.bind(*found)
        window.update_value(self._tag_of(pid))
        window.showNormal()
        window.raise_()

    def _close_point_watches(self) -> None:
        for window in list(self._watch_windows.values()):
            window.close()

    def _note_key_used(self, pid: str, kind: str, value) -> None:
        """累计按键使用次数（存进设置，下次启动还按这个排序）。"""
        found = self.project.find_point(pid)
        if found is None:
            return
        device, _point = found
        ident = control_panel.key_id(device.name, pid, kind, value)
        self._key_usage[ident] = self._key_usage.get(ident, 0) + 1
        if len(self._key_usage) > 200:
            keep = sorted(
                self._key_usage.items(), key=lambda entry: entry[1], reverse=True
            )
            self._key_usage = dict(keep[:200])
        self.settings.key_usage = dict(self._key_usage)
        self.keypad_panel.refresh_frequent(self._key_usage)

    def _on_key_used(self, pid: str, kind: str, value) -> None:
        self._note_key_used(pid, kind, value)

    def pick_keypad_points(self, device_name: str, selected: list[str]) -> None:
        """面板里的「添加点位」：选完重建面板。"""
        self.pick_panel_points(device_name, selected)
        self.keypad_panel.refresh_devices()


    def controllable_points(self) -> list[tuple[str, str]]:
        """能用按键控制的点位（有命令、或可写且带位定义）。

        供「控制台」菜单使用；实际生成按键的是
        :mod:`icomm.ui.dialogs.control_panel`。想让某个点位出现按键，
        在参数表里给它填「命令」列或「位定义」列即可。
        """
        entries: list[tuple[str, str]] = []
        for device, point in self.project.iter_points():
            has_buttons = bool(
                point.command_items() or (point.writable and point.bit_labels())
            )
            if has_buttons:
                entries.append(
                    (point_id(device.name, point.name), f"{device.name}.{point.title}")
                )
        return entries

    def build_point_menu(self, pid: str) -> QMenu | None:
        """构造点位右键菜单。

        写值是两种语义，菜单里分开给：**单发**写一次，**持续发送**按周期反复写。
        与弹出动作分开是为了能单独测菜单内容（``exec()`` 会阻塞）。
        """
        found = self.project.find_point(pid)
        if found is None:
            return None
        _device, point = found
        running = self._periodic_of(pid)
        running_engine = self.engine is not None and self.engine.running

        menu = QMenu(self)
        header = menu.addAction(f"{point.title}　（{pid}）")
        header.setEnabled(False)
        menu.addSeparator()

        if point.writable:
            single = menu.addAction("单发写入…")
            single.setEnabled(running_engine)
            single.triggered.connect(lambda: self.open_point_dialog(pid))
            if running is None:
                periodic = menu.addAction("持续发送…")
                periodic.setEnabled(running_engine)
                periodic.setToolTip("按周期反复写同一个值，直到手动停止")
                periodic.triggered.connect(lambda: self.open_point_dialog(pid))
            else:
                state = "发送中" if running.enabled else "已暂停"
                pause = menu.addAction(
                    "暂停持续发送" if running.enabled else "恢复持续发送"
                )
                pause.triggered.connect(
                    lambda: self._toggle_periodic(pid, not running.enabled)
                )
                stop = menu.addAction(
                    f"停止持续发送（{state}，每 {running.interval_ms} ms）"
                )
                stop.triggered.connect(lambda: self._stop_periodic(pid))
        else:
            readonly = menu.addAction("只读点位，不能写入")
            readonly.setEnabled(False)

        menu.addSeparator()
        scope_action = menu.addAction("添加到示波器")
        scope_action.triggered.connect(lambda: self._open_point_in_scope(pid))
        float_action = menu.addAction("在悬浮窗中观察")
        float_action.triggered.connect(lambda: self._show_point_watch(pid))
        favorite_action = menu.addAction("加入观察收藏栏")
        favorite_action.triggered.connect(lambda: self._add_watch_favorite(pid))

        if point.command_items() or (point.writable and point.bit_labels()):
            keys = menu.addAction("调出按键控制小窗口")
            keys.setToolTip("非模态浮动面板，可同时开多个，一边看数据一边按")
            keys.triggered.connect(lambda: self.show_point_control_panel(pid))

        menu.addSeparator()
        limit = menu.addAction(
            f"写值限幅…（当前 {point.write_limit_text()}）"
            if point.has_write_limit
            else "写值限幅…"
        )
        limit.setToolTip("设定上下限，超出的值会被自动夹到边界再下发")
        limit.setEnabled(point.writable)
        limit.triggered.connect(lambda: self.edit_point_write_limit(pid))

        decimals = menu.addAction(f"显示小数位数…（当前 {point.decimals} 位）")
        decimals.setToolTip("只影响显示，不改设备里的值")
        decimals.triggered.connect(lambda: self.edit_point_decimals(pid))

        base_menu = menu.addMenu(
            f"显示进制（当前 {DISPLAY_BASES.get(point.display_base, '十进制')}）"
        )
        base_menu.setToolTip("只影响显示。非十进制按整数取整 —— 看状态字、寄存器最常用")
        for base, label in DISPLAY_BASES.items():
            pick = base_menu.addAction(label)
            pick.setCheckable(True)
            pick.setChecked(base == point.display_base)
            pick.triggered.connect(
                lambda _checked=False, chosen=base: self.set_point_display_base(pid, chosen)
            )

        watch = menu.addAction("用这个变量做触发条件…")
        watch.setToolTip("打开截屏辅助，条件默认选中这个点位")
        watch.triggered.connect(lambda: self._use_point_as_trigger(pid))

        menu.addSeparator()
        define = menu.addAction("编辑点位定义…")
        define.triggered.connect(lambda: self._reveal_point_definition(pid))
        return menu

    def _use_point_as_trigger(self, pid: str) -> None:
        """右键「用这个变量做触发条件」：打开截屏辅助并把点位预选好。"""
        tool = ui_tools.find_tool("截屏辅助")
        if tool is None:
            self._log_status("截屏辅助工具不可用")
            return
        window = tool.launch(self.tool_context())
        if window is not None and hasattr(window, "preselect_pid"):
            window.preselect_pid(pid)

    def show_point_menu(self, pid: str, global_pos) -> None:
        """右键点位控件：弹出菜单。"""
        menu = self.build_point_menu(pid)
        if menu is None:
            return
        if isinstance(global_pos, QPoint):
            menu.exec(global_pos)
        else:
            menu.exec(QPoint(int(global_pos[0]), int(global_pos[1])))

    # -------------------------------------------------- 持续发送

    def _start_periodic(self, pid: str, value, interval_ms: int) -> None:
        if self.engine is None or not self.engine.running:
            QMessageBox.information(
                self, "提示", "请先启动采集，再对该点位持续发送。"
            )
            return
        found = self.project.find_point(pid)
        if found is None:
            return
        _device, point = found

        if self.settings.periodic_confirm:
            per_second = 1000.0 / max(1, int(interval_ms))
            answer = QMessageBox.question(
                self,
                "确认持续发送",
                f"将对 <b>{point.title}</b>（{pid}）每 {interval_ms} ms 写入 <b>{value}</b>。\n\n"
                f"约每秒 {per_second:.1f} 次，会一直发到手动停止。\n"
                "确认要开始吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return

        ok, error = self.engine.set_periodic(pid, value, interval_ms)
        if not ok:
            QMessageBox.warning(self, "无法持续发送", error)
            return
        self._dirty = True
        self._update_title()
        self._log_status(f"{pid} 开始持续发送：每 {interval_ms} ms 写 {value}")

    def _stop_periodic(self, pid: str) -> None:
        if self.engine is not None:
            self.engine.clear_periodic(pid)
        self._dirty = True
        self._update_title()
        self._log_status(f"{pid} 已停止持续发送")

    def _toggle_periodic(self, pid: str, enabled: bool) -> None:
        if self.engine is not None and self.engine.set_periodic_enabled(pid, enabled):
            self._log_status(f"{pid} 持续发送已{'恢复' if enabled else '暂停'}")

    def show_periodic_overview(self) -> None:
        """工具栏「持续发送」：看有哪些在周期写值，并可以停止。"""
        panel = PeriodicPanel(
            self.project,
            list(self.engine.periodic_tasks()) if self.engine else [],
            engine_running=bool(self.engine and self.engine.running),
            default_interval_ms=self.settings.periodic_default_interval_ms,
            parent=self,
        )
        fit_to_available_screen(panel)
        panel.exec()
        if panel.stopped:
            self._dirty = True
            self._update_title()
        if panel.started:
            for pid, value, interval_ms in panel.started:
                self._start_periodic(pid, value, interval_ms)

    # -------------------------------------------------- 写值

    def _on_write_requested(self, pid: str, value, source: str = SOURCE_MANUAL) -> None:
        # 注意：这里**不能弹模态框**。按键面板可能是从菜单/停靠面板点进来的，
        # 模态框会把菜单或面板卡住（现场报过"点按键就卡死"）。
        if self.engine is None or not self.engine.running:
            self._log_status(f"未写值：{pid}（采集未启动）")
            self.notify(
                "warning",
                "请先启动采集",
                f"{pid} 的这次写值被跳过了：写值需要活动的通信链路。",
            )
            return
        found = self.project.find_point(pid)
        if found is None:
            return
        _device, point = found
        if point.data_type == "bool":
            value = bool(value)
        self._last_write_values[pid] = value
        self._last_write_source[pid] = source
        threading.Thread(
            target=self._do_write, args=(pid, value), name=f"vvphmi-write-{pid}", daemon=True
        ).start()

    def _do_write(self, pid: str, value) -> None:
        assert self.engine is not None
        ok, error = self.engine.write(pid, value)
        self._write_emitter.finished.emit(pid, ok, error)

    def _on_write_finished(self, pid: str, ok: bool, error: str) -> None:
        if ok:
            self._log_status(f"{pid} 写入成功")
            self._record_written_param(pid)
        else:
            self._log_status(f"{pid} 写入失败：{error}")
            QMessageBox.warning(self, "写入失败", f"{pid}\n{error}")

    def _record_written_param(self, pid: str) -> None:
        """写成功了就把这个值记进「参数记录」，方便调试完导给下一台设备。

        值取的是这次下发的值（不是读回的），所以不依赖采集是否已经把新值读回来。
        """
        found = self.project.find_point(pid)
        if found is None:
            return
        device, point = found
        value = self._last_write_values.pop(pid, None)
        if value is None:
            return
        source = self._last_write_source.pop(pid, SOURCE_MANUAL)
        before = self.param_recorder.history_count()
        self.param_recorder.record(device.name, point, value, source=source)
        if (
            bool(getattr(self.settings, "params_history_auto", True))
            and self.param_recorder.history_count() > before
        ):
            # 只有真的新记了一条才追加（同一个值挨着连发会合并，不重复写文件）
            event = self.param_recorder.last_event(device.name, point.name)
            if event is not None:
                self._append_param_history(event)

    # -------------------------------------------------- 工程管理

    def _on_dashboard_order(self, group: str, pids: list) -> None:
        """记住运行监视里中键拖出来的顺序（软件级设置，不动工程）。"""
        self.settings.display_order[group] = list(pids)
        try:
            app_settings.save_settings(self.settings, self.base_dir)
        except OSError as exc:
            self._log_status(f"显示顺序没能保存：{exc}")
            return
        self._log_status(f"「{self.dashboard_page.group_label(group)}」顺序已更新（中键拖动）")

    def _on_dashboard_group_rows(self, rows: list) -> None:
        """记住运行监视里拖出来的分组摆法（一行最多两个并排）。"""
        self.settings.display_group_rows = [list(row) for row in rows]
        try:
            app_settings.save_settings(self.settings, self.base_dir)
        except OSError as exc:
            self._log_status(f"分组位置没能保存：{exc}")
            return
        self._log_status("运行监视分组位置已更新")

    def _rebuild_pages(self, *, rebuild_scope: bool = True) -> None:
        """工程对象换掉（或整体改动）后，让各页面重新绑定。"""
        self.overview_page.set_project(self.project, self.paths.config_dir or self.paths.root)
        self.dashboard_page.rebuild(self.project)
        self._update_dashboard_nav()
        if rebuild_scope:
            self.scope_page.set_project(self.project)
            self.scope_page.set_preferences(self.settings)
        self.trend_page.set_project(self.project)
        self.monitor_page.set_channels([c.name for c in self.project.channels])
        self.devices_page.set_project(self.project)
        self.alarm_page.set_devices([device.name for device in self.project.devices])
        self.report_page.set_project(self.project)
        self.device_detail_page.set_project(self.project)
        self.project.watch_favorites[:] = [
            pid for pid in self.project.watch_favorites if self.project.find_point(pid)
        ]
        self.watch_panel.set_project(self.project, self._tag_of)
        for pid, window in list(self._watch_windows.items()):
            found = self.project.find_point(pid)
            if found:
                window.bind(*found)
                window.update_value(self._tag_of(pid))
            else:
                window.close()

    def _on_project_edited(self) -> None:
        self._dirty = True
        self._rebuild_pages()
        if self.nav.currentRow() == 0:
            self._show_home()
        self._update_title()

    # -------------------------------------------------- 设置

    def install_external_driver(self) -> None:
        directory = Path(self.base_dir) / PLUGIN_DIRECTORY
        start = directory if directory.is_dir() else directory.parent
        selected, _ = QFileDialog.getOpenFileName(
            self, "选择受信的外部驱动", str(start), "VVPhmi 驱动 (*.py)"
        )
        if not selected:
            return
        if QMessageBox.question(
            self,
            "确认启用外部驱动",
            f"将运行此文件中的 Python 代码：\n{selected}\n\n"
            "驱动拥有和 VVPhmi 一样的权限。请确认你信任该文件和提供者。\n"
            "启用仅对本次运行有效。是否继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            names = install_driver_plugin(Path(selected), directory)
        except DriverError as exc:
            QMessageBox.warning(self, "外部驱动启用失败", str(exc))
            return
        self.devices_page.refresh_tree()
        text = f"已启用外部驱动：{'、'.join(names)}"
        if self.engine is not None and self.engine.running:
            text += "。重启采集后，该驱动的通道即可启动。"
        self._log_status(text)
        QMessageBox.information(self, "外部驱动已启用", text)

    def settings_dialog(self, tab: int | None = None) -> SettingsDialog:
        """造一个设置窗口（不 ``exec``，方便菜单/测试单独取用）。

        ``tab`` 指定从哪一页打开：0 界面外观 / 1 通信 / 2 软件设置 / 3 工程设置；
        不指定就用上次停留的那一页。
        """
        if isinstance(tab, bool):  # QAction.triggered 会顺便递一个 bool 过来
            tab = None
        initial = self.settings.settings_tab if tab is None else tab
        dialog = SettingsDialog(
            self.settings,
            self.project,
            list(project_io.BUILTIN_SAMPLES),
            parent=self,
            base_dir=self.base_dir,
            project_root=self.paths.root,
            initial_tab=initial,
        )
        fit_to_available_screen(dialog)
        # 外观实时预览时重建页面：有些内联样式只在构造时取一次颜色
        dialog.appearanceChanged.connect(self._refresh_appearance)
        return dialog

    def open_settings(self, tab: int | None = None) -> None:
        """打开设置窗口：界面外观 + 通信 + 软件设置 + 工程设置。

        「设置」菜单里四块各有一条，点哪块就从哪一页打开。
        """
        dialog = self.settings_dialog(tab)
        if dialog.exec() != SettingsDialog.Accepted:
            return
        self.apply_settings(dialog)
        if dialog.folder_rename_to:
            self._rename_project_folder(dialog.folder_rename_to)
        if dialog.reset_window_requested:
            # 记的窗口大小已经清掉了，这里立刻给个合适的大小，不用等下次启动
            self.reset_window_size()

    def _rename_project_folder(self, wanted: str) -> None:
        """把工程文件夹改成英文名（搬不动就保持原名，不会丢东西）。

        Windows 上**目录里有打开的文件就改不了名**（历史库 history.db 正被归档线程
        和查询连接占着），所以先把存储关掉、改完名再按新路径接回来。
        """
        if not self.paths.root:
            return
        relative = self._relative_project_parts()
        self._detach_storage()  # 放开 history.db，否则 Windows 上必然拒绝访问
        target, note = project_store.rename_project_dir(self.paths, wanted, self.workdir)
        if os.path.normcase(target) == os.path.normcase(self.paths.root):
            self._attach_storage()  # 没改成，把存储接回来
            self._log_status(f"工程文件夹未改名：{note}")
            if note and "英文" in note:
                QMessageBox.information(self, "文件夹名要用英文", note)
            return
        self.paths = project_store.resolve(
            self.project, os.path.join(target, *relative), origin_iprj=self.paths.origin_iprj
        )
        self._attach_storage()
        self._update_title()
        self._log_status(f"工程文件夹已改名：{os.path.basename(target)}")

    def _relative_project_parts(self) -> list[str]:
        """工程文件相对工程文件夹的路径（``config/project.json`` 或 ``project.json``）。"""
        if not self.paths.project_file or not self.paths.root:
            return [project_store.CONFIG_DIR, project_store.PROJECT_NAME]
        relative = os.path.relpath(self.paths.project_file, self.paths.root)
        return relative.split(os.sep)

    def _refresh_appearance(self) -> None:
        """外观变了：重套样式表并**整页重造**（页面里不少颜色是构造时写进内联样式的）。"""
        self.setStyleSheet(theme.STYLESHEET)
        self._style_shell()
        self._recreate_pages()
        self._refresh_mini_scope_styles()
        self._rebuild_keypad_dock()

    def _on_system_scheme_changed(self) -> None:
        """系统切了深色/浅色：跟着换配色（只有开着「跟随系统」才会真换）。"""
        if not getattr(self, "_appearance_ready", False):
            return
        self._refresh_appearance()
        self._log_status(f"系统配色变了，已切到「{theme.appearance().palette.name}」")

    def apply_settings(self, dialog) -> None:
        """把设置对话框的结果应用到正在运行的程序。

        与弹出动作分开，便于测试与脚本化调用（``exec()`` 会阻塞）。
        """
        before_storage = self.project.storage.to_dict()

        # 对话框在副本上改，确定后把结果拷回原对象 ——
        # 保持对象身份不变，其他页面（示波器等）持有的引用才知道设置变了。
        history_auto_before = bool(getattr(self.settings, "params_history_auto", True))
        scope_defaults = (self.settings.scope_timebase_s, self.settings.scope_show_all_points)
        for name, value in dialog.settings.to_dict().items():
            setattr(self.settings, name, value)

        try:
            app_settings.save_settings(self.settings, self.base_dir)
        except OSError as exc:
            QMessageBox.warning(self, "设置未保存", f"写入设置文件失败：{exc}")
        if self.engine is not None:
            self.engine.reconnect_interval_s = self.settings.reconnect_interval_s
            self.engine.write_timeout_s = self.settings.write_timeout_s
        self._sync_purge_timer()
        if scope_defaults != (self.settings.scope_timebase_s, self.settings.scope_show_all_points):
            self.scope_page.set_preferences(self.settings)

        # 面板里可能移除了持续发送配置，正在发的那条要跟着停
        if self.engine is not None:
            configured = {p.pid for p in self.project.periodic_writes}
            for task in self.engine.periodic_tasks():
                if task.pid not in configured:
                    self.engine.clear_periodic(task.pid)

        storage_changed = self.project.storage.to_dict() != before_storage
        if storage_changed:
            try:
                self.paths = project_store.resolve(
                    self.project, self.paths.project_file, origin_iprj=self.paths.origin_iprj
                )
            except Exception as exc:
                QMessageBox.warning(self, "路径未生效", f"重新解析存放路径失败：{exc}")
            else:
                self.stop_engine()
                self._detach_storage()
                self._attach_storage()
                self._attach_engine()
                self.status_path.setText(self.paths.summary())

        self._dirty = True
        self._rebuild_pages(rebuild_scope=False)
        if self.nav.currentRow() == 0:
            self._show_home()
        self._update_title()
        # 刚打开「自动留底」：把内存里已有的历史整份写进工程文件夹
        if self.settings.params_history_auto and not history_auto_before:
            self.flush_param_history()
        # 窗口模式（全屏）也按设置来：勾上就进全屏、取消就出来
        self.set_fullscreen(bool(self.settings.fullscreen))
        self._log_status(
            f"设置已更新"
            + ("（存放路径已切换，需要保存工程生效）" if storage_changed else "")
        )

    def _swap_project(self, project: Project, paths: project_store.ProjectPaths) -> None:
        self.stop_engine()
        self._close_point_watches()
        self.project = project
        self.paths = paths
        self._detach_storage()
        self._attach_storage()
        self._attach_engine()
        self._rebuild_pages()
        # 工具页里拿着的是旧工程对象，换工程后重建一份（新工程的点位才对得上）
        self._rebuild_embedded_tools()
        # 按键面板同理：旧工程的点位在新工程里可能根本不存在
        self._rebuild_keypad_dock()
        self._dirty = False
        self.nav.setCurrentRow(0)
        self._show_home()
        self.action_start.setEnabled(True)
        self.action_stop.setEnabled(False)
        self.mode_label.setText("未运行")
        self._style_mode_label()
        self._update_title()
        self.status_path.setText(self.paths.summary())
        self._remember_project_path()
        # 换工程：历史跟着工程走，读新工程留底的那一份
        self._load_param_history()

    def _update_title(self) -> None:
        self.project_name.setText(self.project.name)
        if self.paths.project_file:
            self.project_name.setToolTip(f"{self.project.name}\n{self.paths.summary()}")
        self.project_state.setText("未保存" if self._dirty or not self.paths.project_file else "当前工程")
        self._set_flag(self.project_state, "dirty", self._dirty)
        name = os.path.basename(self.paths.project_file) if self.paths.project_file else "未保存"
        origin = (
            f" ← {os.path.basename(self.paths.origin_iprj)}" if self.paths.origin_iprj else ""
        )
        dirty = " *" if self._dirty else ""
        self.setWindowTitle(
            f"{APP_NAME} — {self.project.name}  [{name}{origin}]{dirty}"
        )
        if self.paths.project_file:
            self.status_path.setText(self.paths.summary())

    @staticmethod
    def _set_flag(widget: QWidget, name: str, value: bool) -> None:
        """仅在状态变化时重新应用受动态属性影响的样式。"""
        if bool(widget.property(name)) != value:
            widget.setProperty(name, value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    def _project_open_path(self) -> str:
        return os.path.abspath(self.paths.origin_iprj or self.paths.project_file) if (
            self.paths.origin_iprj or self.paths.project_file
        ) else ""

    def _remember_project_path(self) -> None:
        path = self._project_open_path()
        if not path:
            return
        recent = [item for item in self.settings.recent_projects
                  if os.path.normcase(item) != os.path.normcase(path)]
        self.settings.recent_projects = [path, *recent][:8]
        self.settings.last_project = path
        self._save_settings_quietly()

    def _refresh_recent_projects_menu(self) -> None:
        if not hasattr(self, "recent_menu"):
            return
        self.recent_menu.clear()
        existing = [path for path in self.settings.recent_projects if os.path.exists(path)]
        self.settings.recent_projects = existing
        if not existing:
            action = self.recent_menu.addAction("（暂无最近打开的工程）")
            action.setEnabled(False)
        else:
            for path in existing:
                # 目录工程的文件名通常都叫 project.json，用实际工程目录名区分。
                title = os.path.basename(path)
                if title.lower() == project_store.PROJECT_NAME:
                    root, _, _ = project_store.layout_of(path)
                    title = os.path.basename(root)
                action = self.recent_menu.addAction((title or path).replace("&", "&&"))
                action.setToolTip(path)
                action.setStatusTip(path)
                action.triggered.connect(
                    lambda _checked=False, target=path: self._request_open_project(target)
                )
            self.recent_menu.addSeparator()
            clear = self.recent_menu.addAction("清除最近记录")
            clear.triggered.connect(self._clear_recent_projects)

    def _clear_recent_projects(self) -> None:
        self.settings.recent_projects = []
        self.settings.last_project = ""
        self._save_settings_quietly()
        self._refresh_recent_projects_menu()

    def open_project(self) -> None:
        # 起始目录给工程仓库，省得每次从"上次去过的地方"开始翻
        start = self.workdir if os.path.isdir(self.workdir) else ""
        path, _ = QFileDialog.getOpenFileName(self, "打开工程", start, IPRJ_FILTER)
        if not path:
            return
        self._request_open_project(path)

    def _request_open_project(self, path: str) -> None:
        if self._confirm_project_change("切换工程"):
            self._open_project_path(path)

    def _confirm_project_change(self, operation: str) -> bool:
        """退出、切换或新建工程前，共用一次确认。保存取消或失败时保留现场。"""
        if not self._dirty:
            return True
        answer = QMessageBox.question(
            self,
            f"{operation}前保存？",
            f"工程「{self.project.name}」有未保存的改动。\n\n要保存后再{operation}吗？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            self.save_project()
            return not self._dirty
        return answer == QMessageBox.Discard

    def _open_project_path(self, path: str) -> None:
        try:
            project, paths = project_store.open_project(
                path, workdir=self.workdir, upgrade=True
            )
        except Exception as exc:
            QMessageBox.critical(self, "打开失败", str(exc))
            return
        self._swap_project(project, paths)
        self._remember_project_path()
        self._log_status(f"已打开 {os.path.basename(path)}")
        if paths.organized:
            self._log_status(f"工程位置：{paths.root}（配置 / 数据 / 报表 已分开存放）")

    # -------------------------------------------------- 保存（细分：参数 / 整个工程）

    def save_project(self) -> None:
        """保存整个工程到当前位置（用工程当前的格式，不弹格式选择）。"""
        if not self.paths.project_file:
            self.save_project_as()
            return
        self.devices_page.apply_form()
        export_csv = True
        if project_store.csv_has_external_edits(self.project, self.paths):
            choice = QMessageBox.question(
                self,
                "参数表已被外部修改",
                f"磁盘上的参数表与当前工程不一致（可能你用 Excel 改过但还没导入）：\n"
                f"{self.paths.csv_file}\n\n"
                "「是」= 用当前工程覆盖它（Excel 里的改动会丢失）\n"
                "「否」= 保留磁盘上的表不动，稍后用「导入参数表」把改动读进来",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            export_csv = choice == QMessageBox.Yes

        try:
            result = project_store.save_project(self.project, self.paths, export_csv=export_csv)
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return

        self._dirty = False
        self._update_title()
        detail = "、".join(os.path.basename(f) for f in result.files)
        if result.iprj:
            detail += f"、{os.path.basename(result.iprj)}"
        if not export_csv:
            detail += "（参数表未覆盖，保留磁盘版本）"
        self._log_status(f"已保存工程：{detail}")

    def save_project_as(self) -> None:
        """把**整个工程**另存为指定格式。

        格式来自 :mod:`icomm.core.writers` 的注册表，所以以后新增格式
        （数据库工程、纯 JSON 包、云端……）只要注册一个类，这个对话框自动就有。
        """
        self.devices_page.apply_form()
        dialog = SaveAsDialog(
            "保存整个工程",
            writers.project_writers(),
            # 工程目录的默认名用英文（磁盘目录一律 ASCII），单文件包无所谓
            default_name=self.project.folder_name or project_store.project_folder_name(self.project),
            parent=self,
        )
        fit_to_available_screen(dialog)
        if dialog.exec() != SaveAsDialog.Accepted:
            return
        writer = dialog.selected_writer()
        target = dialog.target_path()
        if not target:
            return

        if writer.single_file:
            if not target.lower().endswith(writer.suffix.lower()):
                target += writer.suffix
            try:
                packed = writers.IprjWriter().write(self.project, self.paths, target)
            except Exception as exc:
                QMessageBox.critical(self, "保存失败", str(exc))
                return
            # 后续保存继续回写这个包
            working = project_store.create_in_workdir(self.project, self.workdir)
            working.origin_iprj = os.path.abspath(packed)
            self.paths = working
            self._attach_storage()
            self._dirty = False
            self._update_title()
            self._log_status(f"已保存工程包：{os.path.basename(packed)}")
            return

        try:
            paths = project_store.save_project_to_dir(
                self.project, target, db_source=self.paths.db_file
            )
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return
        self.paths = paths
        self._attach_storage()
        self._dirty = False
        self._update_title()
        self._log_status(f"已保存工程目录：{paths.root}")

    def save_parameters_as(self) -> None:
        """只把**参数设置**（点位定义）存成文件，格式可选。

        与「保存整个工程」分开：现场常要把参数表单独交给同事或存档，
        不想连历史库一起给。
        """
        self.devices_page.apply_form()
        dialog = SaveAsDialog(
            "保存参数设置",
            writers.parameter_writers(),
            default_name=f"{self.project.name}-参数表",
            parent=self,
            part="参数表",
        )
        fit_to_available_screen(dialog)
        if dialog.exec() != SaveAsDialog.Accepted:
            return
        writer = dialog.selected_writer()
        target = dialog.target_path()
        if not target:
            return
        if not target.lower().endswith(writer.suffix.lower()):
            target += writer.suffix

        try:
            count = writer.write(self.project, target)
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return

        note = (
            "可继续用「导入参数表」读回来。" if writer.supports_read() else "该格式只用于导出。"
        )
        self._log_status(f"已保存参数表（{writer.label}）：{count} 个点位 -> {target}")
        QMessageBox.information(
            self,
            "保存完成",
            f"已按「{writer.label}」保存 {count} 个点位到：\n{target}\n\n{note}",
        )

    # -------------------------------------------------- 参数下发历史（文件菜单）

    @property
    def param_history_path(self) -> str:
        """下发历史的自动留底文件：跟着工程走（``<工程>/data/params_history.jsonl``）。"""
        root = self.paths.data_dir or self.base_dir
        return os.path.join(root, param_book.HISTORY_FILE_NAME)

    def _load_param_history(self) -> int:
        """把工程文件夹里留的下发历史读回内存；返回读了几条。"""
        self.param_recorder.clear()
        if not bool(getattr(self.settings, "params_history_auto", True)):
            return 0
        path = self.param_history_path
        if not os.path.isfile(path):
            return 0
        try:
            events = param_book.load_history(path)
        except (ValueError, OSError) as exc:
            self._log_status(f"下发历史没能读回来：{exc}")
            return 0
        count = self.param_recorder.restore(events)
        if count:
            self._log_status(f"已读回 {count} 条下发历史（{os.path.basename(path)}）")
        return count

    def _append_param_history(self, event: "param_book.ParamEvent") -> None:
        """把刚下发的一条追加到工程文件夹的流水里（失败只提示一次）。"""
        try:
            param_book.append_history(self.param_history_path, [event])
        except OSError as exc:
            if not self._param_history_write_failed:
                self._param_history_write_failed = True
                self.notify(
                    "warning",
                    "下发历史没存上",
                    f"{exc}\n历史还在内存里，导出表格不受影响。",
                )
            return
        self._param_history_write_failed = False

    def flush_param_history(self) -> int:
        """把内存里的历史整份写进工程文件夹（刚打开自动留底时用）。返回条数。"""
        events = list(reversed(self.param_recorder.events()))
        if not events:
            return 0
        try:
            param_book.save_history(self.param_history_path, events)
        except (OSError, ValueError) as exc:
            self.notify("warning", "下发历史没存上", str(exc))
            return 0
        self._param_history_write_failed = False
        self._log_status(f"下发历史已存到：{self.param_history_path}")
        return len(events)

    def save_param_history(self) -> str:
        """「文件 → 保存为… → 保存参数下发历史…」：把下发历史导出成表格。"""
        saved = param_record.export_history_dialog(
            self, self.tool_context(), self.param_recorder
        )
        if saved:
            self._log_status(f"参数下发历史已导出：{saved}")
        return saved

    def param_history_devices(self) -> list[str]:
        """能下发参数的设备（有可写设定项的）。"""
        return [
            device.name
            for device in self.project.devices
            if any(param_book.is_setting(point) for point in device.points)
        ]

    def choose_param_device(self) -> str:
        """挑一台要下发参数的设备（只有一个就直接用它）。"""
        names = self.param_history_devices()
        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        current = self._current_device_name()
        index = names.index(current) if current in names else 0
        name, accepted = QInputDialog.getItem(
            self,
            "导入参数下发历史",
            "按每个参数的最后一次值下发到哪台设备：",
            names,
            index,
            False,
        )
        return name if accepted and name else ""

    def _current_device_name(self) -> str:
        """当前停在哪个设备（详情页上选中的那台），没有就空。"""
        page = getattr(self, "device_detail_page", None)
        value = getattr(page, "device_name", "") if page is not None else ""
        name = value() if callable(value) else value
        return str(name) if name else ""

    def import_param_history(self) -> "param_record.HistoryImportResult":
        """「文件 → 保存为… → 导入参数下发历史…」：按最后一次下发。"""
        name = self.choose_param_device()
        if not name:
            self.notify("warning", "没有可下发参数的设备", "先在这个工程里加一台设备。")
            return param_record.HistoryImportResult(message="没有可下发参数的设备")
        result = param_record.import_history_dialog(
            self, self.tool_context(), self.param_recorder, name
        )
        if result.message:
            self._log_status(result.message.splitlines()[0])
        return result

    def _new_from(self, project: Project, title: str) -> None:
        if not self._confirm_project_change("新建工程"):
            return
        paths = project_store.create_in_workdir(project, self.workdir)
        self._swap_project(project, paths)
        self._log_status(f"已新建工程：{title}（位于 {paths.root}）")

    def new_blank_project(self) -> None:
        self._new_from(project_io.blank_project(), "空白工程")

    def new_single_device_project(self) -> None:
        self._new_from(project_io.single_device_project(), "单设备调试")

    def load_sample(self, name: str) -> None:
        builder = project_io.BUILTIN_SAMPLES.get(name)
        if builder is None:
            return
        self._new_from(builder(), f"示例 - {name}")

    # -------------------------------------------------- 参数表

    def export_csv(self) -> None:
        """导出当前点表：CSV 或 Excel（对话框里选）。"""
        default = self.output_path(
            "tables", f"parameters_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        )
        path, chosen = QFileDialog.getSaveFileName(
            self, "导出参数表", default, sheetio.write_filter()
        )
        if not path:
            return
        path = sheetio.ensure_suffix(path, chosen)
        try:
            count = csv_table.export_table(self.project, path)
        except (OSError, sheetio.SheetError) as exc:
            QMessageBox.critical(self, "导出失败", f"参数表写入失败：\n{exc}")
            return
        self._log_status(f"已导出 {count} 个点位到：{path}")

    def import_parameters(self) -> None:
        """导入参数表，格式按扩展名识别。"""
        self.devices_page.apply_form()
        default = self.paths.csv_file or ""
        path, _ = QFileDialog.getOpenFileName(
            self, "导入参数表", default, writers.parameter_file_filter()
        )
        if not path:
            return
        self._import_parameters_from(path)

    def _import_parameters_from(self, path: str) -> None:
        """按扩展名选写入器读参数表。

        格式不支持的（比如只有导出实现的 TXT）要明确告诉用户，
        不能默默什么都不做。
        """
        writer = writers.parameter_writer_for(path)
        if writer is None:
            QMessageBox.warning(
                self,
                "认不出格式",
                f"认不出这个文件的格式：\n{path}\n\n"
                f"支持：{'、'.join(w.suffix for w in writers.parameter_writers())}",
            )
            return

        mode_label = self._ask_import_mode(os.path.basename(path))
        if mode_label is None:
            return
        mode = "replace" if mode_label == "replace" else "merge"

        try:
            report = writer.read(self.project, path, mode=mode)
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"读取参数表出错：\n{exc}")
            return
        if report is None:
            QMessageBox.warning(
                self,
                "该格式不支持导入",
                f"「{writer.label}」目前只支持导出，不能作为导入来源。\n\n"
                "要改用 CSV 或 JSON 格式保存才能导回。",
            )
            return

        self._report_import(report, path)

    def _ask_import_mode(self, filename: str) -> str | None:
        box = QMessageBox(self)
        box.setWindowTitle("导入参数表")
        box.setText(f"要如何把「{filename}」里的点位并入当前工程？")
        box.setInformativeText(
            "更新/新增：保留表里没有的点位（推荐，适合增补）\n"
            "清空重建：先删掉当前全部点位再按表重建（适合整表替换）"
        )
        merge = box.addButton("更新 / 新增", QMessageBox.AcceptRole)
        replace = box.addButton("清空重建", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        fit_to_available_screen(box)
        box.exec()
        clicked = box.clickedButton()
        if clicked is merge:
            return "merge"
        if clicked is replace:
            return "replace"
        return None

    def _report_import(self, report, path: str) -> None:
        """把导入结果（含逐行问题）汇报给用户。"""
        if report.points_added or report.points_updated:
            self._on_project_edited()
            self._log_status(f"已导入参数表：{report.summary()}")

        lines = [report.summary(), ""]
        for issue in report.issues[:40]:
            lines.append(issue.text())
        if len(report.issues) > 40:
            lines.append(f"……还有 {len(report.issues) - 40} 条")
        text = "\n".join(lines)
        if report.ok:
            QMessageBox.information(self, "导入完成", text)
        else:
            QMessageBox.warning(self, "导入有问题", text)

    def import_csv(self) -> None:
        """保留旧入口（老信号连接），实际按扩展名走通用导入。"""
        self.import_parameters()

    def generate_csv_template(self) -> None:
        """导出一份带示例行的模板（CSV / Excel 都行），方便现场照葫芦画瓢。"""
        default = self.output_path(
            "tables", f"参数表模板_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        )
        path, chosen = QFileDialog.getSaveFileName(
            self, "导出参数表模板", default, sheetio.write_filter()
        )
        if not path:
            return
        path = sheetio.ensure_suffix(path, chosen)
        sample = project_io.sst_project()
        try:
            csv_table.export_table(sample, path)
        except Exception as exc:
            QMessageBox.critical(self, "生成失败", str(exc))
            return
        QMessageBox.information(
            self,
            "模板已生成",
            f"已按 SST 示例工程生成模板（{len(sample.all_point_ids())} 行示例点位）：\n{path}\n\n"
            "三相电压这类成组点位就是一行一相，各自写自己的地址与类型；\n"
            "「元素个数」大于 1 即为数组/块点位（录波用）；\n"
            "报警限值留空表示不启用该限值。",
        )

    # -------------------------------------------------- 内置仿真器

    def _simulator_warning(self, title: str, message: str) -> None:
        if self._defer_startup_windows:
            self._pending_simulator_warning = (title, message)
        else:
            QMessageBox.warning(self, title, message)

    def _toggle_simulator(self, checked: bool) -> None:
        if not checked:
            running = any(sim is not None for sim in (
                self._simulator, self._can_sim, self._iec61850_sim, self._s7_sim
            ))
            if self._simulator is not None:
                self._simulator.stop()
                self._simulator = None
            self._stop_extra_simulators()
            if running:
                self._log_status("内置仿真器已停止")
            return

        channel = next(
            (c for c in self.project.channels if c.enabled and c.driver == "modbus" and c.link == "tcp"),
            None,
        )
        if channel is None:
            self._start_extra_simulators()
            if self._can_sim is None and self._iec61850_sim is None and self._s7_sim is None:
                self.action_sim.setChecked(False)
            return

        try:
            from tools.modbus_sim import ModbusTcpSimulator
        except ImportError as exc:
            self.action_sim.setChecked(False)
            self._simulator_warning("无法启动", f"找不到仿真器模块：{exc}")
            return

        port = int(channel.options.get("port", 5020))

        try:
            self._simulator = ModbusTcpSimulator("127.0.0.1", port, verbose=False)
            threading.Thread(
                target=self._simulator.serve_forever,
                kwargs={"freeze": False},
                name="vvphmi-sim",
                daemon=True,
            ).start()
        except OSError as exc:
            self._simulator = None
            self.action_sim.setChecked(False)
            self._simulator_warning("启动失败", f"端口 {port} 可能被占用：{exc}")
            return
        try:
            from icomm.core import samples as sample_pack

            units = "、".join(str(unit) for unit in sample_pack.SIM_UNIT_IDS)
        except Exception:  # 仿真器能起来最重要，列不列从站号无所谓
            units = "?"
        self._log_status(
            f"内置仿真器已启动，监听 127.0.0.1:{port}（从站号 {units}）"
        )
        self._start_extra_simulators()

    # -------------------------------------------------- CAN / 61850 / S7 仿真装置

    def _start_extra_simulators(self) -> None:
        """每个协议选第一个启用的仿真通道，禁止把仿真报文送到真实 CAN 接口。"""
        channels = {}
        for channel in self.project.channels:
            if not channel.enabled or channel.driver not in ("can", "iec61850", "s7"):
                continue
            if channel.driver == "can" and str(channel.options.get("backend", "")).strip().lower() != "virtual":
                continue
            channels.setdefault(channel.driver, channel)
        if not channels and self._simulator is None:
            self._log_status("未启动仿真器，请启用 Modbus TCP、CAN 虚拟总线、IEC 61850 或 S7 通道")
            return
        notes: list[str] = []

        if "can" in channels and self._can_sim is None:
            try:
                from tools.can_sim import CanSimulator

                options = channels["can"].options
                self._can_sim = CanSimulator(
                    interface="virtual",
                    channel=str(options.get("channel") or "vvp"),
                    bitrate=int(options.get("bitrate") or 500000),
                )
                self._can_sim.start()
                notes.append("CAN 虚拟总线")
            except Exception as exc:  # noqa: BLE001 - 仿真器起不来不该挡采集
                self._can_sim = None
                self._log_status(f"CAN 仿真器没起来：{exc}")

        if "iec61850" in channels and self._iec61850_sim is None:
            try:
                from tools.iec61850_sim import Iec61850Simulator

                options = channels["iec61850"].options
                port = int(options.get("port") or 0)
                # 真机端口一般是 102：仿真器不要去抢（Windows 上 102 还要管理员权限），
                # 换一个邻近的端口，用户把通道端口改成它就能看数据
                listen = port if port not in (102, 0) else 8102
                self._iec61850_sim = Iec61850Simulator(
                    host="127.0.0.1", port=listen, ied_name=str(options.get("ied_name") or "VVPSIM")
                )
                self._iec61850_sim.start()
                notes.append(f"IEC 61850 装置（{self._iec61850_sim.address}）")
            except Exception as exc:  # noqa: BLE001
                self._iec61850_sim = None
                self._log_status(f"61850 仿真器没起来：{exc}")

        if "s7" in channels and self._s7_sim is None:
            try:
                from tools.s7_sim import S7Simulator

                options = channels["s7"].options
                port = int(options.get("port") or 0)
                # 端口 102 是 S7 的正经端口，仿真器不要去抢真机的位置
                # （Windows 上低端口还可能要管理员权限），换一个高位端口，
                # 用户把通道端口改成它就能看数据
                listen = port if port not in (102, 0) else 10102
                self._s7_sim = S7Simulator(host="127.0.0.1", port=listen)
                self._s7_sim.start()
                notes.append(f"S7 仿真 PLC（{self._s7_sim.address}，机架 0 插槽 1）")
            except Exception as exc:  # noqa: BLE001
                self._s7_sim = None
                self._log_status(f"S7 仿真器没起来：{exc}")

        if notes:
            self._log_status("已启动仿真器：" + "、".join(notes))

    def _stop_extra_simulators(self) -> None:
        for name in ("_can_sim", "_iec61850_sim", "_s7_sim"):
            sim = getattr(self, name, None)
            if sim is not None:
                try:
                    sim.stop()
                except Exception:
                    pass
                setattr(self, name, None)

    # -------------------------------------------------- 状态刷新

    def _refresh_clock(self) -> None:
        """状态栏时钟（光标放上去有一次性的日期提示）。"""
        now = time.localtime()
        self.status_clock.setText(time.strftime("%H:%M:%S", now))
        self.status_clock.setToolTip(
            f"当前时间：{time.strftime('%Y-%m-%d %H:%M:%S', now)}"
            "　（菜单「工具 → 计时器与定时赋值」可掐表并定时给点位写值）"
        )

    def _refresh_status(self) -> None:
        if self.engine is None:
            return
        self._refresh_device_count()
        if self.storage is not None:
            try:
                stats = self.storage.stats()
            except Exception:
                stats = {}
            text = (
                f"归档 {stats.get('history', 0)}  ·  历史报警 {stats.get('alarms', 0)}"
                f"  ·  录波 {stats.get('waveforms', 0)}"
            )
            if self.storage.dropped:
                text += f" / 丢弃 {self.storage.dropped}"
            self.status_storage.setText(text)

    # -------------------------------------------------- 收尾

    def _about_dialog_args(self) -> dict:
        """三个「关于 / 标准 / 帮助」窗口共用同一组入参。"""
        return {
            "project_name": self.project.name,
            "library_root": self.paths.root,
            "base_dir": self.base_dir,
            "parent": self,
        }

    def _exec_about_dialog(self, dialog_class) -> None:
        from .dialogs.sizing import fit_to_available_screen

        dialog = dialog_class(**self._about_dialog_args())
        fit_to_available_screen(dialog)
        dialog.exec()

    def _show_about(self) -> None:
        from .dialogs.about import AboutDialog

        self._exec_about_dialog(AboutDialog)

    def _show_standards(self) -> None:
        from .dialogs.about import StandardsDialog

        self._exec_about_dialog(StandardsDialog)

    def _show_manual(self) -> None:
        from .dialogs.about import ManualDialog

        self._exec_about_dialog(ManualDialog)

    def closeEvent(self, event) -> None:  # noqa: item2
        # 不要让下面 finally 中的默认关闭处理重新接受已取消的事件。
        if self.settings.confirm_on_exit and not self._confirm_project_change("退出"):
            event.ignore()
            return
        try:
            self.agent.stop()
            self.scope_page.external_scope.shutdown()
            self._close_point_watches()
            # 浮动控制面板要先关掉：Qt.Tool 窗口会让进程一直不退出
            control_panel.close_all()
            # 电能账本先存一次：退出前最后一秒的电量不该丢
            self.energy.save(force=True)
            self.energy.stop()
            if self.engine is not None:
                self.engine.stop()
            if self._simulator is not None:
                self._simulator.stop()
            self._stop_extra_simulators()
            try:
                self._remember_window_geometry()
                app_settings.save_settings(self.settings, self.base_dir)
            except OSError:
                pass
            self._detach_storage()
        finally:
            super().closeEvent(event)
