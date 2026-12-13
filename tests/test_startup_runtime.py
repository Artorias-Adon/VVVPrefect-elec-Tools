"""启动流程集成测试。仅使用临时工程仓库和内存中的 SCPI 仪器。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import main
from icomm import APP_VERSION
from icomm.core.models import ChannelDef, DeviceDef, Project
from icomm.core.settings import AppSettings, load_settings, save_settings
from icomm.ui import startup
from icomm.ui.main_window import MainWindow
from icomm.ui.pages.external_scope import ExternalScopePane
from tests.test_external_scope_protocol import FakeScope
from tools.s7_sim import S7Simulator


class DriverPreloadTest(unittest.TestCase):
    def test_only_active_builtin_transports_once_without_creating_drivers(self):
        project = Project(channels=[
            ChannelDef("tcp"), ChannelDef("tcp2"), ChannelDef("serial", link="rtu"),
            ChannelDef("bus", driver="can", link="can", options={"backend": "virtual"}),
            ChannelDef("off", driver="s7", enabled=False),
            ChannelDef("unused", driver="iec61850"), ChannelDef("empty", driver="s7"),
            ChannelDef("custom", driver="customer_plugin"),
        ])
        project.devices = [DeviceDef(c.name, channel=c.name, enabled=c.name != "unused")
                           for c in project.channels if c.name != "empty"]
        with patch.object(startup, "_load_dependency", wraps=startup._load_dependency) as load, \
                patch("icomm.core.drivers.base.create_driver") as create, \
                patch("icomm.core.drivers.plugins.install_driver_plugin") as install:
            report = startup.preload_project_drivers(project)
        self.assertEqual(load.call_args_list, [
            call("can", "virtual"), call("modbus", "rtu"), call("modbus", "tcp"),
        ])
        self.assertIn("modbus", report)
        create.assert_not_called()
        install.assert_not_called()

    def test_missing_library_does_not_prevent_other_dependencies(self):
        project = Project(channels=[ChannelDef("a", driver="iec61850"), ChannelDef("b", driver="s7")],
                          devices=[DeviceDef("d1", channel="a"), DeviceDef("d2", channel="b")])
        with patch.object(startup, "_load_dependency", side_effect=[ImportError("unavailable"), None]):
            report = startup.preload_project_drivers(project)
        self.assertIn("iec61850 / tcp 依赖不可用", report)
        self.assertIn("s7 / tcp 依赖已加载", report)

    def test_version_does_not_touch_settings_or_start_qt(self):
        output = StringIO()
        with patch.object(sys, "argv", ["main.py", "--version"]), redirect_stdout(output), \
                patch.object(main, "app_base_dir", side_effect=AssertionError), self.assertRaises(SystemExit) as exit_:
            main.main()
        self.assertEqual(exit_.exception.code, 0)
        self.assertIn(APP_VERSION, output.getvalue())


class S7SimulatorBindingTest(unittest.TestCase):
    def setUp(self):
        self.server = Mock()
        self.server.start_to.return_value = 0
        fake = SimpleNamespace(Server=Mock(return_value=self.server), type=Mock())
        self.enterContext(patch.dict(sys.modules, {"snap7": fake}))
        self.sim = S7Simulator(host="192.0.2.11", port=21002)
        self.addCleanup(self.sim.stop)

    def test_explicit_address_is_passed_to_snap7(self):
        self.sim.start()
        self.server.start_to.assert_called_once_with("192.0.2.11", 21002)
        self.server.start.assert_not_called()
        self.assertTrue(self.sim.running)

    def test_incompatible_server_never_falls_back_to_all_interfaces(self):
        self.server.start_to = None
        with self.assertRaisesRegex(RuntimeError, "按地址监听"):
            self.sim.start()
        self.server.start.assert_not_called()
        self.assertFalse(self.sim.running)
        self.server.destroy.assert_called_once_with()

    def test_failed_binding_releases_server_without_retry(self):
        self.server.start_to.side_effect = OSError("busy")
        with self.assertRaisesRegex(OSError, "busy"):
            self.sim.start()
        self.server.start_to.assert_called_once_with("192.0.2.11", 21002)
        self.server.start.assert_not_called()
        self.server.destroy.assert_called_once_with()
        self.assertFalse(self.sim.running)


class StartupRuntimeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.base = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.home = str(Path(self.base, "projects"))
        os.mkdir(self.home)
        self.enterContext(patch.dict(os.environ, VVPHMI_PROJECT_HOME=self.home))
        self.args = SimpleNamespace(project_home=self.home, workdir="", project="", sample="配电柜监控",
                                    db=str(Path(self.base, "custom.db")), sim=False)
        self.settings = AppSettings(confirm_on_exit=False)
        self.critical = self.enterContext(patch.object(QMessageBox, "critical"))
        self.exit = self.enterContext(patch.object(self.app, "exit"))

    def wait_for(self, predicate):
        deadline = time.monotonic() + 6
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(predicate(), self.critical.call_args)

    def start(self, load_project=main.load_startup_project):
        save_settings(self.settings, self.base)
        runtime = startup.StartupRuntime(self.app, self.args, self.base, self.settings, load_project)
        self.addCleanup(self.close_runtime, runtime)
        runtime.start()
        return runtime

    def close_runtime(self, runtime):
        runtime.intro.stop()
        runtime.loader.wait()
        self.app.processEvents()
        if runtime.splash is not None:
            runtime.splash.close()
        if runtime.window is not None:
            runtime.window.close()
        runtime.deleteLater()
        self.app.processEvents()

    def test_skip_keeps_background_load_then_saves_latest_project_and_first_seen(self):
        entered, resume = threading.Event(), threading.Event()
        threads = []

        def delayed(*args):
            threads.append(threading.get_ident())
            entered.set()
            resume.wait(5)
            return main.load_startup_project(*args)

        def preload(_project):
            threads.append(threading.get_ident())
            return "预加载完成"

        self.settings.startup_animation_style = "pulse"
        self.settings.preload_project_drivers = True
        self.enterContext(patch.object(startup, "preload_project_drivers", side_effect=preload))
        runtime = self.start(delayed)
        self.addCleanup(resume.set)
        self.assertTrue(entered.wait(3))
        self.assertTrue(runtime.splash.isVisible())
        self.assertEqual(runtime.intro.interval(), 2200)
        QTest.keyClick(runtime.splash, Qt.Key_Escape)
        self.assertFalse(runtime.splash.isVisible())
        self.assertFalse(runtime.intro.isActive())
        self.assertIsNone(runtime.window)
        self.assertFalse(load_settings(self.base).startup_animation_seen)
        resume.set()
        self.wait_for(lambda: runtime.window is not None)
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.get_ident(), threads)
        self.assertIs(runtime.window.thread(), self.app.thread())
        self.assertEqual(runtime.window.paths.db_file, self.args.db)
        saved = load_settings(self.base)
        self.assertTrue(saved.startup_animation_seen)
        self.assertEqual(saved.project_home, self.home)
        self.assertEqual(saved.last_project, runtime.window.paths.project_file)
        self.assertEqual(saved.recent_projects[0], saved.last_project)
        self.assertFalse(runtime.window.engine.running)

    def test_tasks_run_during_animation_before_revealing_fullscreen_and_tools(self):
        self.settings.startup_animation = "always"
        self.settings.startup_animation_seen = True
        self.settings.auto_start_simulator = self.settings.auto_start_engine = True
        self.settings.auto_identify_scope = True
        self.settings.startup_scope_host = "scope.example"
        self.settings.fullscreen = True
        self.settings.embedded_tools = ["记事本"]
        self.settings.watch_dock_visible = True
        self.args.sim = True
        scope = FakeScope()
        with patch.object(MainWindow, "_toggle_simulator") as simulator, \
                patch.object(MainWindow, "start_engine") as engine, \
                patch("icomm.external_scope.socket.create_connection", side_effect=scope.connect):
            runtime = self.start()
            runtime.intro.start(60000)
            self.wait_for(lambda: runtime._ready)
            window = runtime.window
            pane = window.scope_page.external_scope
            self.wait_for(lambda: pane._request is None)
            self.assertTrue(runtime.intro.isActive())
            self.assertTrue(runtime.splash.isVisible())
            self.assertFalse(window.isVisible())
            self.assertFalse(window.is_fullscreen())
            self.assertNotIn("记事本", window._embedded)
            simulator.assert_called_once_with(True)
            engine.assert_called_once_with()
            self.assertEqual(scope.commands, ["*IDN?"])
            self.assertIn("SDS3034X", pane.identity_label.text())
            runtime.intro.start(1)
            self.wait_for(window.isVisible)
            self.assertTrue(window.is_fullscreen())
            self.assertIn("记事本", window._embedded)
            self.assertTrue(window.keypad_dock.isVisible())
            simulator.assert_called_once_with(True)
            engine.assert_called_once_with()
            self.assertEqual(scope.commands, ["*IDN?"])

    def test_auto_simulator_skips_disabled_channels_and_real_can(self):
        def load(*args):
            project, paths, created = main.load_startup_project(*args)
            project.channels = [
                ChannelDef("off", enabled=False, options={"port": 25020}),
                ChannelDef("serial", link="rtu"),
                ChannelDef("tcp", options={"port": 25021}),
                ChannelDef("s7", driver="s7", enabled=False),
                ChannelDef("ied", driver="iec61850", enabled=False),
                ChannelDef("disabled", driver="can", enabled=False, options={"backend": "virtual"}),
                ChannelDef("hardware", driver="can", options={"backend": "slcan", "channel": "COM3"}),
                ChannelDef("unspecified", driver="can"),
            ]
            return project, paths, created

        self.settings.auto_start_simulator = True
        with patch("tools.modbus_sim.ModbusTcpSimulator") as modbus, \
                patch("tools.s7_sim.S7Simulator") as s7, \
                patch("tools.iec61850_sim.Iec61850Simulator") as iec, \
                patch("tools.can_sim.CanSimulator") as can:
            runtime = self.start(load)
            self.wait_for(lambda: runtime.window is not None)
            window = runtime.window
            self.assertTrue(window.action_sim.isChecked())
            modbus.assert_called_once_with("127.0.0.1", 25021, verbose=False)
            window.action_sim.setChecked(False)
            modbus.return_value.stop.assert_called_once_with()
            window.project.channels[2].enabled = False
            window.action_sim.setChecked(True)
            self.assertFalse(window.action_sim.isChecked())
            self.assertIn("未启动仿真器", window.status_last.text())
            self.assertEqual(modbus.call_count, 1)
            s7.assert_not_called()
            iec.assert_not_called()
            can.assert_not_called()

    def test_extra_simulators_run_without_modbus_on_loopback_and_virtual_can(self):
        self.settings.startup_animation = "never"
        runtime = self.start()
        self.wait_for(lambda: runtime.window is not None)
        window = runtime.window
        window.project.channels = [
            ChannelDef("off", driver="s7", enabled=False, options={"port": 30000}),
            ChannelDef("plc", driver="s7", options={"port": 30102, "host": "192.0.2.11"}),
            ChannelDef("off_ied", driver="iec61850", enabled=False, options={"port": 30001}),
            ChannelDef("ied", driver="iec61850", options={"port": 102, "host": "192.0.2.12"}),
            ChannelDef("hw", driver="can", options={"backend": "pcan"}),
            ChannelDef("bus", driver="can", options={"backend": "virtual", "channel": "demo"}),
        ]
        with patch("tools.modbus_sim.ModbusTcpSimulator") as modbus, \
                patch("tools.s7_sim.S7Simulator") as s7, \
                patch("tools.iec61850_sim.Iec61850Simulator") as iec, \
                patch("tools.can_sim.CanSimulator") as can:
            window.action_sim.setChecked(True)
            self.assertTrue(window.action_sim.isChecked())
            modbus.assert_not_called()
            s7.assert_called_once_with(host="127.0.0.1", port=30102)
            iec.assert_called_once_with(host="127.0.0.1", port=8102, ied_name="VVPSIM")
            can.assert_called_once_with(interface="virtual", channel="demo", bitrate=500000)
            window.action_sim.setChecked(False)
            for simulator in (s7, iec, can):
                simulator.return_value.start.assert_called_once_with()
                simulator.return_value.stop.assert_called_once_with()

    def test_skip_after_preparation_reveals_before_simulator_warning(self):
        self.settings.auto_start_simulator = True
        with patch("tools.modbus_sim.ModbusTcpSimulator", side_effect=OSError("busy")), \
                patch.object(QMessageBox, "warning") as warning:
            runtime = self.start()
            runtime.intro.start(60000)
            self.wait_for(lambda: runtime._ready)
            warning.assert_not_called()
            self.assertFalse(load_settings(self.base).startup_animation_seen)
            QTest.keyClick(runtime.splash, Qt.Key_Escape)
            self.wait_for(lambda: warning.called)
            self.assertTrue(runtime.window.isVisible())
            self.assertTrue(load_settings(self.base).startup_animation_seen)
            self.assertFalse(runtime.window.action_sim.isChecked())
            self.assertEqual(warning.call_count, 1)

    def test_quit_while_prepared_but_hidden_closes_resources_without_consuming_first_run(self):
        runtime = self.start()
        runtime.intro.start(60000)
        self.wait_for(lambda: runtime._ready)
        self.assertIsNotNone(runtime.window.storage)
        runtime._shutdown()
        self.assertFalse(runtime.window.isVisible())
        self.assertIsNone(runtime.window.storage)
        self.assertFalse(load_settings(self.base).startup_animation_seen)

    def test_seen_first_skips_animation_and_uses_command_line_sim(self):
        self.settings.startup_animation_seen = True
        self.args.sim = True
        with patch.object(MainWindow, "_toggle_simulator") as simulator, \
                patch.object(MainWindow, "start_engine") as engine, \
                patch.object(ExternalScopePane, "identify_at_startup") as identify, \
                patch.object(startup, "preload_project_drivers") as preload:
            runtime = self.start()
            self.assertIsNone(runtime.splash)
            self.assertFalse(runtime.intro.isActive())
            self.wait_for(lambda: runtime.window is not None)
            simulator.assert_called_once_with(True)
            engine.assert_called_once_with()
            identify.assert_not_called()
            preload.assert_not_called()

    def test_upgraded_settings_count_successful_entry_before_switching_to_first(self):
        for mode in ("never", "always"):
            with self.subTest(mode=mode):
                # 旧设置没有 startup_animation_seen，而且已经保存过工程目录。
                Path(self.base, "settings.json").write_text(json.dumps({
                    "project_home": self.home, "startup_animation": mode, "confirm_on_exit": False,
                }), encoding="utf-8")
                runtime = startup.StartupRuntime(self.app, self.args, self.base, load_settings(self.base),
                                                 main.load_startup_project)
                self.addCleanup(self.close_runtime, runtime)
                runtime.start()
                self.assertEqual(runtime.splash is not None, mode == "always")
                if runtime.intro.isActive():
                    runtime.intro.start(1)
                self.wait_for(lambda: runtime.window is not None and runtime.window.isVisible())
                self.assertTrue(load_settings(self.base).startup_animation_seen)
                runtime.window.close()
                self.settings = load_settings(self.base)
                self.settings.startup_animation = "first"
                again = self.start()
                self.assertIsNone(again.splash)
                self.wait_for(lambda: again.window is not None and again.window.isVisible())
                again.window.close()

    def test_project_failure_closes_splash_and_preserves_first_run(self):
        self.args.project = str(Path(self.home, "missing.json"))
        runtime = self.start()
        self.wait_for(lambda: self.exit.called)
        self.exit.assert_called_once_with(1)
        self.critical.assert_called_once()
        self.assertFalse(runtime.splash.isVisible())
        self.assertFalse(runtime.intro.isActive())
        self.assertFalse(load_settings(self.base).startup_animation_seen)
        self.assertIsNone(runtime.window)

    def test_failed_window_show_stops_storage_and_does_not_consume_first_run(self):
        with patch.object(MainWindow, "show", side_effect=RuntimeError("display error")):
            runtime = self.start()
            runtime.intro.start(1)
            self.wait_for(lambda: self.exit.called)
        self.exit.assert_called_once_with(1)
        self.critical.assert_called_once_with(None, "启动失败", "display error")
        self.assertIsNone(runtime.window.storage)
        self.assertFalse(load_settings(self.base).startup_animation_seen)

    def test_optional_splash_failure_keeps_configured_auto_start_independent(self):
        self.settings.auto_start_simulator = True
        with patch("icomm.ui.startup_splash.StartupSplash", side_effect=ImportError("no splash")), \
                patch.object(MainWindow, "_toggle_simulator") as simulator, \
                patch.object(MainWindow, "start_engine") as engine:
            runtime = self.start()
            self.assertFalse(runtime.intro.isActive())
            self.wait_for(lambda: runtime.window is not None)
            simulator.assert_called_once_with(True)
            engine.assert_not_called()
            self.assertFalse(load_settings(self.base).startup_animation_seen)

    def test_never_still_identifies_only_configured_host_without_dialog(self):
        scope = FakeScope()
        scope.idn = "Other,Unlisted,4321,1.2"
        self.settings.startup_animation = "never"
        self.settings.auto_identify_scope = True
        self.settings.startup_scope_host = "scope.example"
        self.settings.startup_scope_port = 15025
        with patch("icomm.external_scope.socket.create_connection", side_effect=scope.connect):
            runtime = self.start()
            self.assertIsNone(runtime.splash)
            self.wait_for(lambda: runtime.window is not None)
            page = runtime.window.scope_page
            pane = page.external_scope
            self.wait_for(lambda: pane._request is None)
            self.assertEqual(scope.commands, ["*IDN?"])
            self.assertEqual(scope.connections[0][0], ("scope.example", 15025))
            self.assertEqual(page.source_combo.currentData(), "project")
            self.assertIn("Unlisted", pane.identity_label.text())
            self.assertIsNone(pane._profile_dialog)
            self.assertFalse(pane.read_button.isEnabled())
            self.assertTrue(load_settings(self.base).startup_animation_seen)

    def test_invalid_endpoint_and_failed_identification_are_non_modal(self):
        pane = ExternalScopePane()
        self.addCleanup(pane.close)
        with patch("icomm.ui.pages.external_scope.read_identity", side_effect=OSError("offline")) as identify:
            pane.identify_at_startup("", 5025)
            pane.identify_at_startup("scope.example", 65536)
            self.assertIsNone(pane._request)
            identify.assert_not_called()
            pane.identify_at_startup("scope.example", 5025)
            self.wait_for(lambda: pane._request is None)
            self.assertIn("offline", pane.status_label.text())
            self.assertTrue(pane.identify_button.isEnabled())
            self.assertIsNone(pane._profile_dialog)
            pane.shutdown()
            self.assertFalse(pane._poll.isActive())

    def test_shutdown_during_identification_does_not_hold_process_open(self):
        pane = ExternalScopePane()
        self.addCleanup(pane.close)
        entered, release = threading.Event(), threading.Event()
        threads = []

        def delayed(*args, **kwargs):
            threads.append(threading.current_thread())
            entered.set()
            release.wait(5)
            raise TimeoutError("offline")

        with patch("icomm.ui.pages.external_scope.read_identity", side_effect=delayed):
            pane.identify_at_startup("scope.example", 5025)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(threads[0].daemon)
                pane.shutdown()
                self.assertIsNone(pane._request)
                self.assertFalse(pane._poll.isActive())
            finally:
                release.set()
                for thread in threads:
                    thread.join(2)
            self.assertNotIn("offline", pane.status_label.text())
