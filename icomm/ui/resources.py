"""程序资源定位（图标等）。

打包成 exe 后资源被放进 ``sys._MEIPASS``（PyInstaller 单文件）或
``_internal`` 目录，源码运行时就在项目根下。这里把两种情况统一起来，
调用方只需说"我要 app_icon()"。
"""

from __future__ import annotations

import os
import sys
from base64 import b64decode
from functools import lru_cache
from zlib import decompress

from PySide6.QtCore import QPointF, QRectF, QResource, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF

#: 图标文件在项目里的相对位置
ICON_RELATIVE = os.path.join("assets", "icon.ico")
#: 没有 .ico 时的兜底（PNG 也能被 QIcon 读）
ICON_FALLBACK = os.path.join("assets", "icon_64.png")

_cached: QIcon | None = None
_cached_pixmap: QPixmap | None = None

# 复选框的勾、横线（14×14）和数字框的上下三角（10×6），各有黑白两版。
# 4 倍分辨率透明 XPM，Qt 直接读取，无需 SVG 插件、临时文件或打包器额外配置。
# /vvphmi-controls/{check,mixed,up,down}-{black,white}.xpm 经
# pyside6-rcc --binary --format-version 1 --no-compress 编译，再 zlib + base64。
# 注册后 Qt 仍引用这个缓冲区，须保留到程序退出。
_CONTROL_ICONS = decompress(b64decode(
    b"eNrtnL9v00AUxx8Iico0zVIxICSsPMQQkfSHCgwIFgYqpCJGJIREyA8l0KSQpLQIsTFV6sbKxAoTCwsbGwt/AOI/YIMRiYsT"
    b"l7g+2+85P5TC99L27nzfT23Z9967Fzt52q52iOgY0fpHUy8S3XxFlHm0lHfv3tlw80tOp1vqNspuuV5qu/nKdrP5/N79ay+c"
    b"3KXLrvlZdVdyF51c0S27t7da1V6bTZuXveINpSxgwc4Cy5yWZa+kYpkD8LRYTs9yepbTs2FUzFpQKWtDhawVlbGcno1AJWwU"
    b"GmRDo7FogLWNx6DDrF0RjdpYFqJWlmWonWURajlXQ8p4NHyNhrQJ6KG5EVAnoYfnFduLzD8r0PB8lqMWWxCjNjuSolYbFKJ2"
    b"+5WhEbYvQqP8hgSN9DkCNNpfJZJY54CdQfblVWcc2VbNKzjzYJFtIdtCtoVsC9kWsi1kW8i2kG2BBTucbZ0QZFtry+7q2hiz"
    b"rSlrEyNbMX4pEefpVB5V5blVEUIVicamjQtRiVFYEu2TVroJoT1i9WIV21dJdvFfLXOS+EDLnCj2tczJ4oGWWSDua5kl4onZ"
    b"5hHyNqozpbgCqiurmjGqmaia4SrLUVmkytJVHkTlmSbmHVUeWuX5VRFFFalUEVAVWae8EsA7yWDBggX737Gy1Zti9TJSfiFZ"
    b"NR1FdpRzNdI1gi2ABQsW7Iy9k4xPSYAFCxYssi1kW8i2wIIFCxbsJLKt0e+k67Mt3EkPnQfcSY8WF8emxZ30Cdjmv+dtRtLi"
    b"KUE8JYinBGfhKcHsqU+1D/TMvJ5QnZrUoAKVaYta1KW2qTepQ1l6u7dvttapav4+NoqHZnvJaxdp15BNyp58Uy4ENDum3TD/"
    b"pXqgmc/mPu/TtmnbRhcyte8bVDH73DF7tymymS+L771j3DVbK3aN8+t3JqAJH+uC8+DKj6E9hRXzc2cLhcGRhkd75Xj/m4u8"
    b"335vblCf97b0txOt+71My1Sn/d6NnvKn37v+2tRf/d7KBVPv+b1zt0z9zu9x75uSNv3emW9/AI05fzc="
))


def register_control_icons() -> None:
    """在应用样式表前注册一次，黑白两套共用，换主题无需重新注册。"""
    if not QResource(":/vvphmi-controls/check-black.xpm").isValid():
        QResource.registerResourceData(_CONTROL_ICONS)

