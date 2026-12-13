"""本机 Agent IPC 集成测试。每次使用独立实例名，不接触工程、设置或网络。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QProcess, QTimer
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication

from icomm.api import local_agent as ipc
from icomm.api.envelope import ApiRequest, ApiResponse


_PING = {"method": "api.ping", "id": "一"}
_RAW = json.dumps(_PING, ensure_ascii=False).encode() + b"\n"


class LocalAgentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.name = "test-" + uuid.uuid4().hex
        self.address = ipc._endpoint(self.name)
        self.calls = []
        self.respond = lambda payload: ApiResponse.success(ApiRequest.from_dict(payload), "好").to_dict()
        self.server = ipc.LocalAgentServer(self.handle)
        self.server.start(self.name)
        self.addCleanup(self.server.stop)

    def handle(self, payload):
        self.calls.append((threading.get_ident(), payload))
        return self.respond(payload)

    def wait_for(self, predicate, timeout=5):
        end = time.monotonic() + timeout
        while not predicate() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(predicate(), "本机 IPC 等待超时")

    def call(self, payload=_PING):
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(ipc.send_request, payload, self.name, 3000)
            self.wait_for(result.done)
            return result.result()

    def connect(self):
        client = QLocalSocket()
        self.addCleanup(client.abort)
        client.connectToServer(self.address)
        self.assertTrue(client.waitForConnected(1000))
        return client

    def read_line(self, client):
        self.wait_for(client.canReadLine)
        return json.loads(bytes(client.readLine()))

    def test_names_and_invalid_client_options(self):
        for name in ("default", "A_-12", "x" * 48):
            self.assertEqual(ipc.validate_instance(name), name)
        for name in ("", "x" * 49, "abc\n", "空", ".", "../foo", "a\\b", 0, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                ipc.validate_instance(name)
        for timeout in (0, -1, True, 2**32):
            with self.assertRaises(ValueError):
                ipc.send_request(_PING, self.name, timeout)
        with self.assertRaises(ValueError):
            ipc.send_request({"method": "量" * 30000}, self.name)
        self.assertFalse(self.calls)

    def test_main_thread_and_large_reply(self):
        self.assertEqual(self.call(), {"id": "一", "ok": True, "result": "好", "version": 1})
        self.assertEqual(self.calls, [(threading.get_ident(), _PING)])
        self.respond = lambda _: {"id": "一", "ok": True, "version": 1, "result": "测" * 500000}
        # 与实际 CLI 一样分进程收发。让 Qt 连续处理套接字分片，避免轮询等待累积到请求期限。
        script = """
import sys
from PySide6.QtCore import QCoreApplication
from icomm.api.local_agent import send_request
app = QCoreApplication([])
reply = send_request({"method": "api.ping", "id": "一"}, sys.argv[1], timeout_ms=3000)
if reply != {"id": "一", "ok": True, "version": 1, "result": "测" * 500000}:
    raise AssertionError("Unexpected or incomplete large reply")
