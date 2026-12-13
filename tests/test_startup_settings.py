"""启动设置持久化、兼容旧版与设置窗口的无副作用预览。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from icomm.core.project import blank_project
from icomm.core.settings import AppSettings, load_settings, save_settings, startup_scope_endpoint
from icomm.ui.dialogs.settings_dialog import SettingsDialog


class StartupSettingsTest(unittest.TestCase):
    def test_missing_and_legacy_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            fresh = load_settings(folder)
            self.assertEqual(fresh.startup_animation, "first")
            self.assertFalse(fresh.startup_animation_seen)
            self.assertEqual(fresh.startup_animation_style, "aurora")
            self.assertFalse(fresh.auto_identify_scope)
            self.assertFalse(fresh.preload_project_drivers)
            self.assertEqual((fresh.startup_scope_host, fresh.startup_scope_port), ("", 5025))
            legacy = Path(folder, "data", "settings.json")
            legacy.parent.mkdir()
            legacy.write_text(json.dumps({"auto_start_simulator": True, "auto_start_engine": True}),
                              encoding="utf-8")
            loaded = load_settings(folder)
            self.assertTrue(loaded.auto_start_simulator)
            self.assertTrue(loaded.auto_start_engine)
            self.assertFalse(loaded.auto_identify_scope)
            self.assertEqual(loaded.startup_animation, "first")

    def test_bad_fields_never_enable_startup_tasks(self):
        for bad in ("false", "true", 1, -1, 2.0, {}, [], None):
            with self.subTest(bad=bad):
                loaded = AppSettings.from_dict({
                    "auto_start_simulator": bad, "auto_start_engine": bad,
                    "preload_project_drivers": bad, "auto_identify_scope": bad,
                    "startup_scope_host": "scope.example", "startup_scope_port": 5025,
                    "startup_animation": bad, "startup_animation_style": bad,
                    "startup_animation_seen": True,
                })
                self.assertFalse(loaded.auto_start_simulator)
                self.assertFalse(loaded.auto_start_engine)
                self.assertFalse(loaded.auto_identify_scope)
                self.assertFalse(loaded.preload_project_drivers)
                self.assertEqual(loaded.startup_animation, "first")
                self.assertEqual(loaded.startup_animation_style, "aurora")
                self.assertTrue(loaded.startup_animation_seen)

    def test_invalid_target_does_not_fall_back_to_a_connection(self):
        invalid = ("", "   ", "scope:4000", "http://scope", "scope/name", "a b", "0.0.999.1",
                   "127.1", "0x7f000001", "abc\x00", "-abc", "a..b", None, [], 42)
        for host, port in ([(bad, 5025) for bad in invalid] +
                           [("scope.example", n) for n in (True, 0, -1, 65536, None, "5025", 1.5)]):
            with self.subTest(host=host, port=port):
                self.assertIsNone(startup_scope_endpoint(host, port))
                config = AppSettings.from_dict({"auto_identify_scope": True,
                                                "startup_scope_host": host, "startup_scope_port": port})
                self.assertFalse(config.auto_identify_scope)
                config.clamp()
                self.assertFalse(config.auto_identify_scope)
        self.assertFalse(AppSettings.from_dict({
            "auto_identify_scope": True, "startup_scope_host": "scope.example",
        }).auto_identify_scope)

    def test_valid_endpoints_are_checked_without_dns(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected lookup")):
            for host, port in (("scope-01", 4000), ("scope.example", 5025),
                               ("192.0.2.1", 1), ("2001:db8::1", 65535)):
                self.assertEqual(startup_scope_endpoint(f"  {host}  ", port), (host, port))


class StartupSettingsDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        home = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(home.cleanup)
        self.home = home.name
        self.original = AppSettings(project_home=self.home, startup_animation_seen=True)
        self.dialog = self.make_dialog(self.original)

    def make_dialog(self, settings):
        dialog = SettingsDialog(settings, blank_project(), [], base_dir=self.home, initial_tab=2)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_save_restores_each_choice_without_starting_tasks(self):
        dialog = self.dialog
        self.assertFalse(dialog.startup_scope_host.isEnabled())
        self.assertFalse(dialog.startup_scope_port.isEnabled())
        dialog.startup_animation.setCurrentIndex(dialog.startup_animation.findData("always"))
        dialog.startup_animation_style.setCurrentIndex(dialog.startup_animation_style.findData("pulse"))
        dialog.preload_project_drivers.setChecked(True)
        dialog.auto_sim.setChecked(True)
        dialog.auto_start.setChecked(True)
        dialog.auto_identify_scope.setChecked(True)
        self.assertTrue(dialog.startup_scope_host.isEnabled())
        self.assertTrue(dialog.startup_scope_port.isEnabled())
        dialog.startup_scope_host.setText("  scope.example  ")
        dialog.startup_scope_port.setValue(4000)
        with patch("socket.create_connection", side_effect=AssertionError("unexpected connection")):
            dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertFalse(self.original.auto_start_engine)
        save_settings(dialog.settings, self.home)
        saved = load_settings(self.home)
        self.assertTrue(saved.startup_animation_seen)
        again = self.make_dialog(saved)
        self.assertEqual(again.startup_animation.currentData(), "always")
        self.assertEqual(again.startup_animation_style.currentData(), "pulse")
        self.assertTrue(again.auto_start.isChecked())
        self.assertTrue(again.auto_sim.isChecked())
        self.assertTrue(again.preload_project_drivers.isChecked())
        self.assertTrue(again.auto_identify_scope.isChecked())
        self.assertEqual(again.startup_scope_host.text(), "scope.example")
        self.assertEqual(again.startup_scope_port.value(), 4000)
        again.auto_identify_scope.setChecked(False)
        again.startup_animation.setCurrentIndex(again.startup_animation.findData("first"))
        again.accept()
        self.assertFalse(again.settings.auto_identify_scope)
        self.assertEqual(again.settings.startup_scope_host, "scope.example")
        self.assertTrue(again.settings.startup_animation_seen)

    def test_missing_host_blocks_save_and_returns_to_correct_tab(self):
        dialog = self.dialog
        dialog.auto_identify_scope.setChecked(True)
        dialog.startup_scope_host.setText("http://invalid:5025/")
        dialog.tabs.setCurrentIndex(3)
        with patch.object(QMessageBox, "warning") as warning:
            dialog.accept()
        warning.assert_called_once()
        self.assertEqual(dialog.tabs.currentIndex(), 2)
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertFalse(dialog.settings.auto_identify_scope)

    def test_preview_when_disabled_and_cancel_do_not_change_settings(self):
        dialog = self.dialog
        dialog.startup_animation.setCurrentIndex(dialog.startup_animation.findData("never"))
        dialog.startup_animation_style.setCurrentIndex(dialog.startup_animation_style.findData("pulse"))
        dialog.auto_start.setChecked(True)
        dialog.auto_identify_scope.setChecked(True)
        module = ModuleType("icomm.ui.startup_splash")
        module.preview_splash = Mock()
        with patch.dict("sys.modules", {module.__name__: module}), patch("socket.create_connection") as conn:
            dialog.preview_animation.click()
            module.preview_splash.assert_called_once_with(dialog, "pulse")
            conn.assert_not_called()
        dialog.reject()
        self.assertEqual(dialog.settings, self.original)
        self.assertTrue(self.original.startup_animation_seen)
        self.assertFalse(Path(self.home, "settings.json").exists())