# 在 20×20 网格上画导航线条。各主题共享轮廓，无需图标字体或 SVG 插件。
_LINES = {
    "主页": ((2, 9, 10, 2, 18, 9), (4, 8, 4, 17, 8, 17, 8, 12, 12, 12, 12, 17, 16, 17, 16, 8)),
    "运行监视": ((2, 10, 5, 10, 8, 3, 12, 17, 15, 10, 18, 10),),
    "示波器": ((2, 3, 18, 3, 18, 17, 2, 17, 2, 3), (5, 12, 8, 12, 8, 8, 12, 8, 12, 12, 15, 12)),
    "历史趋势": ((3, 3, 3, 17, 18, 17), (6, 12, 10, 8, 13, 10, 18, 4)),
    "报警记录": ((2, 17, 10, 3, 18, 17, 2, 17), (10, 8, 10, 11), (10, 14, 10, 14.2)),
    "通信监视": ((2, 6, 17, 6, 14, 3), (18, 14, 3, 14, 6, 17)),
    "设备与点位": ((2, 3, 18, 3, 18, 13, 2, 13, 2, 3), (10, 13, 10, 17), (6, 17, 14, 17)),
    "报告生成": ((4, 2, 12, 2, 16, 6, 16, 18, 4, 18, 4, 2), (12, 2, 12, 6, 16, 6), (7, 10, 13, 10), (7, 14, 11, 14)),
    "打开": ((2, 15, 2, 4, 8, 4, 10, 6, 16, 6, 16, 9), (2, 16, 5, 9, 18, 9, 15, 16, 2, 16)),
    "保存": ((3, 3, 14, 3, 17, 6, 17, 17, 3, 17, 3, 3), (7, 3, 7, 8, 13, 8, 13, 3), (7, 17, 7, 12, 13, 12, 13, 17)),
    "展开": ((5, 8, 10, 13, 15, 8),),
    "工具": ((6, 3, 14, 3, 14, 9, 17, 12, 3, 12, 6, 9, 6, 3), (10, 12, 10, 18)),
}


@lru_cache(maxsize=96)
def line_icon(name: str, color: str, selected: str = "") -> QIcon:
    """生成主窗口用的小图标，选中及按下时不让平台自动套用蓝色滤镜。"""
    icon = QIcon()
    for ink in {color, selected} - {""}:
        pixmap = QPixmap(60, 60)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.scale(3, 3)
        painter.setPen(QPen(QColor(ink), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if name == "状态":
            painter.setBrush(QColor(ink))
            painter.drawEllipse(QRectF(6, 6, 8, 8))
        else:
            for line in _LINES.get(name, _LINES["工具"]):
                points = [QPointF(x, y) for x, y in zip(line[::2], line[1::2])]
                painter.drawPolyline(QPolygonF(points))
        painter.end()
        if ink == color:
            icon.addPixmap(pixmap)
        if ink == selected:
            icon.addPixmap(pixmap, QIcon.Selected)
            icon.addPixmap(pixmap, QIcon.Normal, QIcon.On)
    return icon


def resource_roots() -> list[str]:
    """按优先级列出可能存放资源的目录。"""
    roots: list[str] = []
    bundle = getattr(sys, "_MEIPASS", "")
    if bundle:
        roots.append(bundle)
    if getattr(sys, "frozen", False):
        roots.append(os.path.dirname(os.path.abspath(sys.executable)))
    roots.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    roots.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    return roots


def resource_path(relative: str) -> str:
    """找一个存在的资源路径；都找不到就返回第一个候选（便于报错时显示期望位置）。"""
    candidates = [os.path.join(root, relative) for root in resource_roots()]
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]


def app_icon() -> QIcon | None:
    """程序图标。找不到就返回 None（界面照常可用，只是没有图标）。"""
    global _cached
    if _cached is not None:
        return _cached if not _cached.isNull() else None

    for relative in (ICON_RELATIVE, ICON_FALLBACK):
        path = resource_path(relative)
        if os.path.exists(path):
            icon = QIcon(path)
            if not icon.isNull():
                _cached = icon
                return icon
    _cached = QIcon()
    return None


def app_pixmap(size: int = 64) -> QPixmap | None:
    """取某个尺寸的图标位图（"关于"对话框里显示用）。"""
    global _cached_pixmap
    icon = app_icon()
    if icon is None:
        return None
    if _cached_pixmap is None or _cached_pixmap.isNull():
        _cached_pixmap = icon.pixmap(256, 256)
    return icon.pixmap(size, size)
