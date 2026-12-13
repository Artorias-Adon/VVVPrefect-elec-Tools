"""当前用户的本机 Agent 通道。每个连接只传一对 UTF-8 JSON 信封，各以 LF 结尾。

服务端在 Qt 主线程异步收发。handler 同步执行，须限制自身工作量。
阻塞式 send_request 供独立客户端进程使用，不应在服务端的 GUI 线程调用。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import time
from typing import Callable

from PySide6.QtCore import QCoreApplication, QLockFile, QObject, QThread, QTimer, Slot
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .envelope import BAD_REQUEST, INTERNAL, NOT_READY, ApiError, ApiRequest, ApiResponse

_REQUEST_LIMIT = 64 * 1024
_RESPONSE_LIMIT = 4 * 1024 * 1024
_MAX_CLIENTS = 8
_CLIENT_TIMEOUT_MS = 5000
_IN_USE = "本机 Agent 实例名已被占用或当前用户无权使用，请更换实例名"


def validate_instance(instance: str) -> str:
    if not isinstance(instance, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", instance):
        raise ValueError("实例名须为 1 至 48 个英文字母、数字、下划线或短横线")
    return instance


if os.name == "nt":
    import ctypes
    from ctypes import wintypes as win

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _security = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel.CreateNamedPipeW.restype = win.HANDLE
    _kernel.CreateFileW.restype = win.HANDLE

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [("size", win.DWORD), ("descriptor", win.LPVOID), ("inherit", win.BOOL)]

    def _sid_string(sid: win.LPVOID) -> str:
        text = win.LPWSTR()
        if not _security.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise PermissionError("无法核对本机账户身份")
        try:
            return text.value
        finally:
            _kernel.LocalFree(text)

    def _user_sid() -> str:
        # GetCurrentProcessToken() 的伪句柄为 -4。TokenUser 以 SID 指针开头。
        token = ctypes.create_string_buffer(256)
        length = win.DWORD()
        if not _security.GetTokenInformation(win.HANDLE(-4), 1, token, len(token), ctypes.byref(length)):
            raise PermissionError("无法获取当前账户身份")
        return _sid_string(win.LPVOID.from_buffer(token))

    def _listen_windows(server: QLocalServer, name: str) -> bool:
        # Qt 允许多个服务端共享同一管道。用首个实例原子占名并设置整条管道的 DACL，
        # 显式拒绝网络登录 (NU)，只授予当前 SID 访问权。Qt 建好监听实例后释放占位句柄。
        sid = _user_sid()
        sddl = f"O:{sid}D:P(D;;GA;;;NU)(A;;GA;;;{sid})"
        descriptor = win.LPVOID()
        if not _security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None
        ):
            raise PermissionError("无法设置本机 Agent 访问权限")
        try:
            attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
            # 与 QLocalServer 的双向字节管道、最大实例数和默认等待时间一致。
            first_instance, duplex, reject_remote = 0x00080000, 3, 8
            handle = _kernel.CreateNamedPipeW(
                "\\\\.\\pipe\\" + name, first_instance | duplex, reject_remote, 255, 4096, 4096, 3000,
                ctypes.byref(attributes),
            )
            if handle == win.HANDLE(-1).value:
                raise RuntimeError(_IN_USE)
            try:
                return server.listen(name)
            finally:
                _kernel.CloseHandle(win.HANDLE(handle))
        finally:
            _kernel.LocalFree(descriptor)

    def _connect_windows(client: QLocalSocket, name: str) -> None:
        # 打开句柄时就指定 SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS。
        # 即使管道名被抢占，也不允许对方以调用者（可能是管理员）的身份操作。
        flags = 0x40000000 | 0x00100000  # FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT
        handle = _kernel.CreateFileW("\\\\.\\pipe\\" + name, 0xC0000000, 0, None, 3, flags, None)
        if handle == win.HANDLE(-1).value:
            raise ConnectionError("无法连接本机 Agent，请确认服务已启用且实例名一致")
        if not client.setSocketDescriptor(handle):
            _kernel.CloseHandle(win.HANDLE(handle))
            raise ConnectionError("无法接入本机 Agent 管道")
        # 发送请求之前还需确认接收方归当前账户所有。
        owner, descriptor = win.LPVOID(), win.LPVOID()
        if _security.GetSecurityInfo(
            win.HANDLE(client.socketDescriptor()), 6, 1, ctypes.byref(owner),
            None, None, None, ctypes.byref(descriptor),
        ):
            raise PermissionError("无法核对本机 Agent 所有者")
        try:
            if _sid_string(owner) != _user_sid():
                raise PermissionError("本机 Agent 属于其他账户")
        finally:
            _kernel.LocalFree(descriptor)


def _endpoint(instance: str) -> str:
    instance = validate_instance(instance)
    if os.name == "nt":
        # Windows 管道名忽略大小写，对区分大小写的实例名取摘要。
        key = hashlib.sha256(f"{_user_sid()}:{instance}".encode()).hexdigest()
        return "VVPhmi-agent-" + key[:32]
    # macOS 不一定检查套接字自身的权限，必须再限制父目录访问。短路径适配 sun_path。
    directory = Path("/tmp") / f"vvphmi-agent-{os.geteuid()}"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
    except OSError:
        raise PermissionError("无法访问本机 Agent 专用目录") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("本机 Agent 专用目录权限不安全")
    return str(directory / (instance + ".sock"))


def _claim_unix(name: str) -> QLockFile:
    lock = QLockFile(name + ".lock")
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise RuntimeError(_IN_USE)
    try:
        path = Path(name)
        if os.path.lexists(path):
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise RuntimeError(_IN_USE)
            # 仅明确拒绝连接才视为失效。超时、队列已满等情况不能删除已有实例。
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex(name) != errno.ECONNREFUSED:
                    raise RuntimeError(_IN_USE)
            if not os.path.samestat(info, path.lstat()) or not QLocalServer.removeServer(name):
                raise RuntimeError(_IN_USE)
        return lock
    except (OSError, RuntimeError):
        lock.unlock()
        raise RuntimeError(_IN_USE) from None


def _encode(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _decode(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON 信封必须是对象")
    # 拒绝 JSON 解码器默认接受的 NaN、无穷值和孤立代理项。
    _encode(data)
    return data


def _failure(code: str, message: str, request: ApiRequest | None = None) -> bytes:
    return _encode(ApiResponse.failure(request, ApiError(code, message)).to_dict())


class LocalAgentServer(QObject):
    """主线程内的单次请求服务。停止时立即废弃所有未完成连接。"""

    def __init__(self, handler: Callable[[dict], dict], parent: QObject | None = None):
        super().__init__(parent)
        self._handler = handler
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.UserAccessOption)
        self._server.setMaxPendingConnections(_MAX_CLIENTS)
        self._server.newConnection.connect(self._accept)
        self._lock: QLockFile | None = None
        self._clients: dict[QLocalSocket, bool] = {}  # True 表示已经收到一条请求
        self._handling = False

    def start(self, instance: str = "default") -> None:
        app = QCoreApplication.instance()
        if app is None or self.thread() != app.thread() or QThread.currentThread() != app.thread():
            raise RuntimeError("请在 Qt 主线程启动本机 Agent")
        if self._server.isListening():
            raise RuntimeError("本机 Agent 已启动")
        name = _endpoint(instance)
        try:
            if os.name == "nt":
                listening = _listen_windows(self._server, name)
            else:
                self._lock = _claim_unix(name)
                listening = self._server.listen(name)
            if not listening:
                raise RuntimeError("无法监听本机 Agent，请核对实例名是否被占用或目录权限是否正常")
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        self._server.close()
        for client in list(self._clients):
            self._drop(client)
        if self._lock:
            self._lock.unlock()
            self._lock = None

    def _drop(self, client: QLocalSocket) -> None:
        if self._clients.pop(client, None) is not None:
            client.abort()
            client.deleteLater()

    @Slot()
    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            if len(self._clients) >= _MAX_CLIENTS:
                client.abort()
                client.deleteLater()
                continue
            self._clients[client] = False
            client.setReadBufferSize(_REQUEST_LIMIT + 1)
            timer = QTimer(client)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda sock=client: self._drop(sock))
            timer.start(_CLIENT_TIMEOUT_MS)
            client.disconnected.connect(lambda sock=client: self._drop(sock))
            client.readyRead.connect(lambda sock=client: self._read(sock))
            self._read(client)

    def _read(self, client: QLocalSocket) -> None:
        if self._clients.get(client) is not False:
            return
        if not client.canReadLine() and client.bytesAvailable() <= _REQUEST_LIMIT:
            return
        self._clients[client] = True
        raw = bytes(client.read(_REQUEST_LIMIT + 1))
        if not raw.endswith(b"\n") or b"\n" in raw[:-1] or client.bytesAvailable():
            reply = _failure(BAD_REQUEST, "每次连接只接受一行不超过 64 KiB 的请求")
        else:
            reply = self._dispatch(raw[:-1])
        if client in self._clients:  # handler 期间可能已停用接口或断开
            client.write(reply + b"\n")
            client.disconnectFromServer()

    def _dispatch(self, raw: bytes) -> bytes:
        try:
            payload = _decode(raw)
            request = ApiRequest.from_dict(payload)
        except ApiError as exc:
            return _failure(exc.code, exc.message)
        except (ValueError, OverflowError, RecursionError):
            return _failure(BAD_REQUEST, "请输入有效的 UTF-8 JSON 请求对象")
        # handler 可能弹出对话框并进入嵌套事件循环，不能在其中重入另一个操作。
        if self._handling:
            return _failure(NOT_READY, "正在处理其他请求，请稍后重试", request)
        self._handling = True
        try:
            response = self._handler(payload)
            # ApiService 内部错误可能附带调用栈和本机路径，不能直接发给外部脚本。
            if response.get("ok") is False and response["error"]["code"] == INTERNAL:
                return _failure(INTERNAL, "本机 Agent 处理请求失败", request)
            encoded = _encode(response)
            if len(encoded) > _RESPONSE_LIMIT:
                return _failure(INTERNAL, "响应超过 4 MiB，请缩小查询范围", request)
            return encoded
        except Exception:
            return _failure(INTERNAL, "本机 Agent 处理请求失败", request)
        finally:
            self._handling = False


def send_request(payload: dict, instance: str = "default", timeout_ms: int = 5000) -> dict:
    """阻塞调用一次。连接、写入和读取共享同一截止时间，失败后不自动重发。"""
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 2**31 - 1:
        raise ValueError("超时时间必须是正整数毫秒数")
    if not isinstance(payload, dict):
        raise ValueError("请求必须是 JSON 对象")
    raw = _encode(payload)
    if len(raw) > _REQUEST_LIMIT:
        raise ValueError("请求不能超过 64 KiB")
    deadline = time.monotonic() + timeout_ms / 1000

    def remaining() -> int:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("本机 Agent 请求超时")
        return max(1, int(seconds * 1000))

    client = QLocalSocket()
    client.setReadBufferSize(_RESPONSE_LIMIT + 1)
    try:
        name = _endpoint(instance)
        if os.name == "nt":
            _connect_windows(client, name)
        else:
            client.connectToServer(name)
            if not client.waitForConnected(remaining()):
                raise ConnectionError("无法连接本机 Agent，请确认服务已启用且实例名一致")
        if client.write(raw + b"\n") != len(raw) + 1:
            raise ConnectionError("无法发送本机 Agent 请求")
        # 部分 PySide 构建在 waitFor* 时持续持有 GIL。短时等待并交还执行权，
        # 让同进程的其它 Python 线程也能处理请求、计时和关停。
        while client.bytesToWrite():
            if not client.waitForBytesWritten(min(20, remaining())) and client.bytesToWrite():
                if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                    raise ConnectionError("本机 Agent 已断开")
                time.sleep(0.001)
        while not client.canReadLine():
            if client.bytesAvailable() > _RESPONSE_LIMIT:
                raise ValueError("响应超过 4 MiB")
            if not client.waitForReadyRead(min(20, remaining())) and not client.canReadLine():
                if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                    raise ConnectionError("本机 Agent 未返回完整响应")
                time.sleep(0.001)
        reply = bytes(client.read(_RESPONSE_LIMIT + 1))
        if not reply.endswith(b"\n") or b"\n" in reply[:-1]:
            raise ValueError("本机 Agent 响应过长或格式错误")
        try:
            return _decode(reply[:-1])
        except (ValueError, OverflowError, RecursionError):
            raise ValueError("本机 Agent 返回了无效的 JSON 响应") from None
    finally:
        client.abort()


__all__ = ["LocalAgentServer", "send_request", "validate_instance"]
