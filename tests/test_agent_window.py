"""隔离工程验证本机 Agent 权限、主窗操作和实例生命周期。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from icomm.api.agent_methods import CONTROL_METHODS, READ_METHODS
from icomm.api.local_agent import LocalAgentServer
from icomm.core.models import PointDef
from icomm.core.project import bess_project, blank_project
from icomm.core.project_store import create_project_dir
from icomm.core.settings import AppSettings, load_settings, save_settings
from icomm.ui.agent import WindowAgent
from icomm.ui.main_window import MainWindow
from icomm.ui.startup import StartupRuntime


class AgentWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.base = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.dict(os.environ, VVPHMI_PROJECT_HOME=self.base))
        settings = AppSettings(project_home=self.base, startup_scope_host="private.example",
                               startup_animation_seen=True, confirm_on_exit=False)
        save_settings(settings, self.base)
        self.name = "ui-" + uuid4().hex
        self.agent = WindowAgent(self.name)
        project = bess_project()
        paths = create_project_dir(str(Path(self.base, "demo")), project)
        self.window = MainWindow(project, paths, workdir=self.base, base_dir=self.base, agent=self.agent)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.window.show()
        self.app.processEvents()
        self.pid = next(iter(self.window.dashboard_page._items))

    def call(self, method, **params):
        answer = self.agent.handle_dict({"id": "id1", "method": method, "params": params})
        self.assertEqual(answer["id"], "id1")
        return answer

    def ok(self, method, **params):
        data = self.call(method, **params)
        self.assertTrue(data["ok"], data)
        return data["result"]

    def denied(self, method, **params):
        self.assertEqual(self.call(method, **params)["error"]["code"], "denied")

    def test_disabled_menu_modes_and_release(self):
        self.assertIsNone(self.agent.server)
        self.denied("api.ping")
        for mode in ("read", "control", "read"):
            self.agent.actions[mode].trigger()
            self.assertIn(self.name, self.agent.status.text())
            self.assertEqual([k for k, a in self.agent.actions.items() if a.isChecked()], [mode])
            self.assertTrue(self.ok("api.ping")["pong"])
            manifest = self.ok("api.describe")
            self.assertEqual(manifest["mode"], mode)
            self.assertEqual(manifest["read_only"], mode == "read")
            self.assertEqual(manifest["events"], [])
            allowed = READ_METHODS if mode == "read" else READ_METHODS | CONTROL_METHODS
            self.assertEqual({item["name"] for item in manifest["methods"]}, allowed)
            self.assertEqual(manifest["method_count"], len(allowed))
            for method in manifest["methods"]:
                self.assertEqual(method["mutates"], method["name"] in CONTROL_METHODS)
        self.agent.actions["off"].trigger()
        self.denied("api.ping")
        self.agent.set_mode("read")
        self.window.close()
        self.assertIsNone(self.agent.server)
        other = LocalAgentServer(lambda data: {})
        self.addCleanup(other.stop)
        other.start(self.name)
        self.assertNotIn("agent", load_settings(self.base).to_dict())

    def test_read_and_control_deny_unapproved_operations(self):
        self.window.api.add("new.method", lambda: "not allowed")
        self.agent.set_mode("read")
        for method in CONTROL_METHODS:
            self.denied(method)
        for mode in ("read", "control"):
            self.agent.set_mode(mode)
            for name in ("point.write", "log.query", "frame.send", "settings.set", "new.method",
                         "file.read", "project.open", "driver.install", "script.run"):
                self.denied(name)
        self.assertEqual(self.call("startup.animation", mode="always", auto_start_engine=True)
                         ["error"]["code"], "bad_request")
        self.assertEqual(self.agent.handle_dict({"method": "ui.state", "version": 999})
                         ["error"]["code"], "unsupported")
        self.assertEqual(self.agent.handle_dict({})["error"]["code"], "bad_request")

    def test_safe_read_methods_keep_current_data_and_hide_paths(self):
        self.agent.set_mode("read")
        window = self.window
        window.engine.tags.update(self.pid, 42, error=window.paths.root)
        window.engine.tags.update(window.paths.project_file, 10)
        window.project.description = window.paths.project_file
        window.project.find_point(self.pid)[1].description = f"来自 {window.paths.root}"
        wave = next(pid for pid, card in window.dashboard_page._items.items() if card.point.is_array)
        window.engine.tags.update(wave, [2, 4])
        args = {"point.read": {"pid": self.pid}, "point.read_many": {"pids": [self.pid]},
                "point.waveform": {"pid": wave}, "history.query": {"pids": [self.pid]}}
        results = {k: self.ok(k, **args.get(k, {})) for k in READ_METHODS}
        text = json.dumps(results, ensure_ascii=False)
        self.assertNotIn(Path(self.base).name, text)
        self.assertNotIn("private.example", text)
        self.assertNotIn("root", results["project.info"])
        self.assertTrue(results["engine.status"]["read_only"])
        self.assertEqual(results["point.read_many"][self.pid], 42)
        self.assertEqual(results["point.waveform"], [2, 4])
        self.assertEqual(results["point.snapshot"][self.pid]["value"], 42)
        with patch.object(window.storage, "stats", side_effect=RuntimeError(window.paths.root)):
            error = self.call("storage.stats")["error"]
        self.assertEqual(error["code"], "internal")
        self.assertNotIn(Path(self.base).name, str(error))
        other = blank_project("另一个工程")
        window._swap_project(other, create_project_dir(str(Path(self.base, "next")), other))
        self.assertEqual(self.ok("api.describe")["project"]["name"], other.name)
        self.assertEqual(self.ok("project.info")["name"], other.name)
        self.assertEqual(self.call("point.read", pid=self.pid)["error"]["code"], "not_found")

    def test_query_limits_precede_large_work(self):
        self.agent.set_mode("read")
        for name, params in (
            ("point.read_many", {"pids": [self.pid] * 257}),
            ("point.read_many", {"pids": [{}]}),
            ("history.query", {"pids": [self.pid] * 33}),
            ("history.query", {"pids": [self.pid], "limit": -1}),
            ("history.query", {"pids": [self.pid], "limit": 5001}),
            ("alarm.list", {"limit": True}), ("alarm.list", {"limit": 501}),
        ):
            self.assertEqual(self.call(name, **params)["error"]["code"], "bad_request")
        self.window.engine.tags.update(self.pid, [1] * 65537)
        self.assertEqual(self.call("point.snapshot")["error"]["code"], "bad_request")
        self.assertEqual(self.call("point.read", pid=self.pid)["error"]["code"], "bad_request")

    def test_control_uses_window_actions_and_leaves_project_dirty(self):
        self.agent.set_mode("control")
        window = self.window
        for name in self.ok("ui.state")["pages"]:
            self.assertEqual(self.ok("ui.navigate", page=name)["page"], name)
        self.assertEqual(self.ok("ui.navigate", page="运行监视")["page"], "dashboard")
        matches = self.ok("ui.search", query="PCS 交流侧 相电压")
        self.assertEqual(matches["matches"], 3)
        self.assertFalse(matches["truncated"])
        self.assertEqual(matches["pids"], [f"储能变流器PCS.{phase}相电压" for phase in "ABC"])
        self.assertEqual(window.dashboard_page.search_box.text(), "PCS 交流侧 相电压")
        self.assertEqual(self.call("ui.navigate", page="other")["error"]["code"], "bad_request")
        with patch.object(window, "start_engine") as start, patch.object(window, "stop_engine") as stop:
            self.ok("engine.start")
            self.ok("engine.stop")
            start.assert_called_once_with()
            stop.assert_called_once_with()
        self.assertEqual(self.call("scope.add", pid="missing")["error"]["code"], "not_found")
        self.assertIn(self.pid, self.ok("scope.add", pid=self.pid)["channels"])
        self.assertTrue(self.ok("ui.state")["dirty"])
        self.assertEqual(self.call("app.close")["error"]["code"], "not_ready")

    def test_search_preserves_group_and_card_order_and_limits_pids(self):
        self.agent.set_mode("control")
        project = blank_project()
        device = project.devices[0]
        device.points = [PointDef(f"point{i}", group="A" if i < 60 else "B") for i in range(110)]
        self.window._swap_project(project, create_project_dir(str(Path(self.base, "many")), project))
        page = self.window.dashboard_page
        a, b = page.group_rows()
        page.move_group(b[0], a[0], "above")
        ids = page.group_order(b[0])
        page.move_pid(ids[1], ids[0])
        result = self.ok("ui.search", query="point")
        self.assertEqual(result["matches"], 110)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["pids"], (page.group_order(b[0]) + page.group_order(a[0]))[:100])

    def test_real_preview_closes_before_accepting_close(self):
        from icomm.ui.startup_splash import StartupSplash

        self.agent.set_mode("control")
        self.ok("startup.preview")
        self.app.processEvents()
        preview = self.window.findChild(StartupSplash)
        self.assertTrue(preview.isVisible())
        self.assertEqual(self.call("app.close")["error"]["code"], "not_ready")
        QTest.keyClick(preview, Qt.Key_Escape)
        QTest.qWait(50)
        self.assertTrue(self.ok("api.ping")["pong"])
        self.assertTrue(self.window.isVisible())

    def test_animation_only_and_modal_guard(self):
        self.agent.set_mode("control")
        with patch("icomm.ui.startup_splash.preview_splash") as preview:
            self.ok("startup.preview", style="pulse")
            preview.assert_called_once_with(self.window, "pulse")
        self.assertEqual(self.ok("startup.get")["startup_animation_style"], "aurora")
        self.ok("startup.animation", mode="always", style="pulse")
        cfg = load_settings(self.base)
        self.assertTrue(cfg.startup_animation_seen)
        self.assertEqual((cfg.startup_animation, cfg.startup_animation_style), ("always", "pulse"))
        self.assertEqual(cfg.startup_scope_host, "private.example")
        self.assertEqual(self.call("startup.animation", mode="invalid")["error"]["code"], "bad_request")
        modal = QDialog(self.window)
        modal.setModal(True)
        modal.show()
        self.addCleanup(modal.close)
        self.assertEqual(self.call("ui.navigate", page="scope")["error"]["code"], "not_ready")

    def test_conflict_before_project_loader_and_network_tasks(self):
        self.agent.set_mode("read")
        loader = Mock()
        args = SimpleNamespace(agent="control", agent_name=self.name, sim=True)
        runtime = StartupRuntime(self.app, args, self.base, AppSettings(), loader)
        self.addCleanup(runtime.deleteLater)
        with self.assertRaises(RuntimeError):
            runtime.start()
        loader.assert_not_called()
        self.assertTrue(self.ok("api.ping")["pong"])

    def test_close_refuses_busy_and_rechecks_dirty_after_reply(self):
        self.agent.set_mode("control")
        window = self.window
        with patch.object(window, "_simulator", object()):
            self.assertEqual(self.call("app.close")["error"]["code"], "not_ready")
        with patch.object(window.scope_page.external_scope, "_request", object()):
            self.assertEqual(self.call("app.close")["error"]["code"], "not_ready")
        with patch.object(QApplication, "topLevelWidgets", return_value=[window]):
            self.assertTrue(self.ok("app.close")["closing"])
            window._dirty = True
            QTest.qWait(220)
            self.assertTrue(window.isVisible())
            window._dirty = False
            self.assertTrue(self.ok("app.close")["closing"])
            self.assertTrue(window.isVisible())
            QTest.qWait(220)
            self.assertFalse(window.isVisible())
