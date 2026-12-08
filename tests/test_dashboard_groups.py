"""运行监视：拖动分组边框调整位置（含并排：状态量在左、控制量在右）。

用户要求："让画面分组可以拖动边框来调整位置，比如想拖动状态量在左控制量在右"。

这里盯住：
* 按住标题/边框才算拖整组（按在卡片中间不算）；
* 落点在目标分组的左/右是**并排**（一行最多两个），上/下是单独占一行；
* 一行满了把被挤出来的那个挪到下一行，不丢分组；
* 摆法记进设置、写盘、重启后还原；工程里没有的分组名会被清掉。
"""

from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QContextMenuEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QGroupBox, QPushButton  # noqa: E402

from icomm.core import project as project_io  # noqa: E402
from icomm.core import project_store, settings as app_settings  # noqa: E402
from icomm.core.models import DeviceDef, PointDef, Project  # noqa: E402
from icomm.core.settings import AppSettings  # noqa: E402
from icomm.core.tags import TagValue  # noqa: E402
from icomm.ui.main_window import MainWindow  # noqa: E402
from icomm.ui.pages.dashboard import (  # noqa: E402
    COLUMNS,
    GROUP_MIME,
    DashboardPage,
    _GroupBoard,
    _GroupDragFilter,
)

_app: QApplication | None = None


def setUpModule() -> None:
    global _app
    _app = QApplication.instance() or QApplication([])


class GroupLayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.project = project_io.bess_project()
        self.rows: list[list[str]] = []
        self.page = DashboardPage(self.project, group_rows=self.rows)
        self.page.resize(1400, 900)
        self.page.show()
        self.addCleanup(self.page.deleteLater)

    def _names(self) -> list[str]:
        return list(self.page._groups)

    def test_default_is_one_group_per_row(self) -> None:
        rows = self.page.group_rows()
        self.assertEqual(rows, [[name] for name in self._names()])

    def test_drop_on_right_makes_them_side_by_side(self) -> None:
        first, second = self._names()[:2]
        self.assertTrue(self.page.move_group(second, first, "right"))
        self.assertEqual(self.page.group_rows()[:1], [[first, second]])
        # 并排时组内列数减半，卡片才不会被挤扁
        self.assertEqual(self.page._group_columns[first], COLUMNS // 2)
        self.assertEqual(self.page._group_columns[second], COLUMNS // 2)

    def test_drop_on_left_puts_the_dragged_one_first(self) -> None:
        """「状态量在左、控制量在右」就是把状态量拖到控制量左半边。"""
        first, second = self._names()[:2]
        self.assertTrue(self.page.move_group(second, first, "left"))
        self.assertEqual(self.page.group_rows()[:1], [[second, first]])

    def test_drop_above_and_below(self) -> None:
        first, second, third = self._names()[:3]
        self.page.move_group(second, first, "right")  # 先并排
        self.assertTrue(self.page.move_group(third, first, "above"))
        rows = self.page.group_rows()
        self.assertEqual(rows[0], [third])
        self.assertEqual(rows[1], [first, second])

        self.assertTrue(self.page.move_group(third, second, "below"))
        rows = self.page.group_rows()
        index = next(i for i, row in enumerate(rows) if second in row)
        self.assertEqual(rows[index + 1], [third], "拖到某组「下方」是紧跟它，不是挪到最末")

    def test_third_group_pushes_overflow_to_next_row(self) -> None:
        first, second, third = self._names()[:3]
        self.page.move_group(second, first, "right")
        self.assertTrue(self.page.move_group(third, first, "left"))
        rows = self.page.group_rows()
        self.assertEqual(len(rows[0]), 2, "一行最多两个")
        flat = [name for row in rows for name in row]
        self.assertEqual(sorted(flat), sorted(self._names()), "分组一个都不能丢")

    def test_solo_row_restores_full_width_columns(self) -> None:
        first, second = self._names()[:2]
        self.page.move_group(second, first, "right")
        self.page.move_group(second, first, "below")
        self.assertEqual(self.page._group_columns[first], COLUMNS)

    def test_self_and_unknown_are_ignored(self) -> None:
        first = self._names()[0]
        before = self.page.group_rows()
        self.assertFalse(self.page.move_group(first, first, "left"))
        self.assertFalse(self.page.move_group("不存在的分组", first, "left"))
        self.assertFalse(self.page.move_group(first, "不存在的分组", "right"))
        self.assertEqual(self.page.group_rows(), before)

    def test_change_is_signalled(self) -> None:
        seen: list[list[list[str]]] = []
        self.page.groupLayoutChanged.connect(lambda rows: seen.append(rows))
        first, second = self._names()[:2]
        self.page.move_group(second, first, "right")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], [first, second])

    def test_stale_and_missing_groups_are_normalised(self) -> None:
        rows = [["已经删掉的分组"], ["直流侧"], ["直流侧", "不存在"]]
        page = DashboardPage(self.project, group_rows=rows)
        self.addCleanup(page.deleteLater)
        got = page.group_rows()
        self.assertNotIn("已经删掉的分组", [n for row in got for n in row])
        flat = [n for row in got for n in row]
        self.assertEqual(sorted(flat), sorted(page._groups), "现有分组都要在，且不重复")


