"""传输层契约及进程内直连。

本机跨进程调用见 :mod:`icomm.api.local_agent`。该模块由 Qt 界面按需加载，
仅允许本机当前用户连接。每个连接接收一条请求，并返回一个标准响应信封。
具体允许的方法和操作权限由调用方提供的 handler 决定。

传输层不负责启动采集或持有工程锁。服务的启停与权限设置由调用方管理。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .envelope import ApiRequest, ApiResponse
from .service import ApiService


@runtime_checkable
class Transport(Protocol):
    """所有传输方式的共同点：有个名字，能起服务，能停。"""

    #: 传输名（``http`` / ``ws`` / ``pipe`` / ``inproc``），出现在日志与能力清单里
    name: str

    def serve(self, service: ApiService) -> None:
        """开始服务。阻塞与否由实现决定，但必须能被 :meth:`shutdown` 叫停。"""
        ...

    def shutdown(self) -> None:
        """停止服务（释放端口/句柄，结束线程）。要允许重复调用。"""
        ...


class DirectTransport:
    """进程内直连，例如 ``DirectTransport(service).call("point.read", pid="PCS.Pset")``。"""

    name = "inproc"

    def __init__(self, service: ApiService) -> None:
        self.service = service
        self._serving = False

    def serve(self, service: ApiService | None = None) -> None:  # pragma: no cover - 无实际动作
        if service is not None:
            self.service = service
        self._serving = True

    def shutdown(self) -> None:  # pragma: no cover - 无实际动作
        self._serving = False

    def call(self, method: str, **params: Any) -> ApiResponse:
        """按方法名 + 关键字参数调一次，拿到完整响应（``.ok`` / ``.result`` / ``.code``）。"""
        return self.service.call(method, params)

    def call_dict(self, method: str, **params: Any) -> dict[str, Any]:
        """同上，但直接给可 JSON 化的 dict（脚本里再存文件/转发最方便）。"""
        return self.service.call(method, params).to_dict()

    def request(self, request: ApiRequest) -> ApiResponse:
        return self.service.handle(request)


__all__ = ["DirectTransport", "Transport"]
