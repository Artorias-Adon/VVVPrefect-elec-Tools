"""当前主窗口的本机 Agent。仅本次运行开放，接口与脚本服务共享工程和点表。"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from itertools import islice

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QApplication, QMessageBox

from ..api.agent_methods import CONTROL_METHODS, READ_METHODS
from ..api.envelope import (
    BAD_REQUEST, DENIED, INTERNAL, NOT_READY, ApiError, ApiRequest, ApiResponse,
)
from ..api.registry import optional, required
from ..api.service import ApiService
from ..core.settings import save_settings
from . import theme

_PAGES = ("home", "dashboard", "scope", "trend", "alarms", "monitor", "devices", "report")
_MODES = {"off": "关闭", "read": "只读", "control": "控制"}
_PATH = re.compile(r"[A-Za-z]:[\\/]|\\\\|file://|(?<![\w:])/(?:[^\s/]+/)", re.I)


def _public(value):
    """外部响应不携带系统路径、驱动原始异常、协议路径或内部调用栈。"""
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items()
                if k not in ("error", "path", "traceback") and not _PATH.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [_public(item) for item in value]
    if isinstance(value, str) and _PATH.search(value):
        return "（已隐藏路径）"
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _check_pids(pids, maximum):
    if not 1 <= len(pids) <= maximum or not all(isinstance(p, str) and p.strip() for p in pids):
        raise ApiError(BAD_REQUEST, f"pids 需要 1 至 {maximum} 个非空点号")


def _available(window):
    return (window is not None and window.isVisible() and window.isEnabled()
            and QApplication.activeModalWidget() is None and QApplication.activePopupWidget() is None)


class WindowAgent(QObject):
    """启动时可先占用实例名，主窗口显示前只返回未就绪。"""

    def __init__(self, instance="default"):
        super().__init__()
        self.instance = instance
        self.mode = "off"
        self.window = None
        self.server = None
        self.service = None
        self.actions = {}
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self._finish_close)

    def attach(self, window):
        self.window = window
        self.setParent(window)
        if self.mode != "off":
            self.service = _WindowService(self)

    def install_menu(self, settings_menu):
        menu = settings_menu.addMenu("AI Agent")
        self.status = menu.addAction("")
        self.status.setEnabled(False)
        menu.addSeparator()
        group = QActionGroup(menu)
        for mode, label in _MODES.items():
            action = menu.addAction(label)
            action.setCheckable(True)
            group.addAction(action)
            action.triggered.connect(lambda checked=False, key=mode: self._choose(key))
            self.actions[mode] = action
        menu.addSeparator()
        menu.addAction("仅限本机当前用户，本次运行有效").setEnabled(False)
        menu.addAction("控制模式可启停采集，不能写点位").setEnabled(False)
        self._sync_menu()

    def _choose(self, mode):
        try:
            self.set_mode(mode)
        except (ValueError, RuntimeError, OSError) as exc:
            self._sync_menu()
            QMessageBox.warning(self.window, "AI Agent 启动失败", str(exc))
        else:
            self.window._log_status(f"AI Agent · {self.instance} · {_MODES[mode]}")

    def _sync_menu(self):
        if self.actions:
            self.actions[self.mode].setChecked(True)
            self.status.setText(f"实例 {self.instance} · {_MODES[self.mode]}")

    def set_mode(self, mode):
        if mode not in _MODES:
            raise ValueError("AI Agent 模式无效")
        if mode == self.mode:
            return
        if mode == "off":
            self.stop()
            return
        if self.server is None:
            from ..api.local_agent import LocalAgentServer

            server = LocalAgentServer(self.handle_dict, self)
            try:
                server.start(self.instance)
            except Exception:
                server.deleteLater()
                raise
            self.server = server
        self._close_timer.stop()
        self.mode = mode
        if self.window is not None:
            self.service = _WindowService(self)
        self._sync_menu()

    def stop(self):
        self._close_timer.stop()
        if self.server is not None:
            self.server.stop()
            self.server.deleteLater()
            self.server = None
        self.mode = "off"
        self.service = None
        self._sync_menu()

    def handle_dict(self, payload):
        request = None
        try:
            request = ApiRequest.from_dict(payload)
            if self.mode == "off":
                raise ApiError(DENIED, "AI Agent 未开启")
            if not _available(self.window) or self._close_timer.isActive():
                raise ApiError(NOT_READY, "主窗口尚未就绪、正在关闭或有弹窗")
            if request.method not in self.service.registry:
                raise ApiError(DENIED, "当前模式未开放该方法，请查看 api.describe")
            self.service.check_size(request)
            response = self.service.handle_dict(payload)
            if response["ok"]:
                response["result"] = _public(response["result"])
            elif response["error"]["code"] == INTERNAL:
                raise ApiError(INTERNAL, "操作失败，请检查主窗口状态")
            else:
                response["error"] = _public(response["error"])
            return response
        except ApiError as error:
            return ApiResponse.failure(request, error).to_dict()

    def _can_close(self):
        w = self.window
        return (self.mode == "control" and _available(w) and not w._dirty
                and not w.api_plant.running and not w.action_sim.isChecked()
                and all(sim is None for sim in (w._simulator, w._can_sim, w._iec61850_sim, w._s7_sim))
                and w.scope_page.external_scope._request is None
                and not any(x is not w and x.isVisible() for x in QApplication.topLevelWidgets()))

    def request_close(self):
        if not self._can_close():
            raise ApiError(NOT_READY, "请先保存工程、停止采集和仿真、等待仪器空闲并关闭其他窗口")
        # 返回后传输层才开始写入响应。让出事件循环，在真正关闭前再次核对状态。
        self._close_timer.start(150)
        return {"closing": True}

    def _finish_close(self):
        if self._can_close():
            self.window.close()


class _WindowService(ApiService):
    """只复制审核过的注册项。所有操作都从当前主窗口获取工程、引擎和页面。"""

    def __init__(self, agent):
        self.agent = agent
        self.window = w = agent.window
        super().__init__(w.api_plant, read_only=agent.mode == "read")
        for name in ("api.ping", "device.list", "point.list", "point.read", "point.snapshot",
                     "point.waveform", "storage.stats", "history.query", "alarm.list", "point.read_many"):
            spec = w.api.registry.get(name)
            if name == "history.query":
                params = tuple(replace(p, default=1000, doc="1 至 5000 条") if p.name == "limit"
                               else p for p in spec.params)
                spec = replace(spec, params=params, func=self._history, summary="查询历史曲线，最多 32 个点号")
            elif name == "alarm.list":
                spec = replace(spec, func=self._alarms, summary="查询报警记录，最多 500 条")
            elif name == "point.read_many":
                spec = replace(spec, func=self._read_many, summary="批量读取缓存，最多 256 个点号")
            self.registry.add(spec)
        self.add("api.describe", self.manifest, "当前模式允许的方法与参数")
        self.add("project.info", self._project_info, "当前工程名称、设备、通道和点位数量")
        self.add("engine.status", self._engine_status, "采集状态与在线设备数")
        self.add("ui.state", self._state, "当前页面、工程修改状态、配色和可导航页面")
        self.add("scope.status", self._scope, "示波器数据源、可见工程通道与时基")
        self.add("startup.get", self._startup, "启动选项，不含连接地址")
        if not self.read_only:
            self.add("engine.start", self._start, "按当前工程启动采集并连接设备", mutates=True)
            self.add("engine.stop", self._stop, "停止采集和持续发送", mutates=True)
            self.add("ui.navigate", self._navigate, "切换主页面",
                     (required("page", doc="页面名：" + ", ".join(_PAGES)),), mutates=True)
            self.add("ui.search", self._search, "打开运行监视并搜索点位",
                     (required("query", doc="最多 128 字，空字符串清除搜索"),), mutates=True)
            self.add("scope.add", self._add, "在示波器显示点位，会修改工程视图",
                     (required("pid", doc="设备名.点名"),), mutates=True)
            style = optional("style", "str", None, "aurora 或 pulse，省略沿用当前风格")
            self.add("startup.preview", self._preview, "仅预览动画", (style,), mutates=True)
            self.add("startup.animation", self._animation, "保存动画偏好，不更改启动任务",
                     (required("mode", doc="first、always 或 never"), style), mutates=True)
            self.add("app.close", agent.request_close, "仅在已保存、无弹窗、采集和仿真停止且仪器空闲时关闭",
                     mutates=True)
        allowed = READ_METHODS if self.read_only else READ_METHODS | CONTROL_METHODS
        if set(self.registry.names()) != allowed:
            raise RuntimeError("AI Agent 权限表与方法注册不一致")

    def manifest(self):
        return {**super().manifest(), "events": [], "mode": self.agent.mode, "instance": self.agent.instance}

    def _project_info(self):
        p = self.window.project
        return {"name": p.name, "devices": [d.name for d in p.devices],
                "channels": [c.name for c in p.channels], "points": len(p.all_point_ids()),
                "read_only": self.read_only}

    def check_size(self, request):
        """生成大块元数据和数组副本前限制主线程工作量，传输层另有字节上限。"""
        method, params = request.method, request.params
        if method == "point.list":
            device, writable = params.get("device"), params.get("writable")
            count = sum(1 for d, point in self.window.project.iter_points()
                        if (not device or d.name == device) and (writable is None or point.writable == writable))
            if count > 2048:
                raise ApiError(BAD_REQUEST, "点位清单最多 2048 项，请按设备筛选")
        engine = self.window.engine
        if engine is None or method not in ("point.read", "point.waveform", "point.snapshot", "point.read_many"):
            return
        if method == "point.snapshot":
            prefix = f"{params['device']}." if params.get("device") else ""
            tags = (tag for pid, tag in engine.tags.snapshot().items()
                    if pid.startswith(prefix) and (not params.get("only_good") or tag.good))
        else:
            pids = params.get("pids") if method == "point.read_many" else [params.get("pid")]
            if not isinstance(pids, list):
                raise ApiError(BAD_REQUEST, "pids 必须是点号列表")
            _check_pids(pids, 256)
            tags = (engine.tags.get(pid) for pid in pids)
        samples = 0
        for index, tag in enumerate(tags):
            value = tag.value
            samples += len(value) if isinstance(value, (list, tuple)) else 1
            if index >= 2048 or samples > 65536:
                raise ApiError(BAD_REQUEST, "一次最多读取 2048 个点位、65536 个采样值，请缩小查询范围")

    def _engine_status(self):
        return {**self.plant.engine_status(), "read_only": self.read_only}

    def _history(self, pids, start, end, limit):
        _check_pids(pids, 32)
        if not 1 <= limit <= 5000:
            raise ApiError(BAD_REQUEST, "历史查询 limit 必须在 1 到 5000 之间")
        return self.plant.history(pids, start, end, limit)

    def _alarms(self, limit, only_active):
        if not 1 <= limit <= 500:
            raise ApiError(BAD_REQUEST, "报警查询 limit 必须在 1 到 500 之间")
        return self.plant.alarms(limit, only_active)

    def _read_many(self, pids, only_good):
        _check_pids(pids, 256)
        if self.window.engine is None:
            raise ApiError(NOT_READY, "采集引擎未就绪")
        snapshot = self.window.engine.tags.snapshot()
        return {pid: snapshot[pid].value for pid in pids
                if pid in snapshot and (not only_good or snapshot[pid].good)}

    def _state(self):
        w = self.window
        index = w.stack.currentIndex()
        page = _PAGES[index] if 0 <= index < len(_PAGES) else "tool"
        if w.stack.currentWidget() is w.device_detail_page:
            page = "home" if w.nav.currentRow() == 0 else "device_detail"
        return {"page": page, "pages": list(_PAGES), "dirty": w._dirty, "theme": theme.appearance().palette.name,
                "mode": self.agent.mode, "instance": self.agent.instance, "engine_running": self.plant.running}

    def _scope(self):
        scope = self.window.scope_page
        return {"source": scope.source_combo.currentData(), "timebase": scope.timebase_combo.currentData(),
                "channels": [pid for pid, channel in scope._channels.items() if channel.visible],
                "view_mode": scope.view_mode.currentData(), "legend": scope.legend.isChecked()}

    def _startup(self):
        s = self.window.settings
        return {name: getattr(s, name) for name in (
            "startup_animation", "startup_animation_style", "startup_animation_seen",
            "preload_project_drivers", "auto_start_simulator", "auto_start_engine", "auto_identify_scope",
        )}

    def _start(self):
        self.window.start_engine()
        return self._engine_status()

    def _stop(self):
        self.window.stop_engine()
        return self._engine_status()

    def _navigate(self, page):
        from .main_window import NAV_ITEMS

        if page in NAV_ITEMS:
            page = _PAGES[NAV_ITEMS.index(page)]
        if page not in _PAGES:
            raise ApiError(BAD_REQUEST, "未知页面，请通过 ui.state 查看 pages")
        w = self.window
        row = _PAGES.index(page)
        if row == w.nav.currentRow():
            w._on_nav(row)
        else:
            w.nav.setCurrentRow(row)
        return self._state()

    def _search(self, query):
        if len(query) > 128:
            raise ApiError(BAD_REQUEST, "搜索内容不能超过 128 字")
        self.window._show_dashboard_device(None)
        page = self.window.dashboard_page
        page.search_box.setText(query)
        matches = page._items if page._matches is None else page._matches
        ordered = (pid for row in page.group_rows() for group in row
                   for pid in page.group_order(group) if pid in matches)
        return {"page": "dashboard", "query": query, "matches": len(matches),
                "pids": list(islice(ordered, 100)), "truncated": len(matches) > 100}

    def _add(self, pid):
        self.plant.find_point(pid)
        self.window._open_point_in_scope(pid)
        return self._scope()

    def _style(self, style):
        if style is None:
            return self.window.settings.startup_animation_style
        if style not in ("aurora", "pulse"):
            raise ApiError(BAD_REQUEST, "style 必须为 aurora 或 pulse")
        return style

    def _preview(self, style):
        from .startup_splash import preview_splash

        style = self._style(style)
        preview_splash(self.window, style)
        return {"style": style}

    def _animation(self, mode, style):
        if mode not in ("first", "always", "never"):
            raise ApiError(BAD_REQUEST, "mode 必须为 first、always 或 never")
        style = self._style(style)
        settings = self.window.settings
        save_settings(replace(settings, startup_animation=mode, startup_animation_style=style),
                      self.window.base_dir)
        settings.startup_animation = mode
        settings.startup_animation_style = style
        return self._startup()