"""
        loop = QEventLoop()
        client = QProcess()
        client.setWorkingDirectory(str(Path(__file__).resolve().parents[1]))
        client.finished.connect(loop.quit)
        client.errorOccurred.connect(loop.quit)
        watchdog = QTimer(loop)
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(loop.quit)
        watchdog.start(15000)  # 包括解释器与 Qt 初始化，单次请求仍限 3000 ms。
        client.start(sys.executable, ["-B", "-c", script, self.name])
        try:
            loop.exec()
            self.assertTrue(watchdog.isActive(), "独立客户端进程超时")
            self.assertEqual(client.state(), QProcess.ProcessState.NotRunning, client.errorString())
            self.assertEqual(client.exitStatus(), QProcess.ExitStatus.NormalExit, client.errorString())
            self.assertEqual(client.exitCode(), 0, bytes(client.readAllStandardError()).decode(errors="replace"))
        finally:
            watchdog.stop()
            if client.state() != QProcess.ProcessState.NotRunning:
                client.kill()
                client.waitForFinished(5000)
        self.assertEqual(self.calls, [(threading.get_ident(), _PING)] * 2)
        self.respond = lambda _: {"ok": True, "result": "x" * ipc._RESPONSE_LIMIT}
        self.assertIn("4 MiB", self.call()["error"]["message"])

    def test_error_sanitization(self):
        def fail(_):
            raise RuntimeError("secret/internal.py")

        for handler in (fail, lambda _: {"ok": False, "error": {"code": "internal", "detail": "secret"}},
                        lambda _: {"ok": True, "result": float("nan")}):
            self.respond = handler
            response = self.call()
            self.assertEqual(response["error"]["code"], "internal")
            self.assertNotIn("secret", str(response))

    def test_split_request_and_one_reply_per_connection(self):
        sock = self.connect()
        sock.write(_RAW[:-1])
        self.wait_for(lambda: bool(self.server._clients))
        self.assertFalse(self.calls)
        sock.write(b"\n")
        self.assertTrue(self.read_line(sock)["ok"])
        self.wait_for(lambda: not self.server._clients)
        self.assertEqual(len(self.calls), 1)

    def test_request_exactly_at_limit(self):
        payload = {**_PING, "params": {"v": ""}}
        payload["params"]["v"] = "x" * (ipc._REQUEST_LIMIT - len(ipc._encode(payload)))
        self.assertTrue(self.call(payload)["ok"])
        self.assertEqual(self.calls[0][1], payload)

    def test_malformed_input_and_limits(self):
        for raw in (b"secret\n", b"[]\n", b"\xff\n", b'{"method": "a", "params":{"n":NaN}}\n',
                    b'{"method":"\\ud800"}\n', b"[" * 2000 + b"\n", _RAW + _RAW,
                    b"x" * (ipc._REQUEST_LIMIT + 1)):
            with self.subTest(prefix=raw[:10]):
                sock = self.connect()
                sock.write(raw)
                reply = self.read_line(sock)
                self.assertEqual(reply["error"]["code"], "bad_request")
                self.assertNotIn("secret", str(reply))
        self.assertFalse(self.calls)
        self.assertTrue(self.call()["ok"])

    def test_duplicate_and_immediate_restart_drop_old_clients(self):
        other = ipc.LocalAgentServer(self.handle)
        self.addCleanup(other.stop)
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                other.start(self.name)
            self.assertTrue(self.call()["ok"])
        client = self.connect()
        client.write(_RAW[:-1])
        self.wait_for(lambda: bool(self.server._clients))
        self.server.stop()
        self.server.stop()
        self.server.start(self.name)
        self.wait_for(lambda: client.state() == QLocalSocket.LocalSocketState.UnconnectedState)
        self.assertTrue(self.call()["ok"])
        self.assertEqual(len(self.calls), 4)

    def test_nested_event_loop_does_not_reenter_handler(self):
        second = self.connect()
        nested = []

        def enter_loop(_):
            second.write(_RAW)
            nested.append(self.read_line(second))
            return {"ok": True, "id": "一", "version": 1, "result": "done"}

        self.respond = enter_loop
        self.assertTrue(self.call()["ok"])
        self.assertEqual(nested[0]["error"]["code"], "not_ready")
        self.assertEqual(nested[0]["id"], _PING["id"])
        self.assertEqual(len(self.calls), 1)

    def test_stop_from_handler_drops_reply_and_pending_connection(self):
        def stop(_):
            self.server.stop()
            self.app.processEvents()
            return {"ok": True}

        self.respond = stop
        old = self.connect()
        old.write(_RAW[:-1])
        self.wait_for(lambda: bool(self.server._clients))
        with self.assertRaises(ConnectionError):
            self.call()
        self.wait_for(lambda: old.state() == QLocalSocket.LocalSocketState.UnconnectedState)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.server._clients)

    def test_idle_clients_limited_and_released(self):
        with patch.object(ipc, "_CLIENT_TIMEOUT_MS", 500):
            clients = [self.connect() for _ in range(ipc._MAX_CLIENTS)]
            self.wait_for(lambda: len(self.server._clients) == len(clients))
            excess = self.connect()
            self.wait_for(lambda: excess.state() == QLocalSocket.LocalSocketState.UnconnectedState)
            self.wait_for(lambda: not self.server._clients)
        self.assertFalse(self.calls)
        self.assertTrue(self.call()["ok"])

    def test_client_timeout_and_missing_server(self):
        start = time.monotonic()
        # 故意不调 GUI 事件循环，客户端必须按期退出，不能自动重发。
        with self.assertRaises(TimeoutError):
            ipc.send_request(_PING, self.name, 80)
        self.assertLess(time.monotonic() - start, 1.5)
        self.server.stop()
        with self.assertRaises(ConnectionError):
            ipc.send_request(_PING, self.name, 300)

    @unittest.skipUnless(os.name == "nt", "Windows 命名管道")
    def test_windows_client_requires_owner_before_writing_and_opens_anonymously(self):
        with patch.object(ipc._kernel, "CreateFileW", wraps=ipc._kernel.CreateFileW) as open_pipe, \
                patch.object(ipc, "_user_sid", side_effect=[ipc._user_sid(), "other"]):
            with self.assertRaises(PermissionError):
                ipc.send_request(_PING, self.name)
            self.assertEqual(open_pipe.call_args.args[5] & 0x00130000, 0x00100000)
        self.app.processEvents()
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == "nt", "Windows 命名管道")
    def test_windows_pipe_permissions_survive_listener_replenishment(self):
        import ctypes
        from ctypes import wintypes as win

        owner_and_dacl = 5

        def descriptor_text(descriptor):
            text = win.LPWSTR()
            try:
                self.assertTrue(ipc._security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    descriptor, 1, owner_and_dacl, ctypes.byref(text), None))
                return text.value
            finally:
                ipc._kernel.LocalFree(text)

        # Windows can render a well-known account SID as an SDDL alias, such as LA.
        sid = ipc._user_sid()
        expected_sddl = f"O:{sid}D:P(D;;FA;;;NU)(A;;FA;;;{sid})"
        expected_descriptor = win.LPVOID()
        self.assertTrue(ipc._security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            expected_sddl, 1, ctypes.byref(expected_descriptor), None))
        try:
            expected = descriptor_text(expected_descriptor)
        finally:
            ipc._kernel.LocalFree(expected_descriptor)

        for _ in range(10):
            client = self.connect()
            owner, descriptor = win.LPVOID(), win.LPVOID()
            result = ipc._security.GetSecurityInfo(win.HANDLE(client.socketDescriptor()), 6, owner_and_dacl,
                                                   ctypes.byref(owner), None, None, None,
                                                   ctypes.byref(descriptor))
            self.assertEqual(result, 0)
            try:
                self.assertEqual(descriptor_text(descriptor), expected)
            finally:
                ipc._kernel.LocalFree(descriptor)
            client.write(_RAW)
            self.assertTrue(self.read_line(client)["ok"])

    @unittest.skipIf(os.name == "nt", "Unix 域套接字")
    def test_unix_recovers_only_stale_socket(self):
        self.server.stop()
        path = Path(self.address)
        self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
        path.write_bytes(b"keep")
        try:
            with self.assertRaises(RuntimeError):
                self.server.start(self.name)
            self.assertEqual(path.read_bytes(), b"keep")
        finally:
            path.unlink()
        with socket.socket(socket.AF_UNIX) as active:
            active.bind(str(path))
            active.listen(1)
            with self.assertRaises(RuntimeError):
                self.server.start(self.name)
            self.assertTrue(path.is_socket())
        self.server.start(self.name)
        self.assertTrue(self.call()["ok"])

    def test_cross_process_conflict_and_recover_after_crash(self):
        script = """
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QTimer
from icomm.api.local_agent import LocalAgentServer
app = QCoreApplication([])
server = LocalAgentServer(lambda data: {"id": data["id"], "ok": True, "version": 1, "result": "child"})
server.start(sys.argv[1])
Path(sys.argv[2]).touch()
QTimer.singleShot(20000, app.quit)
app.exec()
"""
        self.server.stop()
        with tempfile.TemporaryDirectory() as folder:
            ready = Path(folder, "ready")
            repo = Path(__file__).resolve().parents[1]
            with subprocess.Popen([sys.executable, "-B", "-c", script, self.name, str(ready)], cwd=repo) as child:
                try:
                    self.wait_for(lambda: ready.exists() or child.poll() is not None, timeout=10)
                    self.assertTrue(ready.exists())
                    with self.assertRaises(RuntimeError):
                        self.server.start(self.name)
                    self.assertEqual(ipc.send_request(_PING, self.name)["result"], "child")
                finally:
                    child.kill()
                    child.wait(5)
        self.server.start(self.name)
        self.assertTrue(self.call()["ok"])
