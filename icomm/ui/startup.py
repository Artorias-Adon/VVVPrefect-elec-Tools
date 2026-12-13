"""启动编排。工程和驱动依赖在后台准备，所有窗口都由 GUI 线程创建。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from .. import APP_SHORT
from ..core.models import Project
from ..core.settings import AppSettings

if TYPE_CHECKING:
    from ..core.project_store import ProjectPaths


def _load_dependency(driver: str, transport: str) -> None:
    """采用固定导入路径。工程中的驱动名、后端名都不能成为可执行模块路径。"""
    if driver == "modbus":
        from pymodbus.client import ModbusSerialClient, ModbusTcpClient  # noqa: F401

        if transport == "rtu":
            from serial import Serial  # noqa: F401
        elif transport == "rtu_over_tcp":
            from ..core.drivers.modbus import _rtu_framer

            if _rtu_framer() is None:
                raise ImportError("缺少 RTU 帧解析器")
    elif driver == "can":
        from can import Bus, Message  # noqa: F401

        # 只导入纯软件后端。厂商硬件库仍由采集线程在打开总线时装载。
        if transport == "slcan":
            from serial import Serial  # noqa: F401
            import can.interfaces.slcan  # noqa: F401
        elif transport == "virtual":
            import can.interfaces.virtual  # noqa: F401
    elif driver == "iec61850":
        from iec61850 import FC, IedConnection  # noqa: F401
    elif driver == "s7":
        from snap7 import Client  # noqa: F401


def preload_project_drivers(project: Project) -> str:
    """按采集引擎相同的启用条件预热依赖，绝不实例化驱动、打开设备或加载插件。"""
    active = {device.channel for device in project.devices if device.enabled}
    targets = set()
    for channel in project.channels:
        if not channel.enabled or channel.name not in active:
            continue
        if channel.driver not in ("modbus", "can", "iec61850", "s7"):
            continue
        transport = str(channel.link)
        if channel.driver == "can":
            transport = str((channel.options or {}).get("backend") or "slcan").strip().lower()
        targets.add((channel.driver, transport))
    messages = []
    for driver, transport in sorted(targets):
        label = f"{driver} / {transport}"
        try:
            _load_dependency(driver, transport)
        except Exception as exc:
            messages.append(f"{label} 依赖不可用（{exc}）")
        else:
            messages.append(f"{label} 依赖已加载")
    return "驱动预加载：" + ("，".join(messages) or "没有需要预加载的内置驱动")


@dataclass
class _Prepared:
    project: Project
    paths: ProjectPaths
    workdir: str
    reason: str
    created: bool
    driver_report: str = ""


class _ProjectLoader(QThread):
    stage = Signal(str)

    def __init__(self, args, base: str, settings: AppSettings, load_project):
        super().__init__()
        self.setObjectName("vvphmi-startup")
        self.args = args
        self.base = base
        self.settings = settings
        self.load_project = load_project
        self.result: _Prepared | None = None
        self.error = ""

    def run(self) -> None:
        try:
            # CSV 校验依赖内置协议注册表，这条导入链也放在后台。
            from ..core import project_store

            args, settings = self.args, self.settings
            preferred = args.project_home or args.workdir or settings.project_home
            workdir, reason = project_store.discover_project_home(self.base, preferred)
            self.stage.emit("正在载入工程")
            project, paths, created = self.load_project(args, workdir, settings)
            if args.db:
                project.storage.db_in_project = False
                project.storage.db_path = os.path.abspath(args.db)
                paths = project_store.resolve(project, paths.project_file, origin_iprj=paths.origin_iprj)
            prepared = _Prepared(project, paths, workdir, reason, created)
            if settings.preload_project_drivers:
                self.stage.emit("正在预加载工程驱动")
                prepared.driver_report = preload_project_drivers(project)
            self.stage.emit("正在加载界面模块")
            # 此处只导入类定义和内置工具注册表，不创建任何窗口或控件。
            from . import main_window  # noqa: F401

            self.result = prepared
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class StartupRuntime(QObject):
    """工程就绪和播放结束分别通知。跳过仅撤销播放等待，不打断工程写入。"""

    def __init__(self, app: QApplication, args, base: str, settings: AppSettings, load_project):
        super().__init__()
        self.app = app
        self.loader = _ProjectLoader(args, base, settings, load_project)
        self.loader.finished.connect(self._loaded)
        self.app.aboutToQuit.connect(self._shutdown)
        self.intro = QTimer(self)
        self.intro.setTimerType(Qt.PreciseTimer)
        self.intro.setSingleShot(True)
        self.intro.timeout.connect(self._enter_if_ready)
        self.splash = None
        self.window = None
        self._ready = False
        self._quitting = False
        self._splash_error = ""
        self.agent = None

    def start(self) -> None:
        # 先占用实例名，冲突时不得载入工程、保存偏好或启动网络任务。
        args = self.loader.args
        if getattr(args, "agent", None) or getattr(args, "agent_name", "default") != "default":
            from .agent import WindowAgent

            self.agent = WindowAgent(getattr(args, "agent_name", "default"))
            self.agent.set_mode(getattr(args, "agent", None) or "off")
        settings = self.loader.settings
        if settings.startup_animation == "always" or (
            settings.startup_animation == "first" and not settings.startup_animation_seen
        ):
            try:
                from .startup_splash import StartupSplash

                self.splash = StartupSplash(style=settings.startup_animation_style)
                self.splash.set_stage("正在准备工程仓库")
                self.loader.stage.connect(self.splash.set_stage)
                self.splash.skipped.connect(self._skip)
                self.splash.show()
                self.intro.start(2200)
            except (ImportError, RuntimeError, OSError) as exc:
                # 可选动画不可用时照常启动，不消耗仅首次播放的记录。
                if self.splash is not None:
                    self.splash.close()
                    self.splash = None
                self._splash_error = str(exc) or type(exc).__name__
        self.loader.start()

    def _skip(self) -> None:
        self.intro.stop()
        self._enter_if_ready()

    def _shutdown(self) -> None:
        self._quitting = True
        if self.agent is not None:
            self.agent.stop()
        self.intro.stop()
        self.loader.wait()
        # 显示前退出时，Qt 不会主动给隐藏的主窗口发送关闭事件。
        if self._ready:
            self._ready = False
            self.window.close()

    def _loaded(self) -> None:
        if self._quitting:
            return
        if self.loader.result is None:
            self._failed("工程载入失败", self.loader.error)
            return
        if self.splash is not None:
            self.splash.set_stage("正在准备工作界面")
        try:
            self._initialize_window()
        except Exception as exc:
            self._failed("启动失败", str(exc) or type(exc).__name__)
            return
        finally:
            # 切换工程后不能因启动器仍引用初始工程而使它常驻内存。
            self.loader.result = None
        self._ready = True
        if self.splash is not None:
            self.splash.set_stage("工程已就绪")
        self._enter_if_ready()

    def _failed(self, title: str, message: str) -> None:
        self.intro.stop()
        if self.agent is not None:
            self.agent.stop()
        if self.splash is not None:
            self.splash.close()
        if self.window is not None:
            self.window.close()
        QMessageBox.critical(None, title, message)
        self.app.exit(1)

    def _enter_if_ready(self) -> None:
        if self._quitting or not self._ready or self.intro.isActive():
            return
        self._ready = False
        try:
            if self.splash is not None:
                self.splash.close()
            self.window.restore_startup_windows()
            self.window.show()
            self._remember_startup()
        except Exception as exc:
            self._failed("启动失败", str(exc) or type(exc).__name__)
        finally:
            if self.splash is not None:
                self.splash.deleteLater()
                self.splash = None

    def _initialize_window(self) -> None:
        from .main_window import MainWindow

        data = self.loader.result
        self.window = window = MainWindow(data.project, data.paths, workdir=data.workdir,
                                          base_dir=self.loader.base, defer_startup_windows=True,
                                          agent=self.agent)
        print(f"[{APP_SHORT}] 工程仓库：{data.workdir}（{data.reason}）")
        if data.created:
            window._log_status(f"已生成示例工程「{data.project.name}」，可直接点「启动采集」")
        if data.driver_report:
            window._log_status(data.driver_report)
        if self._splash_error:
            window._log_status(f"启动动画未显示：{self._splash_error}")

        # 网络任务先启动，动画计时只限制窗口显示，不等待设备回应。
        settings = window.settings
        if settings.auto_identify_scope:
            window.scope_page.external_scope.identify_at_startup(
                settings.startup_scope_host, settings.startup_scope_port,
            )
        if self.loader.args.sim or settings.auto_start_simulator:
            window.action_sim.setChecked(True)
        if self.loader.args.sim or settings.auto_start_engine:
            window.start_engine()

    def _remember_startup(self) -> None:
        # MainWindow 已更新最近工程等偏好，只在它持有的最新设置上落盘。
        window = self.window
        settings = window.settings
        # 记录首次成功进入。关闭或每次播放也算首次，只有仅首次动画加载失败才留待重试。
        retry_intro = self.loader.settings.startup_animation == "first" and bool(self._splash_error)
        remember_first = not settings.startup_animation_seen and not retry_intro
        if remember_first or not settings.project_home:
            if remember_first:
                settings.startup_animation_seen = True
            if not settings.project_home:
                settings.project_home = window.workdir
            window._save_settings_quietly()
