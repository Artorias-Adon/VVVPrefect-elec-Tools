"""启动画面的生命周期、可跳过性及两种原生绘制路径。"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from icomm.ui.startup_splash import StartupSplash, preview_splash  # noqa: E402


def setUpModule() -> None:
    global _app
    _app = QApplication.instance() or QApplication([])


def _frame(splash: StartupSplash, time: float, scale: float = 1.0) -> QImage:
    image = QImage(splash.size() * scale, QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(scale)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    try:
        splash._render(painter, time)
    finally:
        painter.end()
    return image


class StartupSplashTest(unittest.TestCase):
    def _show(self, style="aurora"):
        splash = StartupSplash(style)
        self.addCleanup(splash.deleteLater)
        self.addCleanup(splash.close)
        splash.show()
        _app.processEvents()
        return splash

    def test_show_centers_without_quitting_on_programmatic_close(self):
        splash = self._show()
        available = splash.screen().availableGeometry()
        self.assertTrue(available.contains(splash.geometry()))
        self.assertLessEqual((available.center() - splash.geometry().center()).manhattanLength(), 2)
        self.assertTrue(splash._timer.isActive())
        self.assertFalse(splash.testAttribute(Qt.WA_QuitOnClose))
        skipped = QSignalSpy(splash.skipped)
        splash.close()
        splash.close()
        self.assertEqual(skipped.count(), 0)
        self.assertFalse(splash._timer.isActive())

    def test_click_and_escape_skip_only_once_even_with_reentrant_close(self):
        splash = self._show("pulse")
        skipped = QSignalSpy(splash.skipped)
        splash.skipped.connect(splash.close)
        QTest.mouseClick(splash, Qt.LeftButton)
        self.assertEqual(skipped.count(), 1)
        self.assertFalse(splash.isVisible())
        self.assertFalse(splash._timer.isActive())
        splash.show()
        QTest.keyClick(splash, Qt.Key_Escape)
        self.assertEqual(skipped.count(), 2)
        self.assertFalse(splash.isVisible())
        self.assertFalse(splash._timer.isActive())
        splash.show()
        QTest.keyClick(splash, Qt.Key_F4, Qt.AltModifier)
        self.assertEqual(skipped.count(), 3)
        self.assertFalse(splash.isVisible())

    def test_two_distinct_animated_styles_and_long_stage_at_high_dpi(self):
        stills = []
        for style in ("aurora", "pulse"):
            with self.subTest(style=style):
                splash = self._show(style)
                splash.set_stage("正在加载\n" + "示例工程" * 100)
                self.assertNotIn("\n", splash.accessibleDescription())
                self.assertNotEqual(_frame(splash, 0), _frame(splash, 1.1))
                frame = _frame(splash, 2.3, 1.5)
                self.assertNotEqual(frame, _frame(splash, 3.5, 1.5))
                self.assertEqual(frame.pixelColor(0, 0).alpha(), 0)
                self.assertEqual(frame.pixelColor(frame.rect().center()).alpha(), 255)
                stills.append(frame)
                splash.hide()
                self.assertFalse(splash._timer.isActive())
                self.assertTrue(splash._background.isNull())
        self.assertNotEqual(stills[0], stills[1])

    def test_modal_preview_can_be_skipped_without_closing_settings(self):
        parent = QDialog()
        self.addCleanup(parent.deleteLater)
        self.addCleanup(parent.close)
        parent.setModal(True)
        parent.show()
        preview = preview_splash(parent, "aurora")
        _app.processEvents()
        self.assertTrue(preview.isVisible())
        self.assertIs(preview.parentWidget(), parent)
        self.assertIs(_app.activeModalWidget(), preview)
        QTest.keyClick(preview, Qt.Key_Escape)
        _app.processEvents()
        self.assertTrue(parent.isVisible())
        self.assertIs(_app.activeModalWidget(), parent)

    def test_preview_is_disposed_automatically(self):
        parent = QDialog()
        self.addCleanup(parent.deleteLater)
        self.addCleanup(parent.close)
        parent.show()
        preview = preview_splash(parent, "pulse")
        destroyed = QSignalSpy(preview.destroyed)
        self.assertTrue(destroyed.wait(3600))
        self.assertTrue(parent.isVisible())
        self.assertFalse(parent.findChildren(StartupSplash))