class GroupDragTest(unittest.TestCase):
    def setUp(self) -> None:
        self.page = DashboardPage(project_io.bess_project())
        self.page.resize(1400, 900)
        self.page.show()
        self.addCleanup(self.page.deleteLater)
        self.board = self.page.container
        self.first = self.page._groups[list(self.page._groups)[0]]

    def test_board_accepts_our_mime_only(self) -> None:
        mime = QMimeData()
        mime.setData(GROUP_MIME, "直流侧".encode("utf-8"))
        self.assertEqual(_GroupBoard._group_name(mime), "直流侧")
        other = QMimeData()
        other.setText("x")
        self.assertEqual(_GroupBoard._group_name(other), "")
        self.assertEqual(_GroupBoard._group_name(None), "")

    def test_zone_uses_left_right_edges(self) -> None:
        box = self.first
        width, height = box.width(), box.height()
        self.assertTrue(self.board.isVisible())
        self.assertEqual(
            _GroupBoard.zone_for(box, box.pos() + QPoint(2, height // 2)), "left"
        )
        self.assertEqual(
            _GroupBoard.zone_for(box, box.pos() + QPoint(width - 2, height // 2)), "right"
        )
        self.assertEqual(
            _GroupBoard.zone_for(box, box.pos() + QPoint(width // 2, 1)), "above"
        )
        self.assertEqual(
            _GroupBoard.zone_for(box, box.pos() + QPoint(width // 2, height - 2)), "below"
        )

    def test_handle_is_frame_or_title(self) -> None:
        box = self.first
        self.assertTrue(_GroupDragFilter.is_handle(box, QPoint(2, box.height() // 2)))
        self.assertTrue(_GroupDragFilter.is_handle(box, QPoint(box.width() // 2, 4)))
        self.assertTrue(
            _GroupDragFilter.is_handle(box, QPoint(box.width() - 2, box.height() // 2))
        )
        self.assertFalse(
            _GroupDragFilter.is_handle(box, QPoint(box.width() // 2, box.height() // 2)),
            "按在卡片中间不该当成拖分组（那是点卡片）",
        )

    def test_every_group_has_a_drag_filter(self) -> None:
        for box in self.page._groups.values():
            self.assertEqual(
                len(box.findChildren(_GroupDragFilter)), 1, f"{box.title()} 没装拖动过滤器"
            )

    def test_board_finds_group_under_pointer(self) -> None:
        box = self.first
        centre = box.geometry().center()
        found = self.board.group_box_at(centre)
        self.assertIsInstance(found, QGroupBox)


class DeviceSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        def device(name: str, enabled: bool = True) -> DeviceDef:
            return DeviceDef(name, enabled=enabled, points=[
                PointDef("start", label="启停", group="仿真与启停", writable=True, decimals=0),
                PointDef("mode", label="运行方式", group="仿真与启停"),
                PointDef("reset", group="仿真与启停", display="none"),
                PointDef("dc", label="直流母线", group="实时值", display="gauge"),
            ])

        self.project = Project(devices=[device("PCS-1"), device("PCS-2"), device("停用", False)])

    def _page(self, **kwargs) -> DashboardPage:
        page = DashboardPage(self.project, **kwargs)
        page.resize(1200, 780)
        page.show()
        self.addCleanup(page.deleteLater)
        return page

    def test_same_group_name_has_separate_cards_and_headings(self) -> None:
        page = self._page()
        first, second = (page.group_of(f"{device}.start") for device in ("PCS-1", "PCS-2"))
        self.assertNotEqual(first, second)
        self.assertEqual(page._groups[first].title(), page._groups[second].title())
        self.assertEqual([label.text() for label in page._device_headings.values()], ["PCS-1", "PCS-2"])
        self.assertLess(page._groups[first].y(), page._device_headings["PCS-2"].y())
        self.assertLess(page._device_headings["PCS-2"].y(), page._groups[second].y())
        self.assertEqual(page.group_order(first), ["PCS-1.start", "PCS-1.mode"])
        self.assertEqual(page.group_order(second), ["PCS-2.start", "PCS-2.mode"])
        self.assertNotIn("PCS-1.reset", page._items)
        self.assertNotIn("停用.start", page._items)
        self.assertFalse(page.move_group(first, second, "left"))
        self.assertFalse(page.move_pid("PCS-1.start", "PCS-2.start"))

    def test_live_values_and_card_order_stay_with_their_device(self) -> None:
        page = self._page()
        left = page._items["PCS-1.start"]
        right = page._items["PCS-2.start"]
        page.on_tags({
            "PCS-1.start": TagValue(pid="PCS-1.start", value=11, quality="good"),
            "PCS-2.start": TagValue(pid="PCS-2.start", value=22, quality="good"),
        })
        self.assertTrue(page.move_pid("PCS-2.mode", "PCS-2.start"))
        self.assertTrue(left.isVisible())
        self.assertTrue(right.isVisible())
        self.assertEqual((left.value_label.text(), right.value_label.text()), ("11", "22"))
        self.assertEqual(page.group_order(page.group_of("PCS-2.start")), ["PCS-2.mode", "PCS-2.start"])
        self.assertEqual(page.group_order(page.group_of("PCS-1.start")), ["PCS-1.start", "PCS-1.mode"])

    def test_single_device_filter_preserves_all_layouts_and_live_values(self) -> None:
        page = self._page()
        self.assertEqual(page.device_sources, ("PCS-1", "PCS-2"))
        first = page._items["PCS-1.start"]
        second = page._items["PCS-2.start"]
        rows = page.group_rows()
        page.select_device("PCS-2")
        self.assertFalse(first.isVisible())
        self.assertTrue(second.isVisible())
        self.assertFalse(page._badges["PCS-1"].isVisible())
        self.assertTrue(page._badges["PCS-2"].isVisible())
        self.assertFalse(page._device_headings["PCS-1"].isVisible())
        self.assertEqual(page.group_rows(), rows)
        page.on_tags({
            "PCS-1.start": TagValue(pid="PCS-1.start", value=17, quality="good"),
            "PCS-2.start": TagValue(pid="PCS-2.start", value=23, quality="good"),
        })
        page.select_device("PCS-1")
        self.assertTrue(first.isVisible())
        self.assertFalse(second.isVisible())
        self.assertEqual(first.value_label.text(), "17")
        page.select_device(None)
        self.assertTrue(first.isVisible() and second.isVisible())
        self.assertEqual(second.value_label.text(), "23")

    def test_write_and_context_use_each_cards_device_and_point_id(self) -> None:
        page = self._page()
        writes, menus = [], []
        page.writeRequested.connect(lambda pid, value: writes.append((pid, value)))
        page.contextRequested.connect(lambda pid, _pos: menus.append(pid))
        for device, value in (("PCS-1", 1), ("PCS-2", 2)):
            card = page._items[f"{device}.start"]
            button = next(btn for btn in card.findChildren(QPushButton) if btn.text() == "写入")
            card.write_box.setValue(value)
            QTest.mouseClick(button, Qt.LeftButton)
            pos = card.rect().center()
            _app.sendEvent(card, QContextMenuEvent(QContextMenuEvent.Mouse, pos, card.mapToGlobal(pos)))
        self.assertEqual(writes, [("PCS-1.start", 1), ("PCS-2.start", 2)])
        self.assertEqual(menus, ["PCS-1.start", "PCS-2.start"])

    def test_legacy_rows_and_order_are_restored_per_device(self) -> None:
        order = {"仿真与启停": ["PCS-2.mode", "PCS-1.mode", "PCS-1.start", "PCS-2.start"]}
        page = self._page(order=order, group_rows=[["实时值", "仿真与启停"]])
        first, second = (page.group_of(f"{device}.start") for device in ("PCS-1", "PCS-2"))
        first_gauge, second_gauge = (page.group_of(f"{device}.dc") for device in ("PCS-1", "PCS-2"))
        self.assertEqual(page.group_rows(), [[first_gauge, first], [second_gauge, second]])
        self.assertEqual(page.group_order(first), ["PCS-1.mode", "PCS-1.start"])
        self.assertEqual(page.group_order(second), ["PCS-2.mode", "PCS-2.start"])
        layouts = []
        page.groupLayoutChanged.connect(layouts.append)
        self.assertTrue(page.move_group(second, second_gauge, "above"))
        self.assertTrue(page.move_pid("PCS-2.start", "PCS-2.mode"))
        settings = AppSettings.from_dict({"display_order": order, "display_group_rows": layouts[0]})
        restored = self._page(order=settings.display_order, group_rows=settings.display_group_rows)
        self.assertEqual(restored.group_rows(), [[first_gauge, first], [second], [second_gauge]])
        self.assertEqual(restored.group_order(first), ["PCS-1.mode", "PCS-1.start"])
        self.assertEqual(restored.group_order(second), ["PCS-2.start", "PCS-2.mode"])

    def test_rebuild_preserves_single_device_layout_and_recovers_a_reenabled_device(self) -> None:
        page = self._page(order={"仿真与启停": ["PCS-2.start", "PCS-2.reset", "PCS-2.mode"]})
        first = page.group_of("PCS-1.start")
        second = page.group_of("PCS-2.start")
        second_gauge = page.group_of("PCS-2.dc")
        self.assertTrue(page.move_group(second, second_gauge, "right"))
        self.assertTrue(page.move_pid("PCS-2.mode", "PCS-2.start"))
        self.project.devices[0].points[2].display = "card"
        self.project.devices[1].enabled = False
        page.rebuild(self.project)
        self.assertFalse(page._device_headings)
        self.assertEqual(page.group_of("PCS-1.start"), first)
        self.assertEqual(page._group_columns[first], COLUMNS)
        self.assertIn("PCS-1.reset", page._items)
        self.project.devices[1].enabled = True
        self.project.devices[1].points[2].display = "card"
        page.rebuild(self.project)
        self.assertIn([second_gauge, second], page.group_rows())
        self.assertEqual(page.group_order(second), ["PCS-2.mode", "PCS-2.reset", "PCS-2.start"])


class GroupRowsPersistenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.project = project_io.bess_project()
        self.paths = project_store.create_project_dir(
            os.path.join(self.tmp.name, "工程"), self.project
        )
        self.window = self._window()
        self.addCleanup(self._cleanup)

    def _window(self) -> MainWindow:
        window = MainWindow(
            self.project, self.paths, workdir=self.tmp.name, base_dir=self.tmp.name
        )
        window.settings.confirm_on_exit = False
        self.addCleanup(window.close)
        return window

    def _cleanup(self) -> None:
        if self.window.engine is not None:
            self.window.engine.stop()
        if self.window.storage is not None:
            self.window.storage.stop()
        self.window.settings.confirm_on_exit = False
        self.window.close()

    def test_layout_is_written_to_settings_file(self) -> None:
        page = self.window.dashboard_page
        first, second = list(page._groups)[:2]
        page.move_group(second, first, "right")
        saved = app_settings.load_settings(self.tmp.name).display_group_rows
        self.assertEqual(saved, [[first, second]] + [[n] for n in list(page._groups)[2:]])

    def test_dashboard_sidebar_updates_and_returns_to_all(self) -> None:
        window = self.window
        window.show()
        _app.processEvents()
        sidebar = window.dashboard_nav
        pcs, bms = (device.name for device in self.project.devices)
        self.assertEqual(list(sidebar.buttons), [pcs, bms])
        self.assertEqual(sidebar.geometry(), window.nav.visualItemRect(window._dashboard_nav_item))
        self.assertLessEqual(sidebar.width(), window.nav.viewport().width())
        self.assertEqual(window.nav.horizontalScrollBar().maximum(), 0)
        QTest.mouseClick(sidebar.buttons[bms], Qt.LeftButton)
        self.assertIs(window.stack.currentWidget(), window.dashboard_page)
        self.assertTrue(sidebar.buttons[bms].isChecked())
        self.assertEqual(window.dashboard_page.selected_device, bms)
        window._refresh_appearance()
        self.assertEqual(window.dashboard_page.selected_device, bms)
        self.assertTrue(sidebar.buttons[bms].isChecked())
        QTest.mouseClick(sidebar.title, Qt.LeftButton)
        self.assertIsNone(window.dashboard_page.selected_device)
        self.assertFalse(sidebar.buttons[bms].isChecked())
        QTest.mouseClick(sidebar.buttons[bms], Qt.LeftButton)
        self.project.devices[1].enabled = False
        window._on_project_edited()
        _app.processEvents()
        self.assertFalse(sidebar.buttons)
        self.assertIsNone(window.dashboard_page.selected_device)
        self.project.devices[1].enabled = True
        window._on_project_edited()
        self.assertEqual(list(sidebar.buttons), [pcs, bms])

    def test_layout_is_restored_next_time(self) -> None:
        page = self.window.dashboard_page
        first, second = list(page._groups)[:2]
        page.move_group(second, first, "right")
        saved = page.group_rows()

        again = self._window()
        self.assertEqual(again.dashboard_page.group_rows(), saved)
        again.close()

    def test_settings_sanitises_group_rows(self) -> None:
        settings = AppSettings.from_dict(
            {
                "display_group_rows": [
                    ["a", "b"],
                    ["a", "c"],          # 重复的 a 要去掉
                    ["x", "y", "z"],     # 一行最多两个
                    "不是列表",
                    [None, 5, "ok"],
                ]
            }
        )
        rows = settings.display_group_rows
        self.assertEqual(rows[0], ["a", "b"])
        self.assertEqual(rows[1], ["c"])
        self.assertEqual(rows[2], ["x", "y"])
        self.assertEqual(rows[3], ["ok"])
        self.assertEqual(AppSettings.from_dict({"display_group_rows": "x"}).display_group_rows, [])

    def test_settings_can_restore_more_than_forty_device_groups(self) -> None:
        rows = [[f"device-{number}"] for number in range(45)]
        self.assertEqual(AppSettings.from_dict({"display_group_rows": rows}).display_group_rows, rows)


if __name__ == "__main__":
    unittest.main()
