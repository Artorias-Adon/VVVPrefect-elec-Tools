"""无界面的本机客户端。命令行和 MCP 共用白名单与一次性 IPC 调用。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import BinaryIO

from PySide6.QtCore import QCoreApplication

from icomm import APP_VERSION
from .agent_methods import CONTROL_METHODS, READ_METHODS
from .envelope import (
    API_VERSION, BAD_REQUEST, DENIED, INTERNAL, NOT_READY, TIMEOUT, UNKNOWN_METHOD,
    ApiError, ApiRequest, ApiResponse,
)
from .local_agent import send_request, validate_instance


_LIMIT = 64 * 1024  # 与本机 Agent 的单次请求上限一致
_METHODS = READ_METHODS | CONTROL_METHODS
_TOOL_NAMES = {name: "vvphmi_" + name.replace(".", "_") for name in _METHODS}
_TOOL_METHODS = {tool: name for name, tool in _TOOL_NAMES.items()}
_HANDSHAKE_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_REQUEST_VERSION = "2026-07-28"
_MCP = "io.modelcontextprotocol/"
_SERVER = {"name": "vvphmi", "version": APP_VERSION}
_INSTRUCTIONS = "仅连接本机已开启的 VVPhmi 实例。执行控制前请核对工程和用户授权。"
_KINDS = {
    "str": ("string", (str,)),
    "int": ("integer", (int,)),
    "float": ("number", (int, float)),
    "bool": ("boolean", (bool,)),
    "list": ("array", (list,)),
    "dict": ("object", (dict,)),
}


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("JSON 对象中有重复字段")
    return obj


def _parse(raw: bytes):
    if len(raw) > _LIMIT:
        raise ValueError("输入超过 64 KiB")
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    # json.loads 会接受 NaN、1e999 和孤立代理项，不能把它们传给 IPC 或 stdout。
    _json(value).encode("utf-8")
    return value


def _write(stream: BinaryIO, data: dict) -> None:
    stream.write(_json(data).encode("utf-8") + b"\n")
    stream.flush()


def _failed(code: str, message: str) -> dict:
    return ApiResponse.failure(None, ApiError(code, message)).to_dict()


def _available(spec: dict, control: bool) -> bool:
    """远端清单只能收窄授权。没有明确读写标记或参数声明的方法不开放。"""
    if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
        return False
    name = spec["name"]
    if name not in READ_METHODS and not (control and name in CONTROL_METHODS):
        return False
    if spec.get("mutates") is not (name in CONTROL_METHODS):
        return False
    params = spec.get("params")
    return isinstance(params, list) and all(
        isinstance(p, dict) and isinstance(p.get("name"), str)
        and isinstance(p.get("kind"), str) and p["kind"] in _KINDS
        and isinstance(p.get("required"), bool) for p in params
    )


class _Client:
    def __init__(self, instance: str, timeout_ms: int):
        try:
            self.instance = validate_instance(instance)
        except ValueError as exc:
            raise ApiError(BAD_REQUEST, str(exc)) from None
        if not 1 <= timeout_ms <= 2**31 - 1:
            raise ApiError(BAD_REQUEST, "超时时间须为正整数毫秒数")
        self.timeout_ms = timeout_ms
        self.hint = f"请以 --agent read --agent-name={instance} 启动 VVPhmi 后重新获取工具列表"

    def _send(self, method: str, params: dict) -> dict:
        if method not in _METHODS:
            raise ApiError(UNKNOWN_METHOD, "不支持此方法，请用 list 查看本机 Agent 能力")
        payload = ApiRequest(method, params).to_dict()
        if len(_json(payload).encode("utf-8")) > _LIMIT:
            raise ApiError(BAD_REQUEST, "完整请求超过 64 KiB")
        try:
            reply = send_request(payload, self.instance, self.timeout_ms)
        except PermissionError:
            raise ApiError(DENIED, "无法核对本机 Agent 访问权限") from None
        except TimeoutError:
            raise ApiError(TIMEOUT, "请求超时，请先检查执行状态，避免重复操作") from None
        except OSError:
            if method in CONTROL_METHODS:
                raise ApiError(NOT_READY, "连接中断，执行结果未知，请先核实状态，避免重复操作") from None
            raise ApiError(NOT_READY, "未收到本机 Agent 回复。" + self.hint) from None
        except ValueError:
            raise ApiError(INTERNAL, "本机 Agent 响应无效") from None
        if (not isinstance(reply, dict) or type(reply.get("ok")) is not bool
                or type(reply.get("version")) is not int or reply["version"] != API_VERSION
                or reply.get("id") != payload["id"]
                or (reply["ok"] and "result" not in reply)
                or (not reply["ok"] and not isinstance(reply.get("error"), dict))):
            raise ApiError(INTERNAL, "本机 Agent 响应无效")
        return reply

    def describe(self) -> dict:
        reply = self._send("api.describe", {})
        if not reply["ok"]:
            return reply
        info = reply["result"]
        if not isinstance(info, dict) or not isinstance(info.get("methods"), list):
            raise ApiError(INTERNAL, "本机 Agent 能力清单无效")
        control = info.get("read_only") is False and info.get("mode") == "control"
        methods = [spec for spec in info["methods"] if _available(spec, control)]
        return {**reply, "result": {**info, "methods": methods, "method_count": len(methods)}}

    def call(self, method: str, params: dict, *, mcp: bool = False) -> dict:
        if method == "api.describe":
            if params:
                raise ApiError(BAD_REQUEST, "api.describe 不接受参数")
            return self.describe()
        # 不缓存控制权限。桌面端重启、降级为只读后，旧工具也不可继续执行。
        if method in CONTROL_METHODS or (mcp and method in READ_METHODS):
            reply = self.describe()
            if not reply["ok"]:
                return reply
            methods = reply["result"]["methods"]
            spec = next((s for s in methods if s["name"] == method), None)
            if not spec:
                return _failed(DENIED, "当前实例未开放此方法，请重新获取能力清单")
            _check_arguments(spec, params)
        return self._send(method, params)


def _check_arguments(spec: dict, arguments: dict) -> None:
    params = {p["name"]: p for p in spec["params"]}
    if arguments.keys() - params.keys():
        raise ApiError(BAD_REQUEST, "参数中存在未声明字段")
    for name, param in params.items():
        if name not in arguments:
            if param["required"]:
                raise ApiError(BAD_REQUEST, f"缺少必填参数 {name}")
            continue
        value = arguments[name]
        if type(value) not in _KINDS[param["kind"]][1]:
            raise ApiError(BAD_REQUEST, f"参数 {name} 类型错误")
        if name == "pids" and not all(isinstance(pid, str) for pid in value):
            raise ApiError(BAD_REQUEST, "pids 应为点号字符串列表")


def _tool(spec: dict) -> dict:
    properties = {}
    required = []
    for p in spec["params"]:
        prop = {"type": _KINDS[p["kind"]][0]}
        if p["name"] == "pids":
            prop["items"] = {"type": "string"}
        if p.get("doc"):
            prop["description"] = p["doc"]
        if p["required"]:
            required.append(p["name"])
        elif p.get("default") is not None:
            prop["default"] = p["default"]
        properties[p["name"]] = prop
    return {
        "name": _TOOL_NAMES[spec["name"]],
        "description": spec.get("summary") or spec["name"],
        "inputSchema": {"type": "object", "properties": properties,
                        "required": required, "additionalProperties": False},
        "annotations": {"readOnlyHint": not spec["mutates"], "destructiveHint": spec["mutates"]},
    }


def _tools(client: _Client) -> list[dict]:
    try:
        reply = client.describe()
        if reply["ok"]:
            methods = sorted(reply["result"]["methods"], key=lambda item: item["name"])
            if methods:
                return [_tool(spec) for spec in methods]
    except ApiError:
        pass
    # 离线启动也要让 MCP 客户端完成发现。重连由后续请求触发，不自动重试控制命令。
    return [_tool({"name": "api.describe", "summary": "获取本机能力。离线时" + client.hint,
                   "params": [], "mutates": False})]


def _rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class _Session:
    def __init__(self, client: _Client):
        self.client = client
        self.initialized = False
        self.ready = False

    def handle(self, request) -> dict | None:
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or "result" in request or "error" in request
                or not isinstance(request.get("method"), str)
                or ("id" in request and type(request["id"]) not in (str, int))):
            return _rpc_error(None, -32600, "Invalid Request")
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            # 通知永不转发。尤其不能执行没有请求 ID 的 tools/call。
            if method == "notifications/initialized" and self.initialized and isinstance(params, dict):
                self.ready = True
            return None
        rid = request["id"]
        if not isinstance(params, dict):
            return _rpc_error(rid, -32602, "Invalid params")
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            return _rpc_error(rid, -32602, "Invalid metadata")
        # 新版逐请求协商，不能把上次请求的版本、身份或能力沿用到下一次。
        modern = _MCP + "protocolVersion" in meta
        if modern:
            version = meta[_MCP + "protocolVersion"]
            if not isinstance(version, str):
                return _rpc_error(rid, -32602, "Invalid protocol version")
            if version != _REQUEST_VERSION:
                response = _rpc_error(rid, -32022, "Unsupported protocol version")
                response["error"]["data"] = {"supported": [_REQUEST_VERSION], "requested": version}
                return response
            if not isinstance(meta.get(_MCP + "clientCapabilities"), dict):
                return _rpc_error(rid, -32602, "Missing client capabilities")
        if method == "server/discover" and modern:
            result = {
                "supportedVersions": [_REQUEST_VERSION],
                "capabilities": {"tools": {}},
                "_meta": {_MCP + "serverInfo": _SERVER},
                "instructions": _INSTRUCTIONS,
            }
        elif method == "initialize" and not modern:
            version = params.get("protocolVersion")
            if self.initialized or not isinstance(version, str) or not version:
                return _rpc_error(rid, -32602, "Invalid initialize request")
            self.initialized = True
            result = {
                "protocolVersion": version if version in _HANDSHAKE_VERSIONS else _HANDSHAKE_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": _SERVER,
                "instructions": _INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method not in ("tools/list", "tools/call"):
            return _rpc_error(rid, -32601, "Method not found")
        elif not modern and not self.ready:
            return _rpc_error(rid, -32600, "Initialize the session first")
        elif method == "tools/list":
            if params.get("cursor") is not None:
                return _rpc_error(rid, -32602, "Invalid cursor")
            result = {"tools": _tools(self.client)}
        else:
            name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(name, str) or name not in _TOOL_METHODS or not isinstance(args, dict):
                return _rpc_error(rid, -32602, "Invalid tool name or arguments")
            try:
                reply = self.client.call(_TOOL_METHODS[name], args, mcp=True)
            except ApiError as exc:
                reply = ApiResponse.failure(None, exc).to_dict()
            result = {"content": [{"type": "text", "text": _json(reply)}], "isError": not reply["ok"]}
        if modern:
            result["resultType"] = "complete"
            if method in ("server/discover", "tools/list"):
                result.update(ttlMs=0, cacheScope="private")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def _serve(client: _Client, source: BinaryIO, output: BinaryIO) -> None:
    session = _Session(client)
    while line := source.readline(_LIMIT + 2):
        frame = line.removesuffix(b"\r\n").removesuffix(b"\n")
        if len(frame) > _LIMIT:
            # 排空整行。过长输入的尾巴不能变成另一条可执行请求。
            while line and not line.endswith(b"\n"):
                line = source.readline(_LIMIT + 2)
            _write(output, _rpc_error(None, -32600, "Request exceeds 64 KiB"))
            continue
        try:
            request = _parse(frame)
        except (ValueError, RecursionError, OverflowError):
            response = _rpc_error(None, -32700, "Parse error")
        else:
            try:
                response = session.handle(request)
            except Exception:
                response = _rpc_error(request.get("id") if isinstance(request, dict) else None,
                                      -32603, "Internal error")
        if response is not None:
            _write(output, response)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ApiError(BAD_REQUEST, "命令参数错误，请用 --help 查看用法")


def _run(argv: list[str], source: BinaryIO, output: BinaryIO) -> int:
    parser = _Parser(description="连接已用 --agent read 或 --agent control 启动的本机 VVPhmi",
                     allow_abbrev=False)
    parser.add_argument("--instance", default="default", help="桌面端的 --agent-name")
    parser.add_argument("--timeout-ms", type=int, default=5000, help="单次 IPC 超时毫秒数")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="查询本机 Agent 的能力清单")
    call = commands.add_parser("call", help="调用清单内的方法")
    call.add_argument("method", metavar="METHOD")
    call.add_argument("params", nargs="?", default="{}", help="JSON 参数对象，- 表示读取 UTF-8 标准输入")
    commands.add_parser("mcp", help="启动 MCP stdio 服务")
    try:
        args = parser.parse_args(argv)
        client = _Client(args.instance, args.timeout_ms)
        if args.command == "mcp":
            _serve(client, source, output)
            return 0
        if args.command == "list":
            reply = client.describe()
        else:
            raw = source.read(_LIMIT + 1) if args.params == "-" else args.params.encode("utf-8")
            params = _parse(raw)
            if not isinstance(params, dict):
                raise ApiError(BAD_REQUEST, "调用参数须为 JSON 对象")
            reply = client.call(args.method, params)
        status = 0 if reply["ok"] else 1
    except ApiError as exc:
        reply = ApiResponse.failure(None, exc).to_dict()
        status = 2 if exc.code in (BAD_REQUEST, UNKNOWN_METHOD) else 3
    except (ValueError, RecursionError, OverflowError):
        reply = _failed(BAD_REQUEST, "请检查 UTF-8 JSON 参数（上限 64 KiB）")
        status = 2
    _write(output, reply)
    return status


def main(argv: list[str] | None = None) -> int:
    # 不把用户参数传给 Qt，保留引用直到所有阻塞式本机调用结束。
    _app = QCoreApplication.instance() or QCoreApplication([sys.argv[0]])
    try:
        return _run(sys.argv[1:] if argv is None else argv, sys.stdin.buffer, sys.stdout.buffer)
    except (BrokenPipeError, KeyboardInterrupt):
        return 1
    except Exception:
        _write(sys.stdout.buffer, _failed(INTERNAL, "本机客户端执行失败"))
        return 3
