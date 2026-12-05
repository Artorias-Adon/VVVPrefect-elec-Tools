"""从运行监视右键菜单进入只读观察，核对同名点位及工程隔离。"""

import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QTabWidget

from icomm.core import project_store
from icomm.core.models import DeviceDef, PointDef, Project
from icomm.ui.main_window import MainWindow, NAV_ITEMS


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
        tree = win.watch_panel.tree
        self.assertEqual([tuple(tree.topLevelItem(i).text(col) for col in range(3))
                          for i in range(tree.topLevelItemCount())],
                         [("甲柜", "电压", "11.5 V"), ("乙柜", "电压", "22.5 V")])
        win.keypad_dock.close()
        self.assertFalse(win.action_watch.isChecked())
        win.action_watch.trigger()
        tree.setCurrentItem(tree.topLevelItem(0))
        QTest.mouseClick(win.watch_panel.remove_button, Qt.LeftButton)
        self.assertEqual(self.project.watch_favorites, ["乙柜.U"])
        self.assertEqual(tree.topLevelItemCount(), 1)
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
        self.assertEqual(win.watch_panel.tree.topLevelItemCount(), 0)
        win.nav.setCurrentRow(NAV_ITEMS.index("运行监视"))
        self.choose_card_action("乙柜.U", "加入观察收藏栏")
        win.bridge.tagsUpdated.emit(old_values)
        self.assertEqual(win.watch_panel.tree.topLevelItem(0).text(2), "等待数据")
        win._open_project_path(self.paths.project_file)
        self.assertEqual(win.project.watch_favorites, ["乙柜.U"])
        self.assertEqual(win.watch_panel.tree.topLevelItem(0).text(2), "等待数据")
        target = os.path.join(win.workdir, "portable.iprj")
        project_store.save_project_as_iprj(win.project, win.paths, target)
        restored, _ = project_store.open_project(target, workdir=win.workdir)
        self.assertEqual(restored.watch_favorites, ["乙柜.U"])

    def test_legacy_and_duplicate_saved_ids(self):
        row = self.project.to_dict()
        del row["watch_favorites"]
        self.assertEqual(Project.from_dict(row).watch_favorites, [])
        row["watch_favorites"] = ["乙柜.U", "甲柜.U", "乙柜.U", None, "丙柜.U"]
        self.assertEqual(Project.from_dict(row).watch_favorites, ["乙柜.U", "甲柜.U"])
