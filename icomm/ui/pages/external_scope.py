"""在示波器页读取外部仪器的单帧波形。"""

from __future__ import annotations

from queue import Empty, Queue
from threading import Thread

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...core.settings import startup_scope_endpoint
from ...external_scope import Frame, Identity, SCOPE_PROFILES, UnsupportedScope, match_profile, read_frame, read_identity
from ..scope_canvas import DIV_X, ScopeCanvas, ScopeChannel, format_seconds


def _read_scope(results: Queue, host: str, port: int, channel: int | None,
                profile_key: str | None, expected_identity: Identity | None) -> None:
    """后台线程只访问仪器和结果队列，窗口关闭时也不会回调 Qt 控件。"""
    try:
        if channel is None:
            results.put((None, read_identity(host, port=port), None, ""))
        else:
            frame = read_frame(host, channel, port=port, profile_key=profile_key,
                               expected_identity=expected_identity)
            extrema = (min(frame.samples), max(frame.samples))
            results.put((frame, frame.identity, extrema, ""))
    except UnsupportedScope as exc:
        results.put((None, exc.identity, None, ""))
    except Exception as exc:
        results.put((None, None, None, str(exc) or type(exc).__name__))


_AUTHOR_URL = "https://github.com/Artorias-Adon/VVVPrefect-elec-Tools/issues"


