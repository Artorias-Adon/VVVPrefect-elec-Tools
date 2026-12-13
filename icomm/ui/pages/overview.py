"""主页示意图。

用工程里的 ``DiagramDef`` 数据渲染电气主回路图：
* 节点用内置图元库画（电网/断路器/变压器/整流/DC-DC/母线/电容/负载/仪表/DSP…）；
* 连线的 ac / dc / signal 三种线型区分交直流与信号；
* 节点可点击 -> 跳到对应设备详情或页面；
* 节点可以绑定实时点号，直接把当前值叠在图上（母线电压这类最实用）；
* 也可以挂一张 SVG 底图（现场 CAD 导出的图），再在 ``hotspots`` 里标可点击区域。

坐标全部是 0~1 归一化，换分辨率/缩放都不用改图。
"""

from __future__ import annotations

import math
import os
from html import escape

from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap, QPolygonF, QRegion
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ...core.models import DiagramDef, DiagramHotspot, DiagramNode, Project
from .. import theme
from ..widgets import ElidedLabel

try:  # SVG 底图是可选功能，缺 QtSvg 也不该影响程序启动
    from PySide6.QtSvg import QSvgRenderer

    _HAS_SVG = True
except Exception:  # pragma: no cover
    QSvgRenderer = None  # type: ignore[assignment]
    _HAS_SVG = False


def _wire_pen(style: str) -> QPen:
    if style == "signal":
        return QPen(QColor(theme.WIRE_SIGNAL), 1.6, Qt.DashLine)
    return QPen(QColor({"ac": theme.WIRE_AC, "dc": theme.WIRE_DC}.get(style, theme.WIRE_SIGNAL)), 2.2)


def _quality(quality: str) -> tuple[str, str, str]:
    return {
        "good": ("", "正常", theme.TEXT),
        "missing": ("", "暂无数据", theme.TEXT_DIM),
        "stale": ("旧", "过期", theme.QUALITY_STALE),
        "uncertain": ("?", "不确定", theme.QUALITY_UNCERTAIN),
    }.get(quality, ("!", "无效", theme.QUALITY_BAD))


