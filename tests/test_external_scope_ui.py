"""Offscreen menu → worker → SCPI → plot tests, using an in-memory instrument."""

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QComboBox, QDialogButtonBox, QPushButton

from icomm.core import project, project_store
from icomm.ui.main_window import MainWindow
from tests.test_external_scope_protocol import FakeScope


class ExternalScopeUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        sample = project.bess_project()
        paths = project_store.create_project_dir(str(Path(directory.name) / "project"), sample)
        self.window = MainWindow(sample, paths, workdir=directory.name, base_dir=directory.name)
        self.window.settings.confirm_on_exit = False
        self.addCleanup(self.window.close)
        self.window.show()
        self.page = self.window.scope_page
        self.pane = self.page.external_scope
        self.instrument = FakeScope()
        connector_patch = patch(
            "icomm.external_scope.socket.create_connection", side_effect=self.instrument.connect
        )
        self.connector = connector_patch.start()
        self.addCleanup(connector_patch.stop)

    def open_tool(self):
        tools = next(a.menu() for a in self.window.menuBar().actions() if a.text().startswith("工具"))
        observe = next(a.menu() for a in tools.actions() if a.text() == "观察")
        next(a for a in observe.actions() if a.text() == "外接示波器").trigger()
        self.assertIs(self.window.stack.currentWidget(), self.page)
        self.assertEqual(self.page.source_combo.currentData(), "external")
        self.pane.host_edit.setText("scope.example")

    def finish_request(self):
        deadline = time.monotonic() + 3
        while self.pane._request is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(self.pane._request, "UI did not consume the worker result")

    def test_menu_identification_single_frame_and_project_source(self):
        original_channels = list(self.page.canvas.channels)
        self.assertEqual(self.page.source_combo.currentData(), "project")
        self.open_tool()
        self.assertEqual(self.instrument.commands, [])
        self.assertFalse(self.pane.web_button.isEnabled())
        self.pane.port_spin.setValue(15025)
        self.pane.identify_button.click()
        self.finish_request()
        self.assertEqual(self.instrument.commands, ["*IDN?"])
        for field in self.instrument.idn.split(","):
            self.assertIn(field, self.pane.identity_label.text())
        with patch.object(QDesktopServices, "openUrl", return_value=True) as browser:
            self.pane.web_button.click()
            self.assertEqual(browser.call_args.args[0].toString(), "http://scope.example/")

        self.pane.channel_combo.setCurrentIndex(self.pane.channel_combo.findData(3))
        self.pane.read_button.click()
        self.finish_request()
        self.assertEqual(self.instrument.commands.count(":WAV:DATA?"), 1)
        self.assertEqual(self.instrument.commands.count("*IDN?"), 2)
        self.assertIn(":WAV:SOUR C3", self.instrument.commands)
        self.assertTrue(all(address == ("scope.example", 15025)
                            for address, _ in self.instrument.connections))
        canvas = self.pane.canvas
        signal, = canvas.channels
        self.assertEqual((signal.name, signal.unit), ("CH3", "V"))
        self.assertEqual(tuple(signal.values), (-7.5, -2.3046875, -2.24609375, 2.5))
        self.assertAlmostEqual(signal.interval_seconds, 2e-9, delta=1e-15)
        self.assertAlmostEqual(canvas.array_time_at(signal, 0), -1.5e-6, delta=1e-15)
        self.assertAlmostEqual(canvas.array_time_at(signal, 1), -1.494e-6, delta=1e-15)
        canvas.set_cursor("A", 0)
        canvas.set_cursor("B", 1)
        for label in ("-7.5 V", "2.5 V", "6ns", "+10 V"):
            self.assertIn(label, self.pane.cursor_label.text())
        self.assertFalse(canvas.grab().isNull())
        self.page.source_combo.setCurrentIndex(self.page.source_combo.findData("project"))
        self.assertIs(self.page.canvas.channels[0], original_channels[0])
        self.assertEqual(self.page.canvas.channels, original_channels)

    def test_unknown_instrument_can_be_identified_without_vendor_commands(self):
        self.open_tool()
        self.instrument.idn = "Other Manufacturer,SDS3034X HD,SN-A,9.9"
        self.pane.identify_button.click()
        self.finish_request()
        self.assertEqual(self.instrument.commands, ["*IDN?"])
        self.assertIn("Other Manufacturer", self.pane.identity_label.text())
        self.assertFalse(self.pane.web_button.isEnabled())
        self.assertFalse(self.pane.read_button.isEnabled())
        self.assertFalse(self.pane.canvas.channels)
        dialog = self.pane._profile_dialog
        self.assertIsNotNone(dialog)
        models = dialog.findChild(QComboBox, "externalScopeProfileChoices")
        self.assertEqual(models.count(), 1)
        contact = next(button for button in dialog.findChildren(QPushButton) if button.text() == "联系作者")
        with patch.object(QDesktopServices, "openUrl", return_value=True) as browser:
            contact.click()
            self.assertEqual(browser.call_args.args[0].toString(),
                             "https://github.com/Artorias-Adon/VVVPrefect-elec-Tools/issues")
        self.pane.host_edit.setText("another.example")
        self.assertIsNone(self.pane._profile_dialog)
        self.assertEqual(self.pane.identity_label.text(), "")
        self.assertTrue(self.pane.identify_button.isEnabled())

    def test_manual_profile_is_only_offered_after_automatic_match_fails(self):
        self.open_tool()
        self.instrument.idn = "SIGLENT,Future Scope,SYNTHETIC,1.0"
        self.pane.read_button.click()
        self.finish_request()
        self.assertEqual(self.instrument.commands, ["*IDN?"])
        dialog = self.pane._profile_dialog
        self.assertIsNotNone(dialog)
        models = dialog.findChild(QComboBox, "externalScopeProfileChoices")
        self.assertEqual(models.count(), 2)
        models.setCurrentIndex(1)
        buttons = dialog.findChild(QDialogButtonBox)
        buttons.button(QDialogButtonBox.Ok).click()
        self.assertIsNone(self.pane._profile_dialog)
        self.assertEqual(self.pane.channel_combo.count(), 1)
        self.assertEqual(self.instrument.commands, ["*IDN?"])
        self.pane.read_button.click()
        self.finish_request()
        self.assertTrue(self.pane.canvas.channels)
        self.pane.port_spin.setValue(15026)
        self.assertIsNone(self.pane._manual_profile)
        self.assertEqual(self.pane.channel_combo.count(), 4)

    def test_subnanosecond_cursors_use_the_same_sample_for_time_and_voltage(self):
        self.open_tool()
        self.instrument.interval_s = 0.25e-9
        # The 0.5 µs/div instrument window has ten divisions. Place the
        # trigger on the third sample to exercise both sides of zero.
        self.instrument.delay = 2.5e-6 - 0.5e-9
        self.pane.read_button.click()
        self.finish_request()
        canvas = self.pane.canvas
        channel, = canvas.channels
        self.assertAlmostEqual(channel.interval_seconds, 0.25e-9, delta=1e-16)
        self.assertIn("250ps", self.pane.frame_label.text())
        canvas.set_cursor("A", 0.26)
        canvas.set_cursor("B", 0.73)
        label = self.pane.cursor_label.text()
        self.assertIn("-250ps / -2.30469 V", label)
        self.assertIn("0ps / -2.24609 V", label)
        self.assertIn("Δt 250ps", label)

    def test_endpoint_change_and_shutdown_during_slow_request(self):
        self.open_tool()
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        def delayed(address, timeout):
            entered.set()
            release.wait(2)
            try:
                return self.instrument.connect(address, timeout)
            finally:
                done.set()
        self.connector.side_effect = delayed
        try:
            self.pane.identify_button.click()
            self.assertTrue(entered.wait(1))
            self.assertFalse(self.pane.identify_button.isEnabled())
            self.pane.host_edit.setText("different.example")
            release.set()
            self.finish_request()
            self.assertFalse(self.pane.web_button.isEnabled())
            self.assertEqual(self.pane.identity_label.text(), "")
            release.clear()
            entered.clear()
            done.clear()
            self.pane.identify_button.click()
            self.assertTrue(entered.wait(1))
            self.window.close()
            self.assertIsNone(self.pane._request)
            self.assertFalse(self.pane._poll.isActive())
        finally:
            release.set()
            self.assertTrue(done.wait(1))


if __name__ == "__main__":
    unittest.main()