class ExternalScopePane(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._request: tuple[Queue, str, int, int | None, bool] | None = None
        self._supported: bool | None = None
        self._identity: Identity | None = None
        self._manual_profile: str | None = None
        self._profile_dialog: QDialog | None = None
        self._frame: Frame | None = None
        self._web_url = QUrl()
        self._poll = QTimer(self)
        self._poll.setInterval(40)
        self._poll.timeout.connect(self._finish_request)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        connection = QHBoxLayout()
        root.addLayout(connection)
        self.host_edit = QLineEdit()
        self.host_edit.setObjectName("externalScopeHost")
        self.host_edit.setAccessibleName("仪器 IP 或主机名")
        self.host_edit.setPlaceholderText("仪器 IP 或主机名")
        connection.addWidget(QLabel("仪器地址"))
        connection.addWidget(self.host_edit, 1)
        self.port_spin = QSpinBox()
        self.port_spin.setObjectName("externalScopePort")
        self.port_spin.setAccessibleName("SCPI 端口")
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(5025)
        self.port_spin.setToolTip("填写仪器的原始 TCP SCPI 端口。常见为 5025，Tektronix MDO 默认 4000。")
        connection.addWidget(QLabel("端口"))
        connection.addWidget(self.port_spin)
        self.identify_button = QPushButton("读取设备信息")
        self.identify_button.setObjectName("externalScopeIdentify")
        self.identify_button.clicked.connect(lambda: self._start_request(None))
        connection.addWidget(self.identify_button)
        self.web_button = QPushButton("打开厂家面板")
        self.web_button.setObjectName("externalScopeWeb")
        self.web_button.setToolTip("在系统浏览器中打开已识别仪器的网页控制面板")
        self.web_button.clicked.connect(self._open_web)
        connection.addWidget(self.web_button)
        self.profile_button = QPushButton("选择型号")
        self.profile_button.setObjectName("externalScopeChooseModel")
        self.profile_button.clicked.connect(self._choose_profile)
        connection.addWidget(self.profile_button)

        actions = QHBoxLayout()
        root.addLayout(actions)
        self.channel_combo = QComboBox()
        self.channel_combo.setObjectName("externalScopeChannel")
        self.channel_combo.setAccessibleName("仪器通道")
        for channel in range(1, 5):
            self.channel_combo.addItem(f"CH{channel}", channel)
        actions.addWidget(QLabel("通道"))
        actions.addWidget(self.channel_combo)
        self.read_button = QPushButton("读取单帧")
        self.read_button.setObjectName("externalScopeRead")
        self.read_button.setToolTip("读取仪器当前波形；采集启停由仪器控制")
        self.read_button.clicked.connect(lambda: self._start_request(self.channel_combo.currentData()))
        actions.addWidget(self.read_button)
        self.full_button = QPushButton("显示全帧")
        self.full_button.clicked.connect(self._show_full_frame)
        actions.addWidget(self.full_button)
        self.cursors = QCheckBox("光标")
        self.cursors.setChecked(True)
        self.cursors.toggled.connect(self._toggle_cursors)
        actions.addWidget(self.cursors)
        actions.addStretch(1)

        self.identity_label = QLabel()
        self.identity_label.setObjectName("externalScopeIdentity")
        self.status_label = QLabel()
        self.status_label.setObjectName("externalScopeStatus")
        self.frame_label = QLabel()
        self.frame_label.setObjectName("externalScopeFrame")
        self.cursor_label = QLabel()
        self.cursor_label.setObjectName("externalScopeCursors")
        self.cursor_label.setToolTip("时间和电压均取各光标最近的采样点。")
        for label in (self.identity_label, self.status_label, self.frame_label, self.cursor_label):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            root.addWidget(label)

        self.canvas = ScopeCanvas()
        self.canvas.setObjectName("externalScopeCanvas")
        self.canvas.empty_message = "读取单帧后显示波形"
        self.canvas.setToolTip("横轴为相对触发时间。滚轮缩放，中键拖动平移，左键拖动光标。")
        self.canvas.cursorMoved.connect(self._update_readings)
        self.canvas.timebaseChanged.connect(self._timebase_changed)
        self.canvas.windowPanned.connect(self._update_readings)
        root.addWidget(self.canvas, 1)

        self.host_edit.textChanged.connect(self._endpoint_changed)
        self.port_spin.valueChanged.connect(self._endpoint_changed)
        self.channel_combo.currentIndexChanged.connect(self._channel_changed)
        self._endpoint_changed()

    def _endpoint_changed(self) -> None:
        self._clear_identity()
        self._set_channels((1, 2, 3, 4))
        self._channel_changed()
        self._sync_buttons()

    def _clear_identity(self) -> None:
        if self._profile_dialog is not None:
            self._profile_dialog.reject()
        self._identity = None
        self._manual_profile = None
        self._supported = None
        self._web_url = QUrl()
        self.identity_label.setText("")
        self.identity_label.hide()

    def _set_channels(self, channels: tuple[int, ...]) -> None:
        if channels == tuple(self.channel_combo.itemData(i) for i in range(self.channel_combo.count())):
            return
        current = self.channel_combo.currentData()
        blocked = self.channel_combo.blockSignals(True)
        try:
            self.channel_combo.clear()
            for channel in channels:
                self.channel_combo.addItem(f"CH{channel}", channel)
            if current in channels:
                self.channel_combo.setCurrentIndex(self.channel_combo.findData(current))
        finally:
            self.channel_combo.blockSignals(blocked)

    def _channel_changed(self) -> None:
        self._clear_frame()
        self.status_label.setText("请输入仪器地址。" if not self.host_edit.text().strip() else "等待读取波形。")

    def _clear_frame(self) -> None:
        self._frame = None
        self.canvas.clear_channels()
        self.frame_label.clear()
        self.cursor_label.clear()
        self.frame_label.hide()
        self.cursor_label.hide()
        self.full_button.setEnabled(False)

    def _sync_buttons(self) -> None:
        busy = self._request is not None
        for control in (self.host_edit, self.port_spin, self.channel_combo):
            control.setEnabled(not busy)
        ready = not busy and bool(self.host_edit.text().strip())
        self.identify_button.setEnabled(ready)
        self.read_button.setEnabled(ready and self._supported is not False)
        self.web_button.setEnabled(ready and bool(self._web_url.host()))
        manual = self._identity is not None and match_profile(self._identity) is None
        self.profile_button.setVisible(manual)
        self.profile_button.setEnabled(manual and ready)

    def identify_at_startup(self, host: str, port: int) -> None:
        """只查询明确配置的一个地址。保留当前页面，未知型号留给用户手动选择。"""
        endpoint = startup_scope_endpoint(host, port)
        if endpoint is None or self._request is not None:
            return
        host, port = endpoint
        self.host_edit.setText(host)
        self.port_spin.setValue(port)
        self._start_request(None, automatic=True)

    def _start_request(self, channel: int | None, *, automatic: bool = False) -> None:
        host = self.host_edit.text().strip()
        if not host or self._request is not None:
            return
        port = self.port_spin.value()
        self.status_label.setText("正在读取设备信息…" if channel is None else f"正在读取 CH{channel} 单帧…")
        results = Queue(maxsize=1)
        self._request = (results, host, port, channel, automatic)
        self._sync_buttons()
        # 自动识别只发 *IDN?，不让 DNS 或超时阻挡退出。手动采波仍需恢复临时传输设置。
        worker = Thread(target=_read_scope, args=(results, host, port, channel, self._manual_profile, self._identity),
                        daemon=automatic and channel is None)
        try:
            worker.start()
        except RuntimeError as exc:
            self._request = None
            self._sync_buttons()
            self.status_label.setText(f"无法启动读取任务：{exc}")
            return
        self._poll.start()

    def _finish_request(self) -> None:
        if self._request is None:
            return
        results, host, port, channel, automatic = self._request
        try:
            frame, identity, extrema, error = results.get_nowait()
        except Empty:
            return
        self._poll.stop()
        self._request = None
        if (host, port) != (self.host_edit.text().strip(), self.port_spin.value()) or (
            channel is not None and channel != self.channel_combo.currentData()
        ):
            self._sync_buttons()
            return
        if error:
            if channel is None:
                self._clear_identity()
            retained = "（仍显示上次成功读取的波形）" if self.canvas.channels else ""
            hint = "。请核对连接地址和仪器的 SCPI 端口。" if channel is None else ""
            self.status_label.setText(f"读取失败：{error}{retained}{hint}")
        else:
            if identity != self._identity:
                self._manual_profile = None
            self._identity = identity
            profile = match_profile(identity, self._manual_profile)
            self._supported = profile is not None
            if profile is not None:
                self._set_channels(profile.channels(identity))
            if self._frame is not None:
                previous = self._frame.identity
                if (previous.manufacturer, previous.model, previous.serial) != (
                    identity.manufacturer, identity.model, identity.serial
                ):
                    self._clear_frame()
            self.identity_label.setText(
                f"{identity.manufacturer} {identity.model}　"
                f"序列号 {identity.serial}　固件 {identity.firmware}"
            )
            self.identity_label.show()
            self._web_url = QUrl()
            if identity.supported:
                url = QUrl()
                url.setScheme("http")
                url.setHost(host.strip("[]"))
                url.setPath("/")
                if url.isValid() and url.host():
                    self._web_url = url
            if frame is not None:
                self._set_frame(frame, extrema)
                self.status_label.setText(f"已读取 CH{frame.channel} 单帧。")
            elif profile is not None:
                self.status_label.setText(f"设备已识别。波形驱动：{profile.label}。")
            else:
                self.status_label.setText("设备已识别，当前型号尚未匹配波形驱动。")
                if not automatic:
                    self._choose_profile()
        self._sync_buttons()

    def _choose_profile(self) -> None:
        identity = self._identity
        if self._profile_dialog is not None or identity is None or match_profile(identity) is not None:
            return
        choices = [profile for profile in SCOPE_PROFILES if profile.accepts_vendor(identity)]
        dialog = QDialog(self)
        dialog.setObjectName("externalScopeProfileDialog")
        dialog.setWindowTitle("选择示波器型号")
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        layout = QVBoxLayout(dialog)
        message = QLabel(
            f"检测到 {identity.manufacturer} {identity.model}。\n"
            "仅在编程手册确认协议兼容时选择以下型号系列。列表没有合适的型号时，可联系作者。"
        )
        message.setTextFormat(Qt.PlainText)
        message.setWordWrap(True)
        layout.addWidget(message)

        models = QComboBox()
        models.setObjectName("externalScopeProfileChoices")
        models.addItem("未找到兼容型号", None)
        for profile in choices:
            models.addItem(profile.label, profile.key)
        layout.addWidget(models)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok = buttons.button(QDialogButtonBox.Ok)
        ok.setText("试用所选驱动")
        ok.setEnabled(False)
        models.currentIndexChanged.connect(lambda: ok.setEnabled(models.currentData() is not None))
        contact = buttons.addButton("联系作者", QDialogButtonBox.ActionRole)
        contact.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(_AUTHOR_URL)))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def finished(result):
            self._profile_dialog = None
            if result != QDialog.Accepted or self._identity != identity:
                return
            selected = match_profile(identity, models.currentData())
            if selected is not None:
                self._manual_profile = selected.key
                self._supported = True
                self._set_channels(selected.channels(identity))
                self._clear_frame()
                self.status_label.setText(f"已手动选择 {selected.label}。请读取单帧并核对标定。")
                self._sync_buttons()

        self._profile_dialog = dialog
        dialog.finished.connect(finished)
        dialog.open()

    def _open_web(self) -> None:
        if self.web_button.isEnabled() and not QDesktopServices.openUrl(self._web_url):
            self.status_label.setText(f"无法打开系统浏览器：{self._web_url.toString()}")

    def _set_frame(self, frame: Frame, extrema: tuple[float, float]) -> None:
        self._frame = frame
        channel = ScopeChannel(
            pid=f"CH{frame.channel}", name=f"CH{frame.channel}", unit="V",
            decimals=6, palette_index=frame.channel - 1, values=frame.samples,
            sample_interval_s=frame.sample_interval_s, start_time_s=frame.start_time_s,
            extrema=extrema,
        )
        channel.refresh_style()
        self.canvas.set_channels([channel])
        self._show_full_frame()
        self.full_button.setEnabled(True)
        self.frame_label.show()

    def _show_full_frame(self) -> None:
        if not self.canvas.channels:
            return
        self.canvas.clear_pan()
        self.canvas.set_timebase(self.canvas.array_full_timebase())

    def _timebase_changed(self, _seconds: float) -> None:
        self.canvas.clamp_pan()
        self._update_readings()

    def _toggle_cursors(self, visible: bool) -> None:
        self.canvas.show_cursors = visible
        self.canvas.update()
        self._update_readings()

    def _update_readings(self, *_positions: float) -> None:
        frame = self._frame
        if frame is None:
            return
        channel = self.canvas.channels[0]
        dt = channel.interval_seconds
        _first, _last, span = self.canvas._array_view(len(channel.values), dt)

        def fmt(seconds: float) -> str:
            return format_seconds(seconds, min(dt, span / DIV_X) if span else dt)

        preview = ""
        if frame.stride > 1:
            preview = f"　原始 {frame.source_points:,} 点，每 {frame.stride} 点取 1 点"
        elif frame.source_points > len(channel.values):
            preview = f"　原始 {frame.source_points:,} 点，当前预览记录开头"
        self.frame_label.setText(
            f"{channel.name}　{len(channel.values):,} 点　采样间隔 {fmt(dt)}　"
            f"首点 {fmt(frame.start_time_s)}　时基 {fmt(span / DIV_X) if span else '—'}/格　相对触发时间"
            f"{preview}　来源 {frame.identity.model} / {frame.identity.serial}"
        )
        self.cursor_label.setVisible(self.canvas.show_cursors)
        if not self.canvas.show_cursors:
            return
        a = self.canvas.array_sample_index(channel, self.canvas.cursor_a)
        b = self.canvas.array_sample_index(channel, self.canvas.cursor_b)
        va, vb = channel.values[a], channel.values[b]
        ta, tb = frame.start_time_s + a * dt, frame.start_time_s + b * dt
        self.cursor_label.setText(
            f"A 采样点 {a + 1}　{fmt(ta)} / {va:.6g} V　"
            f"B 采样点 {b + 1}　{fmt(tb)} / {vb:.6g} V　"
            f"Δt {fmt(abs(b - a) * dt)}　ΔV {vb - va:+.6g} V"
        )

    def shutdown(self) -> None:
        self._poll.stop()
        self._request = None
        if self._profile_dialog is not None:
            self._profile_dialog.reject()
