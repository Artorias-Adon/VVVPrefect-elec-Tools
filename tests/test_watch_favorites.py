"""从运行监视右键菜单进入只读观察，核对同名点位及工程隔离。"""

import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGroupBox, QMenu, QTabWidget

from icomm.core import project_store
from icomm.core.models import DeviceDef, PointDef, Project
from icomm.ui.main_window import MainWindow, NAV_ITEMS
from icomm.ui.widgets import GaugeWidget, LampWidget, ValueCard, WaveCard


def demo_project(name):
    return Project(name=name, devices=[
        DeviceDef(name=device, channel="offline", points=[
            PointDef(name="U", label="电压", unit="V", decimals=1)
        ]) for device in ("甲柜", "乙柜")
    ])


class WatchFavoritesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.project = demo_project("原工程")
        self.paths = project_store.create_project_dir(os.path.join(tmp.name, "original"), self.project)
        self.window = MainWindow(self.project, self.paths, workdir=tmp.name, base_dir=tmp.name)
        self.window.settings.confirm_on_exit = False
        self.addCleanup(self.window.close)
        self.window.show()
        self.window.nav.setCurrentRow(NAV_ITEMS.index("运行监视"))
        self.app.processEvents()

    def choose_card_action(self, pid, text):
        card = self.window.dashboard_page._items[pid]
        pos = QPoint(4, 4)
        clicked = []

        def select_action():
            menu = QApplication.activePopupWidget()
            if isinstance(menu, QMenu):
                for action in menu.actions():
                    if action.text() == text:
                        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
                        clicked.append(text)
                        break
                menu.close()

        QTimer.singleShot(0, select_action)
        event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, card.mapToGlobal(pos))
        QApplication.sendEvent(card, event)
        self.assertEqual(clicked, [text])

    def publish(self, **values):
        tags = {pid: self.window.engine.tags.update(pid, value) for pid, value in values.items()}
        self.window.engine.on_tags(tags)
        self.app.processEvents()

    def test_card_actions_and_live_values_across_tabs(self):
        win = self.window
        for pid in ("甲柜.U", "乙柜.U", "甲柜.U"):
            self.choose_card_action(pid, "加入观察收藏栏")
        self.assertEqual(self.project.watch_favorites, ["甲柜.U", "乙柜.U"])
        self.assertTrue(win._dirty)
        actions = [action.text() for action in win.console_menu.actions()]
        self.assertEqual(actions[actions.index("按键控制台") + 1], "观察收藏栏")
        self.assertEqual(win.console_tabs.tabPosition(), QTabWidget.North)
        self.assertEqual(win.dockWidgetArea(win.keypad_dock), Qt.RightDockWidgetArea)
        self.assertGreater(win.keypad_dock.x(), win.centralWidget().geometry().right())
        self.assertIs(win.console_tabs.currentWidget(), win.watch_panel)
        for pid in ("甲柜.U", "乙柜.U"):
            self.choose_card_action(pid, "在悬浮窗中观察")
        a, b = win._watch_windows.values()
        self.assertFalse(a.isModal())
        a.move(80, 90)
        self.assertEqual(a.pos(), QPoint(80, 90))
        win.action_control.trigger()
        self.assertIs(win.console_tabs.currentWidget(), win.keypad_panel)
        self.assertTrue(win.action_control.isChecked())
        win.action_watch.trigger()
        self.assertIs(win.console_tabs.currentWidget(), win.watch_panel)
        self.assertFalse(win.action_control.isChecked())
        win.nav.setCurrentRow(NAV_ITEMS.index("示波器"))
        self.publish(**{"甲柜.U": 11.5, "乙柜.U": 22.5})
        self.assertTrue(a.isVisible() and b.isVisible())
        self.assertEqual((a.value.text(), b.value.text()), ("11.5 V", "22.5 V"))
        cards = win.watch_panel._cards
        self.assertEqual(list(cards), ["甲柜.U", "乙柜.U"])
        for pid, value in (("甲柜.U", "11.5"), ("乙柜.U", "22.5")):
            card = cards[pid]
            dashboard_card = win.dashboard_page._items[pid]
            self.assertIs(type(card), type(dashboard_card))
            self.assertEqual(card.accessibleName(), f"{pid.split('.')[0]} · 电压")
            self.assertEqual(card.value_label.text(), value)
            self.assertEqual(card.value_label.text(), dashboard_card.value_label.text())
            self.assertEqual(card.unit_label.text(), dashboard_card.unit_label.text())
        win.keypad_dock.close()
        self.assertFalse(win.action_watch.isChecked())
        win.action_watch.trigger()
        QTest.mouseClick(cards["甲柜.U"], Qt.LeftButton)
        self.assertTrue(cards["甲柜.U"].parentWidget().property("selected"))
        QTest.mouseClick(win.watch_panel.remove_button, Qt.LeftButton)
        self.assertEqual(self.project.watch_favorites, ["乙柜.U"])
        self.assertEqual(list(cards), ["乙柜.U"])
        a.close()
        self.assertEqual(list(win._watch_windows), ["乙柜.U"])

    def test_saved_projects_isolate_favorites_and_dispose_windows(self):
        win = self.window
        self.choose_card_action("甲柜.U", "在悬浮窗中观察")
        self.choose_card_action("乙柜.U", "加入观察收藏栏")
        self.publish(**{"乙柜.U": 40})
        old_values = win.engine.tags.snapshot()
        win.save_project()
        self.assertFalse(win._dirty)
        other = demo_project("另一工程")
        other_paths = project_store.create_project_dir(os.path.join(win.workdir, "other"), other)
        win._open_project_path(other_paths.project_file)
        self.assertEqual(win._watch_windows, {})
        self.assertEqual(win.project.watch_favorites, [])
        self.assertFalse(win.watch_panel._cards)
        win.nav.setCurrentRow(NAV_ITEMS.index("运行监视"))
        self.choose_card_action("乙柜.U", "加入观察收藏栏")
        win.bridge.tagsUpdated.emit(old_values)
        self.assertEqual(win.watch_panel._cards["乙柜.U"].value_label.text(), "--")
        win._open_project_path(self.paths.project_file)
        self.assertEqual(win.project.watch_favorites, ["乙柜.U"])
        self.assertEqual(win.watch_panel._cards["乙柜.U"].value_label.text(), "--")
        target = os.path.join(win.workdir, "portable.iprj")
        project_store.save_project_as_iprj(win.project, win.paths, target)
        restored, _ = project_store.open_project(target, workdir=win.workdir)
        self.assertEqual(restored.watch_favorites, ["乙柜.U"])

    def test_favorites_use_dashboard_display_types_and_keep_writable_points_read_only(self):
        win = self.window
        device = self.project.devices[0]
        device.points.extend([
            PointDef(name="gauge", label="仪表", group="直流侧", display="gauge"),
            PointDef(name="lamp", label="状态", group="直流侧", display="lamp"),
            PointDef(name="wave", label="波形", group="波形分组", display="wave"),
            PointDef(name="write", label="设定", group="直流侧", writable=True,
                     write_min=0, write_max=10),
        ])
        win.dashboard_page.rebuild(self.project)
        for name in ("gauge", "lamp", "wave", "write"):
            win._add_watch_favorite(f"甲柜.{name}")
        self.app.processEvents()
        cards = win.watch_panel._cards
        for name, card_type in (("gauge", GaugeWidget), ("lamp", LampWidget), ("wave", WaveCard),
                                ("write", ValueCard)):
            pid = f"甲柜.{name}"
            self.assertIs(type(cards[pid]), card_type)
            self.assertIs(type(win.dashboard_page._items[pid]), card_type)
        self.assertEqual({group.title() for group in win.watch_panel.findChildren(QGroupBox)},
                         {"直流侧", "波形分组"})
        write = cards["甲柜.write"]
        self.assertIsNotNone(win.dashboard_page._items["甲柜.write"].write_box)
        self.assertIsNone(write.write_box)
        self.assertIsNone(write.write_slider)
        self.assertEqual(write.command_buttons, [])
        self.publish(**{"甲柜.wave": [0, 1, 0], "甲柜.write": 7})
        self.assertEqual(cards["甲柜.wave"].info_label.text(),
                         win.dashboard_page._items["甲柜.wave"].info_label.text())
        value = write.value_label.text()
        win._refresh_appearance()
        self.assertEqual(win.watch_panel._cards["甲柜.write"].value_label.text(), value)

    def test_legacy_and_duplicate_saved_ids(self):
        row = self.project.to_dict()
        del row["watch_favorites"]
        self.assertEqual(Project.from_dict(row).watch_favorites, [])
        row["watch_favorites"] = ["乙柜.U", "甲柜.U", "乙柜.U", None, "丙柜.U"]
        self.assertEqual(Project.from_dict(row).watch_favorites, ["乙柜.U", "甲柜.U"])
