"""VVPhmi 原生启动画面。曲线由经过时间驱动，绘制慢时直接跳到当前相位。"""

from __future__ import annotations

from math import cos, exp, pi, sin, sqrt

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

from .. import APP_SHORT, APP_VERSION

_WIDTH, _HEIGHT = 760, 436
_INTRO = 2.2


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


def _color(hex_code: str, alpha: int) -> QColor:
    color = QColor(hex_code)
    color.setAlpha(alpha)
    return color


def _font(size: int, weight=QFont.Normal, spacing: float = 0.0) -> QFont:
    font = QFont()
    font.setFamilies(["Segoe UI", "Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC"])
    font.setWeight(weight)
    font.setPixelSize(size)
    font.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
    return font


def _glow(p: QPainter, x: float, y: float, radius: float, color: str, opacity: int) -> None:
    light = QRadialGradient(x, y, radius)
    light.setColorAt(0, _color(color, opacity))
    light.setColorAt(0.43, _color(color, opacity // 3))
    light.setColorAt(1, _color(color, 0))
    p.fillRect(QRectF(x - radius, y - radius, 2 * radius, 2 * radius), light)


def _trace(p: QPainter, curve: QPainterPath, ink: QBrush, width: float) -> None:
    # 同一条贝塞尔曲线画两层柔光和一层线芯，避免对整帧做模糊。
    opacity = p.opacity()
    for weight, strength in ((11, .05), (4, .18), (1, 1)):
        p.setOpacity(opacity * strength)
        p.setPen(QPen(ink, weight * width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(curve)


def _ribbon(t: float, depth: float, amplitude: float, twist: float) -> QPainterPath:
    """固定横向步长的三次曲线。相邻丝线改变相位和振幅，形成明暗交叠的折面。"""
    step = _WIDTH / 16
    heights = []
    for i in range(-1, 18):
        x = i / 16
        phase = x * 9.6 - t + depth * .55
        side = cos(4.3 * x + .4 * t + twist)
        y = (sin(phase + twist) * (.66 + .34 * side)
             + .21 * sin(1.72 * phase + 1.8 * twist) + depth * .57 * side)
        dy = amplitude * y
        heights.append(253 + dy / sqrt(1 + (dy / 145) ** 2))
    path = QPainterPath(QPointF(0, heights[1]))
    # Catmull–Rom 样条转成 QPainter 可直接描边的三次贝塞尔。
    for i in range(1, 17):
        a, b, c, d = heights[i - 1:i + 3]
        path.cubicTo((i - 2 / 3) * step, b + (c - a) / 6,
                     (i - 1 / 3) * step, c - (d - b) / 6, i * step, c)
    return path


def _aurora(p: QPainter, seconds: float) -> None:
    reveal = _ease(seconds / 1.12)
    t = seconds * .61 + 1.22 * _ease(seconds / _INTRO)
    amplitude = 18 + 58 * reveal + 5 * sin(t * 1.7)
    # 两束反向卷曲的光丝。光点只沿实际绘出的轨迹移动。
    for layer, twist in enumerate((2.48, 0.0)):
        phase = t * (.63 if layer == 0 else 1) + 1.8
        ribbon = QLinearGradient(0, 0, _WIDTH, 0)
        colors = (
            ("#2485ff", "#8f74ff", "#985dff", "#4483fc", "#35f6d4"),
            ("#35b8ff", "#38ffd0", "#72ecff", "#5b8aff", "#ce88ff"),
        )[layer]
        for i, color in enumerate(colors):
            ribbon.setColorAt(i / 4, QColor(color))
        ink = QBrush(ribbon)
        core = _ribbon(phase, 0, amplitude, twist)
        p.save()
        p.setCompositionMode(QPainter.CompositionMode_Plus)
        # 外层纤维使用设备像素细线，避免在高分屏重复栅格化宽渐变描边。
        fine_pen = QPen(QColor("#60d5ff" if layer else "#9386ff"), 1)
        fine_pen.setCosmetic(True)
        p.setPen(fine_pen)
        for i in range(-11, 12):
            if i == 0:
                continue
            depth = i / 11
            path = _ribbon(phase, depth, amplitude, twist)
            p.setOpacity((.22 + .21 * reveal) * (1 - .7 * abs(depth)))
            p.drawPath(path)
        p.setOpacity(.91 if layer else .7)
        _trace(p, core, ink, 1.55)
        for i in range(3):
            x = ((seconds / 4.8 + .49 * _ease(seconds / _INTRO)) + i / 3 + layer * .17) % 1
            dot = core.pointAtPercent(x)
            p.setOpacity(.88 * _ease(min(x, 1 - x) * 10))
            _glow(p, dot.x(), dot.y(), 23, colors[2], 110)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#e3ffff"))
            p.drawEllipse(dot, 1.9, 1.9)
            p.setBrush(Qt.NoBrush)
        p.restore()


_PERIOD, _BAND_HEIGHT = 252, 190


def _pulse_y(x: float) -> float:
    """脉冲跃迁后带衰减振铃，光点与描线使用同一函数。"""
    phase = (x + 60) % _PERIOD
    edge = phase if phase < 108 else phase - 108
    tail = max(0.0, edge - 10)
    level = _ease(edge / 10) + .21 * exp(-tail / 16) * sin(tail * .41)
    return 116 * (.42 - (level if phase < 108 else 1 - level))


def _pulse_tile(ratio: float) -> QPixmap:
    """单周期的波形和余辉只画一次，平移采样窗口即可连续扫过。"""
    image = QPixmap(round(_PERIOD * ratio), round(_BAND_HEIGHT * ratio))
    image.fill(Qt.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(image.width() / _PERIOD, image.height() / _BAND_HEIGHT)
    p.translate(0, _BAND_HEIGHT / 2)
    path = QPainterPath()
    path.moveTo(-56, _pulse_y(-56))
    for x in range(-55, _PERIOD + 7):
        path.lineTo(x, _pulse_y(x))
    for i in range(5, 0, -1):
        p.save()
        p.translate(9 * i, 0)
        p.scale(1, .97 - .065 * i)
        p.setPen(QPen(_color("#40ebc8", 78 - 11 * i), 1))
        p.drawPath(path)
        p.restore()
    brush = QLinearGradient(0, 54, 0, -76)
    brush.setColorAt(0, QColor("#ff9963"))
    brush.setColorAt(.65, QColor("#ffcb76"))
    brush.setColorAt(1, QColor("#ffe8ae"))
    _trace(p, path, QBrush(brush), 1.85)
    p.end()
    return image


def _pulse(p: QPainter, seconds: float, tile: QPixmap) -> None:
    t = seconds + 1.6 * _ease(seconds / _INTRO)
    scale = .31 + .69 * _ease(seconds / 1.04)
    shift = (21 * t) % _PERIOD
    scan = (seconds / 5.1 + .56 * _ease(seconds / _INTRO)) % 1
    p.save()
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    for i in range(_WIDTH // _PERIOD + 2):
        target = QRectF(i * _PERIOD - shift, 260 - scale * _BAND_HEIGHT / 2,
                        _PERIOD, scale * _BAND_HEIGHT)
        p.drawPixmap(target, tile, QRectF(tile.rect()))
    x = scan * _WIDTH
    point = QPointF(x, 260 + scale * _pulse_y(x + shift))
    p.setOpacity(_ease(min(scan, 1 - scan) * 10))
    beam = QLinearGradient(x - 130, 0, x, 0)
    beam.setColorAt(0, _color("#65ead0", 0))
    beam.setColorAt(1, _color("#65ead0", 39))
    p.fillRect(QRectF(x - 130, 156, 130, 192), beam)
    p.setPen(QPen(_color("#96ffe8", 170), 1))
    p.drawLine(QPointF(x, 156), QPointF(x, 348))
    _glow(p, x, point.y(), 44, "#ffb65a", 130)
    p.setPen(QPen(QColor("#ffeac2"), 1))
    p.drawEllipse(point, 8, 8)
    p.setBrush(QColor("#fff9e9"))
    p.drawEllipse(point, 3.6, 3.6)
    p.restore()

    # 相位标与扫线同步，一次过屏对应一周。
    p.save()
    p.translate(670, 92)
    p.setPen(QPen(_color("#82ecde", 86), 1))
    p.drawEllipse(QPointF(), 27, 27)
    for i in range(36):
        p.drawLine(0, -37, 0, -31 if i % 3 == 0 else -35)
        p.rotate(10)
    angle = scan * 2 * pi
    orbit = QPointF(27 * sin(angle), -27 * cos(angle))
    p.setPen(QPen(QColor("#e5b679"), 1))
    p.drawLine(QPointF(), orbit)
    p.setBrush(QColor("#ffcf8d"))
    p.drawEllipse(orbit, 3, 3)
    p.drawEllipse(QPointF(), 1.5, 1.5)
    p.restore()


class StartupSplash(QWidget):
    """短暂显示的独立启动窗口。不启动嵌套事件循环，也不决定软件何时就绪。"""

    skipped = Signal()

    def __init__(self, style: str = "aurora", parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setWindowTitle(APP_SHORT)
        self.setAccessibleName(f"{APP_SHORT} 启动动画，按 Esc 跳过")
        self._style = "pulse" if style == "pulse" else "aurora"
        self._stage = "正在启动"
        self._skipped = False
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._advance)
        self._background = QPixmap()
        self._pulse_band = QPixmap()
        self._stage_font = _font(14)
        self._meta_font = _font(13, spacing=1.5)
        self._brand_bold = _font(65, QFont.Bold, -1.45)
        self._brand_light = _font(62, QFont.Light, -.8)
        self._key_font = _font(12, QFont.Medium)

    @Slot(str)
    def set_stage(self, text: str) -> None:
        """只显示启动器提供的真实阶段，长文本在画面内省略。"""
        self._stage = " ".join((text or "").split())
        self.setAccessibleDescription(self._stage)
        self.update()

    def showEvent(self, event) -> None:
        parent = self.parentWidget()
        screen = (parent.screen() if parent else self.screen()) or QGuiApplication.primaryScreen()
        if screen:
            area = screen.availableGeometry()
            scale = min(1.0, area.width() * .96 / _WIDTH, area.height() * .94 / _HEIGHT)
            self.setFixedSize(round(_WIDTH * scale), round(_HEIGHT * scale))
            self.move(area.center() - self.rect().center())
        self._skipped = False
        self._clock.start()
        self._timer.start(16)
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        self._background = QPixmap()
        self._pulse_band = QPixmap()
        super().hideEvent(event)

    def _advance(self) -> None:
        if self._timer.interval() == 16 and self._clock.elapsed() >= _INTRO * 1000:
            self._timer.setInterval(33)
        self.update()

    def _skip(self) -> None:
        if not self._skipped:
            self._skipped = True
            self.close()
            self.skipped.emit()

    def mousePressEvent(self, event) -> None:
        event.accept()
        self._skip()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape or (event.key() == Qt.Key_F4 and event.modifiers() & Qt.AltModifier):
            event.accept()
            self._skip()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        # 系统关闭（例如 Alt+F4）等同跳过。启动器在就绪后调用 close() 时不再通知。
        if event.spontaneous() and not self._skipped:
            self._skipped = True
            self.skipped.emit()
        super().closeEvent(event)

    def _make_background(self, ratio: float) -> QPixmap:
        image = QPixmap(round(_WIDTH * ratio), round(_HEIGHT * ratio))
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.transparent)
        p = QPainter(image)
        p.setRenderHint(QPainter.Antialiasing)
        frame = QPainterPath()
        frame.addRoundedRect(QRectF(.5, .5, _WIDTH - 1, _HEIGHT - 1), 15, 15)
        p.setClipPath(frame)
        pulse = self._style == "pulse"
        tint = "#75e2cc" if pulse else "#79cdff"
        gradient = QLinearGradient(0, 0, 0, _HEIGHT)
        gradient.setColorAt(0, QColor("#0b1d23" if pulse else "#0b1532"))
        gradient.setColorAt(1, QColor("#040e12" if pulse else "#050b1b"))
        p.fillPath(frame, gradient)
        if pulse:
            _glow(p, 510, 238, 370, "#17817a", 54)
            _glow(p, 128, 238, 280, "#aa633c", 24)
        else:
            _glow(p, 65, 242, 275, "#0885bf", 70)
            _glow(p, 628, 246, 328, "#5635ad", 110)
            _glow(p, 330, 230, 300, "#144a99", 80)

        # 仪表分度线与网格只栅格化一次。
        for x in range(44, 717, 24):
            major = (x - 44) % 96 == 0
            p.setPen(QPen(_color(tint, 70 if major else 34), 1))
            p.drawLine(x, 26, x, 34 if major else 30)
            if pulse:
                p.setPen(QPen(_color(tint, 31 if major else 13), 1))
                p.drawLine(x, 156, x, 348)
        if pulse:
            for y in range(156, 349, 24):
                p.setPen(QPen(_color(tint, 36 if y == 252 else 20), 1))
                p.drawLine(0, y, _WIDTH, y)
        else:
            for x in range(20, _WIDTH, 24):
                for y in range(154, 360, 24):
                    p.fillRect(QRectF(x, y, 1.25, 1.25), _color(tint, 38))
        p.setPen(QPen(_color(tint, 54), 1))
        p.drawLine(44, 369, 716, 369)
        p.setClipping(False)
        p.setPen(QPen(_color(tint, 84), 1))
        p.drawPath(frame)
        p.end()
        return image

    def _wordmark(self, p: QPainter, seconds: float) -> None:
        pulse = self._style == "pulse"
        fade = _ease(seconds / .74)
        p.save()
        p.translate(46 if pulse else 240, (104 if pulse else 111) + 7 * (1 - fade))
        p.setOpacity(.72 + .28 * fade)
        # 从应用图标提取交流波和直流母线两笔，字标在高分屏直接用字体绘制。
        mark = QPainterPath(QPointF(0, -31))
        mark.cubicTo(7, -45, 16, -45, 23, -31)
        mark.cubicTo(30, -17, 39, -17, 46, -31)
        p.setPen(QPen(QColor("#51e6c2"), 6, Qt.SolidLine, Qt.RoundCap))
        p.drawPath(mark)
        p.setPen(QPen(QColor("#ffba63" if pulse else "#629aff"), 6, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(3, -8, 43, -8)
        p.setFont(self._brand_bold)
        p.setPen(QColor("#f2f8ff"))
        p.drawText(QPointF(66, 0), APP_SHORT[:3])
        x = 66 + QFontMetricsF(p.font()).horizontalAdvance(APP_SHORT[:3])
        p.setFont(self._brand_light)
        p.setPen(QColor("#c2e8ec" if pulse else "#c4ddff"))
        p.drawText(QPointF(x + 2, 0), APP_SHORT[3:])
        p.setFont(self._meta_font)
        p.setPen(QColor("#9eb7ce"))
        p.drawText(QPointF(67, 29), f"电气调试与监视    /    v{APP_VERSION}")
        p.restore()

    def _render(self, p: QPainter, seconds: float) -> None:
        ratio = p.device().devicePixelRatioF() * self.width() / _WIDTH
        if self._background.isNull() or abs(self._background.devicePixelRatioF() - ratio) > .001:
            self._background = self._make_background(ratio)
            if self._style == "pulse":
                self._pulse_band = _pulse_tile(ratio)
        p.save()
        p.scale(self.width() / _WIDTH, self.height() / _HEIGHT)
        p.setRenderHint(QPainter.Antialiasing)
        p.drawPixmap(0, 0, self._background)
        if self._style == "pulse":
            _pulse(p, seconds, self._pulse_band)
            tint = "#ffbe6e"
        else:
            _aurora(p, seconds)
            tint = "#63efde"
        self._wordmark(p, seconds)
        p.setPen(Qt.NoPen)
        for i in range(3):
            p.setBrush(_color(tint, round(145 + 105 * cos(seconds * 5.5 - i * 1.16))))
            p.drawEllipse(QPointF(46 + 8 * i, 401), 2, 2)
        p.setFont(self._stage_font)
        p.setPen(QColor("#c1d3e4"))
        text = QFontMetricsF(p.font()).elidedText(self._stage, Qt.ElideRight, 504)
        p.drawText(QRectF(76, 381, 512, 40), Qt.AlignLeft | Qt.AlignVCenter, text)
        p.setPen(QPen(QColor("#496075"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(636, 390, 37, 22), 4, 4)
        p.setFont(self._key_font)
        p.setPen(QColor("#9db4c9"))
        p.drawText(QRectF(636, 389, 37, 23), Qt.AlignCenter, "Esc")
        p.drawText(QRectF(683, 389, 35, 23), Qt.AlignVCenter | Qt.AlignRight, "跳过")
        p.restore()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        try:
            seconds = self._clock.elapsed() / 1000 if self._clock.isValid() else 0
            self._render(p, seconds)
        finally:
            p.end()


def preview_splash(parent: QWidget, style: str = "aurora") -> StartupSplash:
    """设置窗口的非阻塞预览，计时器及动画均随预览窗口销毁。"""
    splash = StartupSplash(style, parent)
    splash.setAttribute(Qt.WA_DeleteOnClose)
    splash.setWindowModality(Qt.WindowModal)
    splash.set_stage("启动动画预览")
    timeout = QTimer(splash)
    timeout.setSingleShot(True)
    timeout.timeout.connect(splash.close)
    splash.show()
    timeout.start(2600)
    return splash
