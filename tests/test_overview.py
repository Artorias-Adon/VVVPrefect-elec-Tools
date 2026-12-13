"""主回路图的显示、点击和局部刷新。只使用内存中的示例工程。"""

from __future__ import annotations

import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from icomm.core import project
from icomm.core.models import DiagramDef, DiagramNode, DiagramValue
from icomm.core.tags import TagValue
from icomm.ui import theme
from icomm.ui.pages.overview import OverviewPage


class OverviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = OverviewPage(project.sst_project())
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.close)
        self.canvas = self.page.canvas
        self.node = self.canvas.diagram.node("dcbus")
        self.pid = self.node.value_point
        self.page.resize(1150, 620)
        self.page.show()
        self.app.processEvents()

    def test_hidden_unchanged_and_unbound_samples_do_not_schedule_paint(self):
        tag = TagValue(pid=self.pid, value=751.0, quality="good")
        with patch.object(self.canvas, "update") as update:
            self.page.set_values({"unrelated": object()})
            self.canvas.set_alarm_badges({"unrelated": ["critical"]})
            self.page.hide()
            self.page.set_values({self.pid: tag})
            update.assert_not_called()
            self.assertEqual(self.canvas.values, {self.pid: (751.0, "good")})
        self.page.show()
        self.app.processEvents()
        with patch.object(self.canvas, "update") as update:
            self.page.set_values({self.pid: tag})
            update.assert_not_called()
            tag.quality = "stale"
            self.page.set_values({self.pid: tag})
            update.assert_called_once()
            region = update.call_args.args[0]
            self.assertTrue(region.contains(self.canvas._areas["dcbus"].center().toPoint()))
            self.assertFalse(region.intersects(self.canvas._areas["grid"].toAlignedRect()))

    def test_only_changed_node_repaints_and_wires_are_reused(self):
        with patch.object(self.canvas, "_draw_node", wraps=self.canvas._draw_node) as draw, \
                patch.object(self.canvas, "_draw_links", wraps=self.canvas._draw_links) as wires:
            self.canvas.set_values({self.pid: (750, "good")})
            self.app.processEvents()
            self.assertEqual([c.args[1].id for c in draw.call_args_list], ["dcbus"])
            wires.assert_not_called()
            self.canvas.move_node(self.node, 0.5, 0.6)
            self.app.processEvents()
            wires.assert_called_once()
            self.assertEqual(self.canvas._hit_test(self.canvas._areas["dcbus"].center()), "dcbus")

    def test_reindex_after_edit_and_clear_on_replacement(self):
        self.node.values = [DiagramValue("extra", "电流", "A", 1)]
        self.node.switch_point = "command"
        self.canvas._node_edited()
        self.canvas.set_values({"extra": (2.0, "good"), "command": (1, "good")})
        self.assertEqual(self.canvas.values, {"extra": (2.0, "good")})
        self.canvas.set_alarm_badges({"old": ["warning"]})
        self.canvas.set_diagram(DiagramDef(nodes=[DiagramNode(id="new", value_point="extra")]))
        self.assertFalse(self.canvas.values)
        self.assertFalse(self.canvas._alarm_badges)

    def test_shared_reading_refreshes_both_nodes_including_extra_rows(self):
        self.page.set_project(project.grid_project())
        self.app.processEvents()
        bus = self.canvas.diagram.node("bus10")
        breaker = self.canvas.diagram.node("qf1")
        shared = breaker.values[0].point
        self.assertIn(shared, [item.point for item in bus.values])
        with patch.object(self.canvas, "update") as update:
            self.canvas.set_values({shared: (42, "good")})
            update.assert_called_once()
            region = update.call_args.args[0]
            for node in (bus, breaker):
                box = self.canvas._areas[node.id]
                self.assertTrue(region.contains(QPointF(box.center().x(), box.bottom() + 9).toPoint()))

    def test_cabinet_signal_does_not_pass_through_pump(self):
        self.page.set_project(project.sample_project())
        self.app.processEvents()
        areas = self.canvas._areas
        points = self.canvas._route(areas["n_meter"], areas["n_note"], areas)
        self.assertGreater(points[1].x(), areas["n_pump"].right())

    def test_reading_uses_quality_colour_even_when_value_is_present(self):
        # 检查最终绘制像素，避免数字颜色在画背景后被重置。
        self.canvas.set_diagram(DiagramDef(nodes=[
            DiagramNode(id="v", symbol="text", label="", x=0.2, y=0.25, w=0.6, h=0.5,
                        value_point="v", unit="V", decimals=1)
        ]))
        with patch.object(theme, "QUALITY_STALE", "#ef00aa"), patch.object(theme, "QUALITY_BAD", "#ff3300"):
            for quality, color in (("stale", theme.QUALITY_STALE), ("bad", theme.QUALITY_BAD),
                                   ("uncertain", theme.QUALITY_UNCERTAIN), ("good", theme.TEXT)):
                with self.subTest(quality=quality):
                    self.canvas.set_values({"v": (765.1, quality)})
                    image = self.canvas.grab().toImage()
                    mid = image.rect().center()
                    expected = QColor(color).getRgb()[:3]
                    self.assertTrue(any(
                        max(abs(a - b) for a, b in zip(image.pixelColor(x, y).getRgb(), expected)) < 35
                        for x in range(mid.x() - 35, mid.x() + 35)
                        for y in range(mid.y() - 12, mid.y() + 12)
                    ))

    def test_sst_arrow_stops_at_edge_and_branch_bypasses_meter(self):
        areas = self.canvas._areas
        a, b = areas["out"], areas["load"]
        points = self.canvas._route(a, b, areas)
        self.assertGreater(len(points), 2)
        self.assertEqual(points[-1].x(), b.right())
        self.assertGreater(points[1].x(), areas["meter"].right())
        signal = self.canvas._route(a, areas["meter"], areas)
        self.assertEqual(signal[-1].y(), areas["meter"].top())
        # 箭翼比线宽，且仍处于目标卡片外。
        image = self.canvas.grab().toImage()
        dpr = image.devicePixelRatio()
        tip = self.canvas._route(areas["grid"], areas["qf"], areas)[-1]
        ink = QColor(theme.WIRE_AC)
        self.assertTrue(any(
            image.pixelColor(round((tip.x() - dx) * dpr), round((tip.y() + dy) * dpr)) == ink
            for dx in range(7, 11) for dy in (2, 3)
        ))

    def test_narrow_toolbar_zoom_alarm_and_empty_project(self):
        edit = Mock()
        self.page.bind_actions(open_editor=edit)
        self.page.edit_button.click()
        edit.assert_called_once_with()
        self.page.resize(300, 360)
        self.app.processEvents()
        self.assertTrue(self.page.rect().contains(
            self.page.reset.mapTo(self.page, self.page.reset.rect().bottomRight())))
        self.canvas.zoom_by(9)
        self.assertEqual(self.page.zoom_label.text(), "300%")
        self.canvas.offset = QPointF(12, 8)
        self.page.reset.click()
        self.assertEqual(self.page.zoom_label.text(), "100%")
        self.assertEqual(self.canvas.offset, QPointF())
        target = self.node.devices[0]
        self.canvas.set_alarm_badges({target: ["critical"]})
        area = self.canvas._node_rect(self.node, QRectF(self.canvas.rect()))
        badge = self.canvas._badge(self.node, area)[0]
        self.assertTrue(area.contains(badge))
        activated = Mock()
        self.page.nodeActivated.connect(activated)
        QTest.mouseClick(self.canvas, Qt.LeftButton, pos=badge.center().toPoint())
        activated.assert_called_once_with("alarm", target)
        self.page.set_project(project.blank_project())
        self.assertTrue(self.page.legend.isHidden())
        self.assertFalse(self.canvas.grab().isNull())
