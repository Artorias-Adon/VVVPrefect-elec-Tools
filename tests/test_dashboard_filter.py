"""运行监视的搜索、响应式布局与刷新。离屏运行，不连接设备。"""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

from icomm.core.models import ChannelDef, DeviceDef, PointDef, Project
from icomm.core.tags import DeviceStatus, TagTable, TagValue
from icomm.ui.pages.dashboard import DashboardPage


def setUpModule():
    global app
    app = QApplication.instance() or QApplication([])


class DashboardFilterTest(unittest.TestCase):
    def setUp(self):
        def device(name):
            return DeviceDef(name, points=[
                PointDef("UA", label="电压 A", group="交流", address=101, path="0x181", unit="V"),
                PointDef("I", label="电流", group="交流", address=102, unit="A"),
                PointDef("UB", label="电压 B", group="交流", address=103, unit="V"),
                PointDef("mode", group="运行", codes="0:关,1:开"),
                PointDef("bits", group="运行", bits="0:就绪,1:启动"),
                PointDef("set", group="运行", writable=True, write_min=0, write_max=10),
                PointDef("wave", group="波形", display="wave"),
            ])

        self.project = Project(devices=[device("PCS1"), device("PCS2")])
        self.window = QWidget()
        layout = QVBoxLayout(self.window)
        self.nav = QPushButton("运行监视")
        layout.addWidget(self.nav)
        self.page = DashboardPage(self.project)
        layout.addWidget(self.page)
        self.window.resize(1280, 720)
        self.window.show()
        self.window.activateWindow()
        app.processEvents()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)

    def test_search_with_device_selection_and_live_hidden_cards(self):
        page = self.page
        rows = page.group_rows()
        page.search_box.setText("电压 pcs2 #103")
        self.assertEqual([pid for pid, w in page._items.items() if w.isVisible()], ["PCS2.UB"])
        self.assertIn("1 / 14", page.result_count.text())
        self.assertFalse(page._device_headings["PCS1"].isVisible())
        page.search_box.setText("pcs2 0X181")
        self.assertEqual([pid for pid, w in page._items.items() if w.isVisible()], ["PCS2.UA"])
        page.select_device("PCS1")
        self.assertTrue(page._empty.isVisible())
        page.on_tags({"PCS1.I": TagValue("PCS1.I", 11.5, "good")})
        page.search_box.clear()
        self.assertFalse(page._empty.isVisible())
        self.assertTrue(page._items["PCS1.I"].isVisible())
        self.assertEqual(page._items["PCS1.I"].value_label.text(), "11.50")
        self.assertEqual(page.group_rows(), rows)
        self.assertFalse(page._items["PCS2.I"].isVisible())

    def test_find_from_navigation_escape_and_hidden_page(self):
        page = self.page
        self.nav.setFocus()
        QTest.keyClick(self.nav, Qt.Key_F, Qt.ControlModifier)
        self.assertTrue(page.search_box.hasFocus())
        page.search_box.setText("交流 ua")
        QTest.keyClick(page.search_box, Qt.Key_Escape)
        self.assertEqual(page.search_box.text(), "")
        page.hide()
        self.nav.setFocus()
        QTest.keyClick(self.nav, Qt.Key_F, Qt.ControlModifier)
        self.assertTrue(self.nav.hasFocus())

    def test_filtered_drag_keeps_hidden_point_in_its_slot(self):
        page = self.page
        group = page.group_of("PCS1.I")
        page.search_box.setText("交流 电压")
        self.assertTrue(page.move_pid("PCS1.UB", "PCS1.UA"))
        self.assertFalse(page.move_pid("PCS1.UB", "PCS1.I"))
        page.search_box.clear()
        self.assertEqual(page.group_order(group), ["PCS1.UB", "PCS1.I", "PCS1.UA"])
        self.assertEqual(page._order[group], page.group_order(group))

    def test_badges_and_narrow_layout(self):
        page = self.page
        badge = page._badges["PCS1"]
        self.assertGreater(badge.width(), 0)
        page.on_device_state(DeviceStatus("PCS1", state="通信故障", error="超时"))
        self.assertIn("超时", badge.toolTip())
        rows = page.group_rows()
        self.window.resize(640, 480)
        app.processEvents()
        self.assertLess(page._group_columns[page.group_of("PCS1.I")], 4)
        self.assertEqual(page.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(page.group_rows(), rows)

    def test_same_tag_mutated_error_recovery_and_rebuild(self):
        page = self.page
        pid = "PCS1.UA"
        card = page._items[pid]
        self.assertIsNone(card._quality)
        tag = TagValue(pid, 42, "good")
        with patch.object(card, "set_value", wraps=card.set_value) as render:
            page.on_tags({pid: tag})
            tag.timestamp += 1
            page.on_tags({pid: tag})
            self.assertEqual(render.call_count, 1)
            for quality, error in [("stale", "超时"), ("bad", "超时"), ("bad", "断线"), ("good", "")]:
                tag.quality, tag.error = quality, error
                page.on_tags({pid: tag})
                self.assertEqual(card._quality, quality)
                if error:
                    self.assertEqual(card.sub_label.text(), error)
            self.assertEqual(render.call_count, 5)
            self.assertEqual(card.value_label.text(), "42")
            tag.value = 42.0  # 数值相同，但整型和浮点型的显示精度不同。
            page.on_tags({pid: tag})
            self.assertEqual(card.value_label.text(), "42.00")
        page.search_box.setText("ua")
        page.rebuild(self.project)
        self.assertEqual(page.search_box.text(), "ua")
        page.on_tags({pid: tag})
        self.assertEqual(page._items[pid].value_label.text(), "42.00")
        page.rebuild(Project())
        self.assertFalse(page.search_box.text())
        self.assertTrue(page._empty.isVisible())

    def test_status_resize_never_revives_last_good_reading(self):
        for pid in ("PCS1.mode", "PCS1.bits"):
            card = self.page._items[pid]
            tag = TagValue(pid, 1, "good")
            self.page.on_tags({pid: tag})
            good = card.value_label.text()
            tag.quality, tag.error = "bad", "超时"
            self.page.on_tags({pid: tag})
            card.resize(card.width() + 10, card.height())
            self.assertEqual(card.value_label.text(), "--")
            self.assertEqual(card.sub_label.text(), "超时")
            self.assertEqual(card.toolTip(), "超时")
            tag.quality, tag.error = "good", ""
            self.page.on_tags({pid: tag})
            self.assertEqual(card.value_label.text(), good)

    def test_display_edit_reuses_reading_and_refills_after_error(self):
        page = self.page
        pid = "PCS1.UA"
        table = TagTable()
        table.update(pid, 255.0)
        page.fill_from_table(table)
        page.on_device_state(DeviceStatus("PCS1", connected=True, state="正常"))
        point = self.project.devices[0].point("UA")
        point.decimals = 1
        point.description = "新说明"
        point.unit = "kV"
        page.rebuild(self.project)
        card = page._items[pid]
        self.assertEqual(card.value_label.text(), "255.0")
        self.assertEqual(card.unit_label.text(), "kV")
        self.assertEqual(card.sub_label.text(), "新说明")
        self.assertIn("正常", page._badges["PCS1"].toolTip())
        point.display_base = 16
        page.rebuild(self.project)
        self.assertEqual(page._items[pid].value_label.text(), "0xFF")
        table.mark_device("PCS1", "bad", "断线")
        page.fill_from_table(table)
        point.bits = "0:就绪"
        page.rebuild(self.project)
        self.assertEqual(page._items[pid].sub_label.text(), "断线")
        table.update(pid, 255.0)
        page.fill_from_table(table)
        self.assertEqual(page._items[pid].value_label.text(), "就绪")
        point.bits = "0:启动"
        page.rebuild(self.project)
        self.assertEqual(page._items[pid].value_label.text(), "启动")

    def test_readings_never_reused_across_sources_or_projects(self):
        page = self.page
        pid = "PCS1.UA"
        device = self.project.devices[0]
        channel = ChannelDef("demo", options={"host": "example"})
        self.project.channels.append(channel)
        device.channel = channel.name
        point = device.point("UA")
        page.rebuild(self.project)
        for action in (
            lambda: setattr(point, "address", 999),
            lambda: setattr(point, "scale", 0.1),
            lambda: setattr(device, "unit_id", 3),
            lambda: channel.options.update(host="other"),
            lambda: setattr(self, "project", Project(devices=[device], channels=[channel])),
        ):
            page.on_tags({pid: TagValue(pid, 7, "good")})
            action()
            page.rebuild(self.project)
            self.assertEqual(page._items[pid].value_label.text(), "--")

    def test_wave_in_place_and_slider_recheck_same_value_after_hold(self):
        page = self.page
        slider = page._items["PCS1.set"]
        wave = page._items["PCS1.wave"]
        values = {"PCS1.set": TagValue("PCS1.set", 7, "good"),
                  "PCS1.wave": TagValue("PCS1.wave", [1, 2], "good")}
        slider._slider_hold_until = float("inf")
        page.on_tags(values)
        self.assertEqual(slider.slider_value(), 0)
        slider._slider_hold_until = 0
        values["PCS1.wave"].value[0] = 9
        page.on_tags(values)
        self.assertEqual(slider.slider_value(), 7)
        self.assertEqual(wave._values, [9, 2])