class DiagramCanvas(QWidget):
    """示意图绘制区（支持缩放、拖拽、点击、悬停高亮）。"""

    nodeActivated = Signal(str, str)  # (action, target)
    nodeMoved = Signal(str, float, float)  # (节点 id, x, y)　仅编辑模式下发出
    zoomChanged = Signal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.diagram = DiagramDef()
        self.values: dict[str, tuple] = {}   # 点号 -> (值, 质量)
        self._by_point: dict[str, list[DiagramNode]] = {}
        self._wires = None
        self._layout_key = None
        self._areas: dict[str, QRectF] = {}
        self._covered: dict[str, list[QRectF]] = {}
        self.scale = 1.0
        self.offset = QPointF(0.0, 0.0)
        self._drag_from: QPointF | None = None
        self._hover: str = ""
        self._alarm_badges = {}
        self._svg = None
        self._svg_path = ""
        #: 编辑模式：拖动节点会直接改坐标并发 nodeMoved（主页面保持只读）
        self.editable = False
        self._moving: str = ""
        #: 点位显示名（``{点号: 标题}``），画"模块下面那几行"时用
        self.point_titles: dict[str, str] = {}
        #: 右键菜单能做的动作（没接就当只读预览：只给"编辑图元""复位视图"）
        self.write_value = None      # (点号, 值) -> None
        self.engine_running = None   # () -> bool
        self.active_faults = None    # ([设备名]) -> list[dict]
        self.open_editor = None      # () -> None
        self.node_changed = None     # () -> None　改了图元定义（工程变脏）
        self.setMinimumHeight(420)
        self.setMouseTracking(True)

    def actions_ready(self) -> bool:
        """有没有接上"操作类"回调（主页面接了，编辑工具里的预览不接）。"""
        return self.write_value is not None or self.active_faults is not None

    def set_actions(
        self,
        write_value=None,
        engine_running=None,
        active_faults=None,
        open_editor=None,
        node_changed=None,
    ) -> None:
        self.write_value = write_value
        self.engine_running = engine_running
        self.active_faults = active_faults
        self.open_editor = open_editor
        self.node_changed = node_changed

    def set_alarm_badges(self, grouped) -> None:
        if grouped != self._alarm_badges:
            old = self._alarm_badges
            self._alarm_badges = grouped
            self._refresh_nodes(
                node for node in self.diagram.nodes
                if any(old.get(name) != grouped.get(name) for name in node.devices)
            )

    def _badge(self, node: DiagramNode, area: QRectF):
        devices = [name for name in node.devices if self._alarm_badges.get(name)]
        levels = [level for name in devices for level in self._alarm_badges[name]]
        level = "critical" if "critical" in levels else "warning"
        target = next((name for name in devices if level in self._alarm_badges[name]),
                      devices[0] if devices else "")
        width = min(area.width() - 4, 18 + 7 * (len(str(len(levels))) - 1))
        return QRectF(area.right() - width - 2, area.top() + 2, width, 16), target, len(levels), level

    def set_point_titles(self, titles: dict[str, str]) -> None:
        self.point_titles = dict(titles or {})

    # -------------------------------------------------- 数据

    def set_diagram(self, diagram: DiagramDef, base_dir: str = "") -> None:
        if diagram is not self.diagram:
            self.values.clear()
            self._alarm_badges = {}
        self.diagram = diagram or DiagramDef()
        self._index_points()
        self._layout_key = None
        self._wires = None
        self._svg = None
        self._svg_path = ""
        if self.diagram.svg_background:
            path = self.diagram.svg_background
            if not os.path.isabs(path) and base_dir:
                path = os.path.join(base_dir, path)
            if os.path.exists(path) and _HAS_SVG:
                renderer = QSvgRenderer(path)
                if renderer.isValid():
                    self._svg = renderer
                    self._svg_path = path
        self._hover = ""
        self._moving = ""
        self.reset_view()

    def _index_points(self) -> None:
        self._by_point.clear()
        for node in self.diagram.nodes:
            # 纯写入点不会影响图元外观。
            for pid in {node.value_point, node.state_point, *(item.point for item in node.values)}:
                if pid:
                    self._by_point.setdefault(pid, []).append(node)
        self.values = {pid: pair for pid, pair in self.values.items() if pid in self._by_point}

    def _paint_bounds(self, node: DiagramNode, area: QRectF) -> QRectF:
        extra = len(node.values) * self._row_height() if node.values else 0
        return area.adjusted(-2, -2, 2, 4 + extra)

    def _refresh_nodes(self, nodes) -> None:
        if not self.isVisible():
            return  # 再次显示时，Qt 会用缓存的最新数据重绘。
        dirty = QRegion()
        rect = QRectF(self.rect())
        for node in nodes:
            dirty |= self._paint_bounds(node, self._node_rect(node, rect)).toAlignedRect()
        if not dirty.isEmpty():
            self.update(dirty)

    def set_values(self, values: dict, *, tags: bool = False) -> None:
        changed = {}
        for pid in self._by_point.keys() & values.keys():
            item = values[pid]
            pair = (item.value, item.quality) if tags else item
            if self.values.get(pid) != pair:
                self.values[pid] = pair
                for node in self._by_point[pid]:
                    changed[node.id] = node
        if changed:
            self._refresh_nodes(changed.values())

    # -------------------------------------------------- 几何

    def _content_rect(self, rect: QRectF) -> QRectF:
        """把 0~1 归一化坐标映射到控件矩形。"""
        margin = 16.0
        base = QRectF(
            rect.left() + margin,
            rect.top() + margin,
            max(10.0, rect.width() - margin * 2),
            max(10.0, rect.height() - margin * 2),
        )
        return base

    def _node_rect(self, node: DiagramNode, rect: QRectF) -> QRectF:
        origin, width, height = self._content_metrics(rect)
        return QRectF(
            origin.x() + node.x * width,
            origin.y() + node.y * height,
            max(24.0, node.w * width),
            max(20.0, node.h * height),
        )

    def _content_metrics(self, rect: QRectF) -> tuple[QPointF, float, float]:
        """返回（内容原点, 宽, 高）：把 0~1 归一化坐标映射到控件上的那套换算。"""
        base = self._content_rect(rect)
        width = base.width() * self.scale
        height = base.height() * self.scale
        origin = QPointF(
            base.left() + self.offset.x() + (base.width() - width) / 2,
            base.top() + self.offset.y() + (base.height() - height) / 2,
        )
        return origin, width, height

    def normalized(self, position: QPointF) -> tuple[float, float]:
        """控件坐标 -> 0~1 归一化内容坐标（编辑时用来算新位置）。"""
        origin, width, height = self._content_metrics(QRectF(self.rect()))
        return (
            (position.x() - origin.x()) / max(1.0, width),
            (position.y() - origin.y()) / max(1.0, height),
        )

    def move_node(self, node: DiagramNode, ratio_x: float, ratio_y: float) -> None:
        """按"节点中心落在 (ratio_x, ratio_y)"放置节点，并夹在画面内。"""
        node.x = round(min(max(0.0, ratio_x - node.w / 2), max(0.0, 1.0 - node.w)), 4)
        node.y = round(min(max(0.0, ratio_y - node.h / 2), max(0.0, 1.0 - node.h)), 4)
        self._layout_key = None
        self.update()
        self.nodeMoved.emit(node.id, node.x, node.y)

    # -------------------------------------------------- 交互

    def mousePressEvent(self, event) -> None:  # noqa: item2
        if self.editable and event.buttons() & Qt.LeftButton:
            node_id = self._hit_test(event.position())
            if node_id:
                # 编辑模式下抓住节点 = 移动它，而不是平移画面
                self._moving = node_id
                self._drag_from = None
                self.setCursor(Qt.SizeAllCursor)
                return
        self._drag_from = event.position()

    def mouseMoveEvent(self, event) -> None:  # noqa: item2
        if self._moving:
            node = self.diagram.node(self._moving)
            if node is not None and event.buttons() & Qt.LeftButton:
                ratio_x, ratio_y = self.normalized(event.position())
                self.move_node(node, ratio_x, ratio_y)
            return
        if self._drag_from is not None and event.buttons() & Qt.LeftButton:
            delta = event.position() - self._drag_from
            self.offset += delta
            self._drag_from = event.position()
            self.update()
            return
        hovered = self._hit_test(event.position())
        if hovered != self._hover:
            previous = self._hover
            self._hover = hovered
            cursor = Qt.ArrowCursor
            if hovered:
                cursor = Qt.SizeAllCursor if self.editable else Qt.PointingHandCursor
            self.setCursor(cursor)
            self._refresh_nodes(n for n in self.diagram.nodes if n.id in (previous, hovered))

    def leaveEvent(self, event) -> None:
        if self._hover:
            previous, self._hover = self._hover, ""
            self._refresh_nodes(n for n in self.diagram.nodes if n.id == previous)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: item2
        if self._moving:
            self._moving = ""
            self.setCursor(Qt.ArrowCursor if not self.editable else Qt.SizeAllCursor)
            return
        moved = (
            self._drag_from is not None
            and (event.position() - self._drag_from).manhattanLength() > 4
        )
        self._drag_from = None
        if moved:
            return
        node_id = self._hit_test(event.position())
        node = self.diagram.node(node_id) if node_id else None
        if node is not None and not self.editable:
            badge, target, _, _ = self._badge(node, self._node_rect(node, QRectF(self.rect())))
            if target and badge.contains(event.position()):
                self.nodeActivated.emit("alarm", target)
                return
        if node is not None and node.action and node.action != "none" and node.target:
            self.nodeActivated.emit(node.action, node.target)
            return
        hotspot = self._hit_hotspot(event.position())
        if hotspot is not None and hotspot.action != "none" and hotspot.target:
            self.nodeActivated.emit(hotspot.action, hotspot.target)

    def wheelEvent(self, event) -> None:  # noqa: item2
        self.zoom_by(1.1 if event.angleDelta().y() > 0 else 1 / 1.1)

    def zoom_by(self, factor: float) -> None:
        scale = min(3.0, max(0.4, self.scale * factor))
        if scale != self.scale:
            self.scale = scale
            self.zoomChanged.emit(self.scale)
            self.update()

    # -------------------------------------------------- 右键菜单

    def contextMenuEvent(self, event) -> None:  # noqa: item2
        """在图元上点右键：显示哪些量、合闸/分闸、看故障、去编辑。"""
        menu = self.build_context_menu(self.diagram.node(self._hit_test(event.pos())))
        menu.exec(event.globalPos())

    def build_context_menu(self, node: DiagramNode | None):
        """右键菜单（单独拿出来是为了能单测：QMenu.exec 在测试里没法点）。"""
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        if node is None:
            menu.addAction("复位视图", self.reset_view)
            if self.open_editor is not None:
                menu.addAction("编辑主回路图…", self.open_editor)
            return menu

        header = menu.addAction(f"【{node.label or node.id}】")
        header.setEnabled(False)
        menu.addSeparator()
        menu.addAction("模块下面显示哪些量（电压 / 电流 / 功率…）…", lambda: self.edit_node_values(node))

        state = self.switch_state(node)
        if node.switch_point:
            text = "合闸" if state else ("分闸" if state is False else "状态未知（读不到状态点）")
            info = menu.addAction(f"当前开关状态：{text}")
            info.setEnabled(False)
            running = self._engine_running()
            close_action = menu.addAction("合闸")
            close_action.setEnabled(running)
            close_action.triggered.connect(lambda _checked=False: self.operate_switch(node, True))
            open_action = menu.addAction("分闸")
            open_action.setEnabled(running)
            open_action.triggered.connect(lambda _checked=False: self.operate_switch(node, False))
            if not running:
                for action in (close_action, open_action):
                    action.setToolTip("先启动采集才能写值")
        menu.addAction("设置开关操作点…", lambda: self.edit_node_switch(node))

        fault_count = len(self._faults_of(node))
        fault_text = f"故障信息（{fault_count} 条未复位）" if fault_count else "故障信息"
        menu.addAction(fault_text, lambda: self.show_node_faults(node))

        menu.addSeparator()
        if node.action and node.action != "none" and node.target:
            menu.addAction(
                "打开绑定的设备 / 页面",
                lambda: self.nodeActivated.emit(node.action, node.target),
            )
        if self.open_editor is not None:
            menu.addAction("编辑主回路图…", self.open_editor)
        menu.addAction("复位视图", self.reset_view)
        return menu

    # -------------------------------------------------- 右键动作

    def _engine_running(self) -> bool:
        if self.engine_running is None:
            return False
        try:
            return bool(self.engine_running())
        except Exception:
            return False

    def _faults_of(self, node: DiagramNode) -> list[dict]:
        if self.active_faults is None:
            return []
        try:
            return list(self.active_faults(node.devices) or [])
        except Exception:
            return []

    def _all_points(self) -> list[tuple[str, str]]:
        entries = [(pid, title or pid) for pid, title in self.point_titles.items()]
        return sorted(entries, key=lambda item: item[1])

    def edit_node_values(self, node: DiagramNode) -> None:
        from PySide6.QtWidgets import QDialog

        from ..dialogs.node_actions import NodeValuesDialog
        from ..dialogs.sizing import fit_to_available_screen

        dialog = NodeValuesDialog(node, self._all_points(), self)
        fit_to_available_screen(dialog)
        if dialog.exec() != QDialog.Accepted:
            return
        node.values = dialog.values()
        self._node_edited()

    def edit_node_switch(self, node: DiagramNode) -> None:
        from PySide6.QtWidgets import QDialog

        from ..dialogs.node_actions import NodeSwitchDialog
        from ..dialogs.sizing import fit_to_available_screen

        dialog = NodeSwitchDialog(node, self._all_points(), self)
        fit_to_available_screen(dialog)
        if dialog.exec() != QDialog.Accepted:
            return
        dialog.apply_to(node)
        self._node_edited()

    def operate_switch(self, node: DiagramNode, closed: bool) -> None:
        if self.write_value is None:
            return
        question = QMessageBox(self)
        question.setWindowTitle("开关操作确认")
        question.setIcon(QMessageBox.Question)
        question.setText(
            f"确认对「{node.label or node.id}」执行{'合闸' if closed else '分闸'}？"
        )
        question.setInformativeText(
            f"写入 {node.switch_point} = {node.switch_on if closed else node.switch_off:g}"
        )
        question.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        question.setDefaultButton(QMessageBox.No)
        if question.exec() != QMessageBox.Yes:
            return
        try:
            self.write_value(node.switch_point, node.switch_on if closed else node.switch_off)
        except Exception as exc:  # 写值通道自己会弹提示，这里只兜意外
            QMessageBox.warning(self, "写入失败", str(exc))

    def show_node_faults(self, node: DiagramNode) -> None:
        from ..dialogs.node_actions import FaultInfoDialog
        from ..dialogs.sizing import fit_to_available_screen

        rows = self._faults_of(node)
        dialog = FaultInfoDialog(node.label or node.id, rows, node.devices, self)
        fit_to_available_screen(dialog)
        dialog.exec()

    def _node_edited(self) -> None:
        self._index_points()
        self._layout_key = None
        self.update()
        if self.node_changed is not None:
            try:
                self.node_changed()
            except Exception:
                pass

    def reset_view(self) -> None:
        self.scale = 1.0
        self.offset = QPointF(0.0, 0.0)
        self.zoomChanged.emit(self.scale)
        self.update()

    def _hit_test(self, position: QPointF) -> str:
        rect = QRectF(self.rect())
        for node in reversed(self.diagram.nodes):
            if self._node_rect(node, rect).contains(position):
                return node.id
        return ""

    def _hit_hotspot(self, position: QPointF) -> DiagramHotspot | None:
        base = self._content_rect(QRectF(self.rect()))
        for hotspot in self.diagram.hotspots:
            area = QRectF(
                base.left() + hotspot.x * base.width(),
                base.top() + hotspot.y * base.height(),
                hotspot.w * base.width(),
                hotspot.h * base.height(),
            )
            if area.contains(position):
                return hotspot
        return None

    # -------------------------------------------------- 绘制

    def paintEvent(self, event) -> None:  # noqa: item2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect())
        painter.fillRect(rect, QColor(theme.CANVAS_BG))
        if self._svg is not None:
            self._svg.render(painter, rect)
        if not self.diagram.nodes and self._svg is None:
            painter.setPen(QColor(theme.TEXT_DIM))
            painter.drawText(rect, Qt.AlignCenter, "暂无主回路图")
            return

        self._prepare_layout(rect)
        if self._wires is not None:
            painter.drawPixmap(0, 0, self._wires)
        region = event.region()
        for node in self.diagram.nodes:
            area = self._areas[node.id]
            if region.intersects(self._paint_bounds(node, area).toAlignedRect()):
                self._draw_node(painter, node, area)

    def _prepare_layout(self, rect: QRectF) -> None:
        # 实时数值、悬停和告警变化不影响布局，复用坐标和透明连线层。
        dpr = self.devicePixelRatioF()
        key = (self.size(), dpr, self.scale, self.offset.x(), self.offset.y(),
               theme.WIRE_AC, theme.WIRE_DC, theme.WIRE_SIGNAL, theme.CANVAS_BG,
               theme.TEXT_DIM, self.font())
        if key == self._layout_key:
            return
        self._areas = {node.id: self._node_rect(node, rect) for node in self.diagram.nodes}
        self._covered.clear()
        occupied = QRegion()
        for nid, area in reversed(self._areas.items()):
            if occupied.intersects(area.toAlignedRect()):
                # 只检查后画且确实遮挡文字的卡片。
                later = []
                for other in reversed(self._areas.values()):
                    if other is area:
                        break
                    overlap = area.intersected(other)
                    if overlap.height() > area.height() * 0.15 and overlap.width() < area.width() * 0.55:
                        later.append(other)
                self._covered[nid] = later
            occupied |= area.toAlignedRect()
        self._wires = None
        if self.diagram.links:
            self._wires = QPixmap(self.size() * dpr)
            self._wires.setDevicePixelRatio(dpr)
            self._wires.fill(Qt.transparent)
            with QPainter(self._wires) as wires:
                wires.setRenderHint(QPainter.Antialiasing)
                self._draw_links(wires, self._areas)
        self._layout_key = key

    @staticmethod
    def _route(a: QRectF, b: QRectF, areas: dict[str, QRectF], extras: bool = False) -> list[QPointF]:
        """从边框接到边框。共列的跨行支路绕开中间的图元（如 SST 的计量单元）。"""
        start, end = a.center(), b.center()
        dx, dy = end.x() - start.x(), end.y() - start.y()
        if abs(dy) < min(a.height(), b.height()) * 0.25:
            start.setY((start.y() + end.y()) / 2)
            end.setY(start.y())
            dy = 0
        elif abs(dx) < min(a.width(), b.width()) * 0.25:
            start.setX((start.x() + end.x()) / 2)
            end.setX(start.x())
            dx = 0
        if not dx and not dy:
            return []

        def edge(box: QRectF, point: QPointF, toward: QPointF) -> QPointF:
            dx, dy = toward.x() - point.x(), toward.y() - point.y()
            distance = min(box.width() / (2 * abs(dx)) if dx else math.inf,
                           box.height() / (2 * abs(dy)) if dy else math.inf)
            return point + QPointF(dx, dy) * distance

        first, last = edge(a, start, end), edge(b, end, start)
        if (last.x() - first.x()) * dx + (last.y() - first.y()) * dy <= 0:
            return []
        if extras and dx and abs(dy) > (a.height() + b.height()) / 2:
            # 斜向接入带附加读数的节点时，避开读数正下方的中线。
            upper, lower = (a, b) if dy > 0 else (b, a)
            right = lower.center().x() > upper.center().x()
            x = upper.right() - 8 if right else upper.left() + 8
            port = QPointF(x, upper.bottom())
            other = edge(lower, lower.center(), port)
            return [port, other] if upper is a else [other, port]
        if not dx:
            x = first.x()
            upper, lower = sorted((first.y(), last.y()))
            blockers = [r for r in areas.values() if r.left() <= x <= r.right()
                        and upper < r.center().y() < lower]
            if blockers or extras:
                # 让源端和目标端从同一侧进出，避免和中轴上的另一条线重合。
                side = max(r.right() for r in (a, b, *blockers)) + 13
                # 同行还可能有紧邻的设备，例如配电柜示例中的水泵。
                for r in sorted(areas.values(), key=QRectF.left):
                    if r.top() < lower and r.bottom() > upper and r.left() - 3 < side < r.right() + 3:
                        side = r.right() + 13
                # 连续两段的出线口和入线口分开，避免看成旁路。
                y1 = start.y() + math.copysign(a.height() / 5, dy)
                y2 = end.y() - math.copysign(b.height() / 5, dy)
                return [QPointF(a.right(), y1), QPointF(side, y1),
                        QPointF(side, y2), QPointF(b.right(), y2)]
        return [first, last]

    def _draw_links(self, painter: QPainter, areas: dict[str, QRectF]) -> None:
        painter.setFont(self._font(11))
        metrics = QFontMetricsF(painter.font())
        extras = {node.id for node in self.diagram.nodes if node.values}
        for link in self.diagram.links:
            a, b = areas.get(link.source), areas.get(link.target)
            if a is None or b is None:
                continue
            above = link.source if a.top() < b.top() else link.target
            points = self._route(a, b, areas, above in extras)
            if not points:
                continue
            pen = _wire_pen(link.style)
            painter.setPen(pen)
            painter.drawPolyline(QPolygonF(points))
            line = QLineF(points[-2], points[-1])
            size = min(9.0, line.length() * 0.65)
            unit = line.unitVector().p2() - line.p1()
            tip = line.p2() - unit * 1.2
            base = tip - unit * size
            wing = QPointF(unit.y(), -unit.x()) * size * 0.52
            painter.setBrush(pen.color())
            painter.setPen(Qt.NoPen)
            painter.drawPolygon(QPolygonF([tip, base + wing, base - wing]))

            if link.label:
                mid = line.center()
                width = metrics.horizontalAdvance(link.label) + 6
                height = metrics.height() + 1
                if abs(line.dy()) > abs(line.dx()):
                    box = QRectF(mid.x() + 5, mid.y() - height / 2, width, height)
                else:
                    bottom = mid.y() - 6
                    if abs(line.dx()) < width + 2:
                        bottom = min(a.top(), b.top()) - 3
                    box = QRectF(mid.x() - width / 2, bottom - height, width, height)
                alternate = QRectF(mid.x() - width / 2, mid.y() + 6, width, height)
                left = QRectF(mid.x() - width - 6, mid.y() + 6, width, height)
                for candidate in (box, alternate, left):
                    if not any(r.intersects(candidate) for r in areas.values()):
                        painter.fillRect(candidate, QColor(theme.CANVAS_BG))
                        painter.setPen(QColor(theme.TEXT_DIM))
                        painter.drawText(candidate, Qt.AlignCenter, link.label)
                        break

    def _font(self, size: int, bold: bool = False) -> QFont:
        font = self.font()
        font.setPixelSize(round(size * max(0.85, min(1.55, math.sqrt(self.scale)))))
        font.setBold(bold)
        return font

    def _row_height(self) -> int:
        return math.ceil(QFontMetricsF(self._font(12, True)).height()) + 2

    def _reading(self, pid: str, decimals: int, unit: str) -> tuple[str, str]:
        value, quality = self.values.get(pid, (None, "missing"))
        if value is None:
            number = "—"
            if quality == "good":
                quality = "missing"
        else:
            try:
                number = f"{float(value):.{max(0, decimals)}f}"
            except (ValueError, TypeError):
                number = str(value)
        return (f"{number} {unit}" if unit else number), quality

    def event(self, event) -> bool:
        if event.type() == QEvent.ToolTip:
            node = self.diagram.node(self._hit_test(event.pos()))
            if node:
                lines = [node.label, node.sub_label, node.description]

                def add_value(pid, label, decimals, unit):
                    text, quality = self._reading(pid, decimals, unit)
                    lines.append(f"{label or self._point_label(pid)}  {text} · {_quality(quality)[1]}")

                if node.value_point:
                    add_value(node.value_point, "", node.decimals, node.unit)
                for item in node.values:
                    add_value(item.point, item.label, item.decimals, item.unit)
                if node.state_point:
                    add_value(node.state_point, "", 0, "")
                for link in self.diagram.links:
                    if link.label and link.source == node.id:
                        target = self.diagram.node(link.target)
                        if target:
                            lines.append(f"{link.label} → {target.label or target.id}")
                if node.action and node.action != "none" and node.target:
                    lines.append(f"打开 {node.target}")
                QToolTip.showText(event.globalPos(), "<qt>" + "<br>".join(
                    escape(s) for s in lines if s) + "</qt>", self)
                return True
        return super().event(event)

    @staticmethod
    def _text(painter: QPainter, area: QRectF, text: str, font: QFont,
              color: str, *, reading: bool = False, unit: str = "") -> None:
        """标题可省略，数值绝不截成另一读数。空间不足时悬停查看全文。"""
        if area.isEmpty() or not text:
            return
        metrics = QFontMetricsF(font)
        while font.pixelSize() > 10 and (metrics.height() > area.height() + 1
                                        or metrics.horizontalAdvance(text) > area.width()):
            font.setPixelSize(font.pixelSize() - 1)
            metrics = QFontMetricsF(font)
        advance = metrics.horizontalAdvance(text)
        if advance > area.width() and reading and advance < area.width() * 1.25:
            font.setStretch(max(80, int(92 * area.width() / advance)))
            metrics = QFontMetricsF(font)
            advance = metrics.horizontalAdvance(text)
        if advance > area.width():
            text = "…" if reading else metrics.elidedText(text, Qt.ElideRight, area.width())
        elif unit and font.pixelSize() >= 13:
            # 单位跟随数值基线，次一级字号；非正常质量整行保留状态色。
            number = text[:-len(unit)]
            small = QFont(font)
            small.setBold(False)
            small.setPixelSize(font.pixelSize() - 2)
            width = metrics.horizontalAdvance(number)
            x = area.center().x() - (width + QFontMetricsF(small).horizontalAdvance(unit)) / 2
            y = area.center().y() + (metrics.ascent() - metrics.descent()) / 2
            painter.setPen(QColor(color))
            painter.setFont(font)
            painter.drawText(QPointF(x, y), number)
            painter.setFont(small)
            painter.setPen(QColor(theme.TEXT_DIM if color == theme.TEXT else color))
            painter.drawText(QPointF(x + width, y), unit)
            return
        painter.setFont(font)
        painter.setPen(QColor(color))
        painter.drawText(area, Qt.AlignCenter | Qt.TextSingleLine, text)

    def _draw_node(self, painter: QPainter, node: DiagramNode, area: QRectF) -> None:
        color = QColor(node.color or theme.ACCENT)
        state = self.switch_state(node)
        if state is not None:
            quality = self.values[node.state_point][1]
            color = QColor((theme.QUALITY_GOOD if state else theme.QUALITY_STALE)
                           if quality == "good" else _quality(quality)[2])
        clickable = node.action and node.action != "none" and node.target
        hover = node.id == self._hover and (clickable or self.actions_ready() or self.editable)
        border = QColor(theme.BORDER)
        if clickable or state is not None:
            border = QColor(color)
            border.setAlpha(140)
        painter.setPen(QPen(color if hover else border, 2 if hover else 1))
        painter.setBrush(QColor(theme.NODE_BG))
        painter.drawRoundedRect(area, 6, 6)

        box = area.adjusted(4, 2, -4, -2)
        badge, target, count, level = self._badge(node, area)
        if target:
            fill = QColor(theme.ALARM_LEVELS[level])
            painter.setPen(Qt.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(badge, 5, 5)
            self._text(painter, badge, str(count), self._font(11, True),
                       "#111827" if fill.lightnessF() > 0.55 else "#ffffff")
            if box.height() >= 54:
                box.setTop(badge.bottom())
            else:
                box.setRight(badge.left() - 1)
        elif clickable and box.height() >= 45 and box.width() >= 74:
            # 有跳转目标的图元用角标提示，报警数字优先。
            p = area.topRight() + QPointF(-7, 7)
            painter.setPen(QPen(color, 1.5))
            painter.drawPolyline(QPolygonF([p - QPointF(6, 0), p, p + QPointF(0, 6)]))
            painter.drawLine(p, p + QPointF(-6, 6))

        # 旧图纸可能有局部遮挡；给后画的邻居让出文字区域，不动节点和命中范围。
        for other in self._covered.get(node.id, ()):
            if other.left() <= area.left():
                box.setLeft(max(box.left(), other.right() + 2))
            elif other.right() >= area.right():
                box.setRight(min(box.right(), other.left() - 2))
        title = self._font(14, True)
        sub = self._font(12)
        value = self._font(17, True)
        title_h = math.ceil(QFontMetricsF(title).height()) if node.label else 0
        value_h = math.ceil(QFontMetricsF(value).height()) if node.value_point else 0
        sub_h = math.ceil(QFontMetricsF(sub).height()) if node.sub_label else 0
        if box.height() < title_h + value_h + sub_h + (24 if node.symbol != "text" else 0):
            sub_h = 0
        if value_h and box.height() < title_h + value_h:
            title_h = int(box.height() * 0.46) if box.height() >= 25 else 0
            value_h = box.height() - title_h
        text_h = title_h + sub_h + value_h
        space = box.height() - text_h
        if not value_h and box.width() < 24 and node.symbol != "text":
            self._draw_symbol(painter, box, node.symbol, color)
            title_h = sub_h = 0
        elif node.symbol != "text" and space >= 16:
            self._draw_symbol(painter, QRectF(box.x(), box.y(), box.width(), space - 2),
                              node.symbol, color)
            box.setTop(box.top() + space)
        elif (node.symbol != "text" and box.width() >= 82
              and QFontMetricsF(self._font(11, True)).horizontalAdvance(node.label) < box.width() * 0.7):
            width = min(40, box.width() * 0.26)
            self._draw_symbol(painter, QRectF(box.x(), box.y(), width, box.height()), node.symbol, color)
            box.setLeft(box.left() + width + 2)
        y = box.y() + max(0, (box.height() - text_h) / 2)
        if title_h:
            self._text(painter, QRectF(box.x(), y, box.width(), min(title_h, box.height())),
                       node.label, title, theme.TEXT)
            y += title_h
        if sub_h:
            self._text(painter, QRectF(box.x(), y, box.width(), sub_h), node.sub_label, sub, theme.TEXT_DIM)
            y += sub_h
        if value_h:
            text, quality = self._reading(node.value_point, node.decimals, node.unit)
            marker, _, ink = _quality(quality)
            self._text(painter, QRectF(box.x(), y, box.width(), value_h),
                       f"{marker} {text}".strip(), value, ink, reading=True, unit=node.unit)
        if node.values:
            self._draw_extra_values(painter, node, area, self._areas)

    def _draw_extra_values(self, painter: QPainter, node: DiagramNode, area: QRectF, areas: dict) -> None:
        # 保留原坐标，附加值只占用图元下方的空白。
        height = self._row_height()
        box = QRectF(area.x(), area.bottom() + 3, area.width(), height * len(node.values))
        for other in areas.values():
            if box.intersects(other):
                if other.top() > box.top():
                    box.setBottom(other.top() - 2)
                elif other.left() <= box.left():
                    box.setLeft(other.right() + 2)
                else:
                    box.setRight(other.left() - 2)
        if box.isEmpty():
            return
        height = min(height, box.height() / len(node.values))
        if height < 13:
            return
        # 给入线箭头留出两侧空间，避免整行底色抹掉箭翼。
        if box.width() >= 95:
            box.adjust(14, 0, -14, 0)
        painter.fillRect(box, QColor(theme.CANVAS_BG))
        for index, item in enumerate(node.values):
            line = QRectF(box.x(), box.y() + index * height, box.width(), height)
            label = item.label or self._point_label(item.point)
            text, quality = self._reading(item.point, item.decimals, item.unit)
            marker, _, ink = _quality(quality)
            reading = f"{marker} {text}".strip()
            self._text(painter, line, f"{label} {reading}",
                       self._font(12, True), ink, reading=True)

    def _point_label(self, pid: str) -> str:
        """点位显示名：外面给了 ``point_titles`` 就用它，否则用点号尾巴。"""
        title = self.point_titles.get(pid)
        if title:
            return title
        return str(pid).split(".", 1)[-1]

    # -------------------------------------------------- 开关状态

    def switch_state(self, node: DiagramNode) -> bool | None:
        """这个图元是"合"还是"分"；没配状态点 / 读不到值就返回 None。

        状态点常常是**位域**（遥信字：bit0 合位、bit1 分位……），所以支持
        ``state_bit`` 取某一位；没配位就按"值 == state_on"比较。
        """
        if not node.state_point:
            return None
        value, quality = self.values.get(node.state_point, (None, "bad"))
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return bool(value)
        if node.state_bit is not None and int(node.state_bit) >= 0:
            return bool((int(number) >> int(node.state_bit)) & 1)
        return abs(number - float(node.state_on)) < 1e-6

    def _draw_symbol(self, painter: QPainter, area: QRectF, symbol: str, color: QColor) -> None:
        if min(area.width(), area.height()) < 10:
            return
        painter.save()
        painter.setClipRect(area, Qt.IntersectClip)
        width, height = {
            "breaker": (34, 32), "meter": (37, 37), "motor": (37, 37),
            "battery": (31, 37), "transformer": (48, 44), "dsp": (46, 29),
            "bus": (58, 32), "capacitor": (52, 30), "load": (34, 28),
            "inverter": (52, 38), "rectifier": (52, 38), "dcdc": (52, 38),
        }.get(symbol, (58, 48))
        factor = min(area.width() / width, area.height() / height, 1.35 * math.sqrt(self.scale))
        painter.translate(area.center())
        painter.scale(factor, factor)
        self._paint_symbol(painter, symbol, color)
        painter.restore()

    @staticmethod
    def _paint_symbol(painter: QPainter, symbol: str, color: QColor) -> None:
        """图元在统一的局部坐标中绘制，等比缩放，避免小卡片变形。"""
        painter.setPen(QPen(color, max(1.8, 1.2 / painter.transform().m11()), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        cx, cy, width, height = 0., 0., 74., 44.
        area = QRectF(-29, -24, 58, 48)

        if symbol == "grid":
            painter.drawEllipse(QPointF(cx, cy), width * 0.3, width * 0.3)
            painter.drawPolyline(QPolygonF([
                QPointF(i, 7 * math.sin(i * math.pi / 14)) for i in range(-14, 15)
            ]))
        elif symbol == "transformer":
            radius = width * 0.16
            painter.drawEllipse(QPointF(cx - radius * 0.8, cy), radius, radius)
            painter.drawEllipse(QPointF(cx + radius * 0.8, cy), radius, radius)
            painter.drawLine(
                QPointF(cx - radius * 0.8, cy - radius), QPointF(cx - radius * 0.8, cy - radius - 8)
            )
            painter.drawLine(
                QPointF(cx + radius * 0.8, cy - radius), QPointF(cx + radius * 0.8, cy - radius - 8)
            )
        elif symbol == "breaker":
            painter.drawRect(QRectF(cx - width * 0.18, cy - height * 0.2, width * 0.36, height * 0.4))
            painter.drawLine(
                QPointF(cx - width * 0.18, cy + height * 0.2),
                QPointF(cx + width * 0.2, cy - height * 0.34),
            )
        elif symbol == "bus":
            painter.setPen(QPen(color, 4.0))
            painter.drawLine(
                QPointF(cx - width * 0.36, cy), QPointF(cx + width * 0.36, cy)
            )
            painter.setPen(QPen(color, 1.6))
            for offset in (-0.24, 0.0, 0.24):
                painter.drawLine(
                    QPointF(cx + width * offset, cy), QPointF(cx + width * offset, cy + height * 0.3)
                )
        elif symbol == "inductor":
            # 电感：四个半圆串在一条线上
            radius = 5.
            start = cx - radius * 4
            painter.drawLine(QPointF(-27, cy), QPointF(start, cy))
            painter.drawLine(QPointF(start + radius * 8, cy), QPointF(27, cy))
            for index in range(4):
                painter.drawArc(
                    QRectF(start + index * radius * 2, cy - radius, radius * 2, radius * 2),
                    0,
                    180 * 16,
                )
        elif symbol == "capacitor":
            gap = 6.0
            painter.setPen(QPen(color, 3.0))
            painter.drawLine(
                QPointF(cx - gap, cy - height * 0.28), QPointF(cx - gap, cy + height * 0.28)
            )
            painter.drawLine(
                QPointF(cx + gap, cy - height * 0.28), QPointF(cx + gap, cy + height * 0.28)
            )
            painter.setPen(QPen(color, 1.6))
            painter.drawLine(QPointF(-24, cy), QPointF(-gap, cy))
            painter.drawLine(QPointF(gap, cy), QPointF(24, cy))
        elif symbol in ("rectifier", "inverter", "dcdc"):
            painter.drawRect(QRectF(-24, -17, 48, 34))
            painter.drawLine(QPointF(-24, 17), QPointF(24, -17))
            for x, y, ac in ((-11, -7, symbol == "rectifier"), (11, 7, symbol == "inverter")):
                if ac:
                    painter.drawPolyline(QPolygonF([
                        QPointF(x + i, y + 3 * math.sin(i * math.pi / 7)) for i in range(-7, 8)
                    ]))
                else:
                    for dy in (-2, 2):
                        painter.drawLine(QPointF(x - 6, y + dy), QPointF(x + 6, y + dy))
        elif symbol == "battery":
            # 电池：长短线交替（长线为正）
            painter.setPen(QPen(color, 2.2))
            count = 3
            step = height * 0.28
            top = cy - step * (count - 1) / 2
            for index in range(count):
                y = top + index * step
                painter.drawLine(
                    QPointF(cx - width * 0.16, y), QPointF(cx + width * 0.16, y)
                )
                painter.setPen(QPen(color, 1.4))
                painter.drawLine(
                    QPointF(cx - width * 0.07, y + step * 0.4),
                    QPointF(cx + width * 0.07, y + step * 0.4),
                )
                painter.setPen(QPen(color, 2.2))
        elif symbol == "pv":
            # 光伏：斜放的面板 + 几条栅线
            panel = QPolygonF(
                [
                    QPointF(cx - width * 0.22, cy - height * 0.2),
                    QPointF(cx + width * 0.24, cy - height * 0.26),
                    QPointF(cx + width * 0.22, cy + height * 0.2),
                    QPointF(cx - width * 0.24, cy + height * 0.26),
                ]
            )
            painter.drawPolygon(panel)
            painter.setPen(QPen(color, 1.0))
            for ratio in (0.33, 0.66):
                left = QPointF(cx - width * 0.23, cy - height * 0.2 + height * 0.4 * ratio)
                right = QPointF(cx + width * 0.23, cy - height * 0.26 + height * 0.46 * ratio)
                painter.drawLine(left, right)
            painter.drawLine(QPointF(cx, cy - height * 0.23), QPointF(cx, cy + height * 0.23))
        elif symbol == "switch":
            # 隔离开关：一静一动的刀片
            painter.drawEllipse(QPointF(cx - width * 0.2, cy + height * 0.2), 2.4, 2.4)
            painter.drawEllipse(QPointF(cx + width * 0.2, cy + height * 0.2), 2.4, 2.4)
            painter.setPen(QPen(color, 2.0))
            painter.drawLine(
                QPointF(cx - width * 0.2, cy + height * 0.2),
                QPointF(cx + width * 0.12, cy - height * 0.16),
            )
        elif symbol == "fuse":
            painter.drawRect(
                QRectF(cx - width * 0.24, cy - height * 0.16, width * 0.48, height * 0.32)
            )
            painter.setPen(QPen(color, 1.4))
            painter.drawLine(
                QPointF(cx - width * 0.24, cy), QPointF(cx + width * 0.24, cy)
            )
        elif symbol == "filter":
            # LC 梯形滤波
            painter.setPen(QPen(color, 1.6))
            painter.drawLine(QPointF(cx - width * 0.26, cy), QPointF(cx - width * 0.14, cy))
            for index in range(3):
                x = cx - width * 0.14 + index * width * 0.14
                painter.drawArc(
                    QRectF(x, cy - height * 0.12, width * 0.14, height * 0.24), 0, 180 * 16
                )
            painter.drawLine(QPointF(cx + width * 0.12, cy), QPointF(cx + width * 0.26, cy))
            painter.drawLine(
                QPointF(cx, cy + height * 0.12), QPointF(cx, cy + height * 0.26)
            )
            painter.drawLine(
                QPointF(cx - width * 0.1, cy + height * 0.26),
                QPointF(cx + width * 0.1, cy + height * 0.26),
            )
        elif symbol == "resistor":
            painter.drawRect(
                QRectF(cx - width * 0.22, cy - height * 0.1, width * 0.44, height * 0.2)
            )
            painter.setPen(QPen(color, 1.4))
            painter.drawLine(QPointF(cx - width * 0.3, cy), QPointF(cx - width * 0.22, cy))
            painter.drawLine(QPointF(cx + width * 0.22, cy), QPointF(cx + width * 0.3, cy))
        elif symbol == "motor":
            painter.drawEllipse(QPointF(cx, cy), width * 0.22, width * 0.22)
            font = QFont()
            font.setPixelSize(14)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(
                QRectF(cx - width * 0.22, cy - 9, width * 0.44, 18), Qt.AlignCenter, "M"
            )
        elif symbol == "load":
            painter.drawRect(QRectF(cx - width * 0.16, cy - height * 0.26, width * 0.32, height * 0.52))
            painter.drawLine(QPointF(cx - width * 0.2, cy), QPointF(cx + width * 0.2, cy))
        elif symbol == "meter":
            painter.drawEllipse(QPointF(cx, cy), width * 0.22, width * 0.22)
            painter.drawLine(QPointF(cx, cy + width * 0.2), QPointF(cx + width * 0.14, cy - width * 0.12))
        elif symbol == "dsp":
            painter.drawRect(QRectF(cx - width * 0.2, cy - height * 0.24, width * 0.4, height * 0.48))
            painter.setPen(QPen(color, 1.2))
            for index in range(4):
                y = cy - height * 0.18 + index * height * 0.12
                painter.drawLine(QPointF(cx - width * 0.28, y), QPointF(cx - width * 0.2, y))
                painter.drawLine(QPointF(cx + width * 0.2, y), QPointF(cx + width * 0.28, y))
            font = QFont()
            font.setPixelSize(10)
            painter.setFont(font)
            painter.drawText(
                QRectF(cx - width * 0.2, cy - 7, width * 0.4, 14), Qt.AlignCenter, "DSP"
            )
        else:  # text 或未知图元
            if symbol == "text":
                # 文字标注节点：标题/副标题由卡片自己画，这里不要再把图元名写上
                return
            font = QFont()
            font.setPointSize(8)
            painter.setFont(font)
            painter.drawText(area, Qt.AlignCenter, symbol)


class _Legend(QWidget):
    """线型和数据质量直接取用画布的当前主题。"""

    def __init__(self) -> None:
        super().__init__()
        self.setStyleSheet("font-size: 12px;")
        self.setFixedHeight(self.fontMetrics().height() + 6)
        self.setToolTip("[旧] 过期　[?] 不确定　[!] 无效\n滚轮缩放，左键拖动画布，右键查看图元菜单")

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        x = 2
        y = self.height() / 2
        metrics = painter.fontMetrics()
        for style, label in (("ac", "交流"), ("dc", "直流"), ("signal", "信号")):
            painter.setPen(_wire_pen(style))
            painter.drawLine(QPointF(x, y), QPointF(x + 23, y))
            x += 30
            painter.setPen(QColor(theme.TEXT_DIM))
            painter.drawText(QRectF(x, 0, 80, self.height()), Qt.AlignVCenter, label)
            x += metrics.horizontalAdvance(label) + 18
        for quality in ("stale", "uncertain", "bad"):
            marker, label, color = _quality(quality)
            text = f"[{marker}] {label}"
            width = metrics.horizontalAdvance(text)
            if x + width > self.width():
                return
            painter.setPen(QColor(color))
            painter.drawText(QRectF(x, 0, width + 2, self.height()), Qt.AlignVCenter, text)
            x += width + 16
        hint = "右键 · 图元菜单"
        if self.width() - x > metrics.horizontalAdvance(hint):
            painter.setPen(QColor(theme.TEXT_DIM))
            painter.drawText(self.rect(), Qt.AlignRight | Qt.AlignVCenter, hint)


class OverviewPage(QWidget):
    """主页：示意图 + 简要说明。"""

    nodeActivated = Signal(str, str)

    def __init__(self, project: Project, base_dir: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project = project
        self.base_dir = base_dir

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # 工具栏可收窄，不能把带侧栏的主页撑出可见区域。
        toolbar = QWidget()
        toolbar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)
        self.title = ElidedLabel("")
        self.title.setStyleSheet(f"color: {theme.TEXT}; font-size: 14px; font-weight: 600;")
        bar.addWidget(self.title, 1)
        self.canvas = DiagramCanvas()
        self.canvas.setMinimumHeight(200)
        self.canvas.nodeActivated.connect(self._on_node)
        self.zoom_label = QLabel("100%")
        self.zoom_label.setAlignment(Qt.AlignCenter)
        self.zoom_label.setStyleSheet("font-size: 13px;")
        self.zoom_label.setToolTip("滚轮缩放 · 按住左键拖动画布")
        self.canvas.zoomChanged.connect(lambda scale: self.zoom_label.setText(f"{scale:.0%}"))
        self.zoom_buttons = []
        for label, factor, tip in (("−", 1 / 1.1, "缩小"), ("+", 1.1, "放大")):
            button = QPushButton(label)
            button.setAccessibleName(tip)
            button.setToolTip(tip)
            button.setStyleSheet("padding-left: 6px; padding-right: 6px; font-weight: bold;")
            button.setFixedWidth(max(30, button.sizeHint().height()))
            button.clicked.connect(lambda checked=False, f=factor: self.canvas.zoom_by(f))
            self.zoom_buttons.append(button)
            bar.addWidget(button)
            if factor < 1:
                bar.addWidget(self.zoom_label)
        self.reset = QPushButton("复位视图")
        self.reset.clicked.connect(self.canvas.reset_view)
        bar.addWidget(self.reset)
        self.edit_button = QPushButton("编辑图纸")
        self.edit_button.setToolTip("打开主回路图编辑器")
        self.edit_button.clicked.connect(self._edit)
        self.edit_button.hide()
        bar.addWidget(self.edit_button)
        root.addWidget(toolbar)
        root.addWidget(self.canvas, 1)
        self.legend = _Legend()
        root.addWidget(self.legend)
        self.set_project(project, base_dir)

    def _edit(self) -> None:
        if self.canvas.open_editor:
            self.canvas.open_editor()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_actions()

    def _fit_actions(self) -> None:
        # 窄屏优先保留复位。编辑入口和缩放仍可通过右键、滚轮使用。
        space = self.width() - 20 - self.title.minimumWidth() - self.reset.sizeHint().width() - 6
        space -= sum(button.width() + 6 for button in self.zoom_buttons)
        for button in self.zoom_buttons:
            button.setVisible(space >= 0)
        space -= self.zoom_label.sizeHint().width() + 12
        self.zoom_label.setVisible(space >= 0)
        self.edit_button.setVisible(self.canvas.open_editor is not None
                                    and space >= self.edit_button.sizeHint().width() + 50)

    def set_project(self, project: Project, base_dir: str = "") -> None:
        self.project = project
        if base_dir:
            self.base_dir = base_dir
        self.canvas.set_diagram(project.diagram, self.base_dir)
        self.canvas.set_point_titles(
            {
                f"{device.name}.{point.name}": point.title or point.name
                for device, point in project.iter_points()
            }
        )
        self.title.setText(project.diagram.title or "主回路示意图")
        self.legend.setVisible(bool(project.diagram.nodes))

    def bind_actions(
        self,
        write_value=None,
        engine_running=None,
        active_faults=None,
        open_editor=None,
        node_changed=None,
    ) -> None:
        """把主界面的右键菜单接到主窗口的能力上（写值 / 故障 / 打开编辑工具）。"""
        self.canvas.set_actions(
            write_value=write_value,
            engine_running=engine_running,
            active_faults=active_faults,
            open_editor=open_editor,
            node_changed=node_changed,
        )
        self._fit_actions()

    def set_values(self, values: dict) -> None:
        self.canvas.set_values(values, tags=True)

    def _on_node(self, action: str, target: str) -> None:
        self.nodeActivated.emit(action, target)
