"""终端与标准输入输出协议只连模拟实例，无需打开工程或设备。"""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

from icomm.api import ApiRequest, ApiResponse, optional, required
from icomm.api import agent_cli as cli
from tools.make_release_zip import make_zip


def _method(name, *params, control=False):
    return {"name": name, "summary": name, "mutates": control,
            "params": [param.to_dict() for param in params]}


def _manifest(control=False):
    return ApiResponse.success(result={
        "mode": "control" if control else "read",
        "read_only": not control,
        "methods": [
            _method("api.describe"),
            _method("point.read", required("pid")),
            _method("history.query", required("pids", "list"), optional("limit", "int", 1000)),
            _method("ui.navigate", required("page"), control=True),
            _method("point.write", control=True),
            _method("not.allowed"),
            _method("engine.stop"),  # 错误地声明为只读
        ],
    }).to_dict()


def _run(args, data=b""):
    stream = BytesIO()
    status = cli._run(args, BytesIO(data), stream)
    return status, [json.loads(line.decode("utf-8")) for line in stream.getvalue().splitlines()]


def _rpc(method, rid=1, **params):
    request = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        request["id"] = rid
    return json.dumps(request).encode() + b"\n"


def _hello(version="2025-11-25"):
    return (_rpc("initialize", 0, protocolVersion=version, capabilities={},
                 clientInfo={"name": "test", "version": "1"})
            + _rpc("notifications/initialized", None))


def _mcp(data):
    status, result = _run(["mcp"], data)
    assert status == 0
    return result


class ClientTest(unittest.TestCase):
    def setUp(self):
        sender = patch.object(cli, "send_request", return_value=_manifest())
        self.send = sender.start()
        self.addCleanup(sender.stop)

    def test_list_and_call(self):
        status, [reply] = _run(["--instance", "lab-1", "--timeout-ms", "1250", "list"])
        self.assertEqual(status, 0)
        self.send.assert_called_once_with(ApiRequest("api.describe").to_dict(), "lab-1", 1250)
        self.assertEqual(reply["result"]["method_count"], 3)
        self.send.return_value = ApiResponse.success(result={"value": "电压"}).to_dict()
        for source in ('{"pid":"测试.电压"}', "-"):
            status, [reply] = _run(["call", "point.read", source], '{"pid":"测试.电压"}'.encode("utf-8-sig"))
            self.assertEqual(status, 0)
            self.assertEqual(reply["result"]["value"], "电压")
            self.send.assert_called_with(ApiRequest("point.read", {"pid": "测试.电压"}).to_dict(),
                                         "default", 5000)

    def test_invalid_command_and_forbidden_method_never_connect(self):
        for args in ([], ["call"], ["--instance", "../x", "list"], ["--timeout-ms", "0", "list"],
                     ["call", "point.write", "{}"], ["call", "log.query"], ["call", "api.describe", '{"x":1}']):
            with self.subTest(args=args):
                status, [reply] = _run(args)
                self.assertEqual(status, 2)
                self.assertFalse(reply["ok"])
        self.send.assert_not_called()

    def test_bad_parameters_cannot_be_forwarded(self):
        for data in (b"", b"null", b"[]", b'{"pid":NaN}', b'{"pid":1e999}', b'{"pid":"\xff"}',
                     b'{"pid":"\\ud800"}', b'{"pid":"a","pid":"b"}', b"[" * 3000 + b"]" * 3000,
                     b'{"pid":"' + b"A" * (64 * 1024 - 10) + b'"}'):
            with self.subTest(size=len(data)):
                status, [reply] = _run(["call", "point.read", "-"], data)
                self.assertEqual((status, reply["error"]["code"]), (2, "bad_request"))
        self.send.assert_not_called()

    def test_control_permission_and_no_replay(self):
        status, [reply] = _run(["call", "ui.navigate", '{"page":"scope"}'])
        self.assertEqual((status, reply["error"]["code"]), (1, "denied"))
        self.send.assert_called_once_with(ApiRequest("api.describe").to_dict(), "default", 5000)
        self.send.reset_mock()
        self.send.side_effect = [_manifest(True), TimeoutError("private/path")]
        status, [reply] = _run(["call", "ui.navigate", '{"page":"scope"}'])
        self.assertEqual((status, reply["error"]["code"]), (3, "timeout"))
        self.assertNotIn("private", str(reply))
        self.assertEqual([c.args[0]["method"] for c in self.send.call_args_list], ["api.describe", "ui.navigate"])

    def test_malformed_capabilities_cannot_grant_control(self):
        for patch_info in ({"mode": "read"}, {"read_only": 0}, {"read_only": True}):
            manifest = _manifest(True)
            manifest["result"].update(patch_info)
            self.send.return_value = manifest
            status, [reply] = _run(["call", "ui.navigate", '{"page":"home"}'])
            self.assertEqual((status, reply["error"]["code"]), (1, "denied"))
        manifest = _manifest(True)
        manifest["result"]["methods"][3]["params"] = [{"kind": "any"}]
        self.send.return_value = manifest
        _, tools = _mcp(_hello() + _rpc("tools/list"))
        self.assertNotIn("vvphmi_ui_navigate", [t["name"] for t in tools["result"]["tools"]])
        self.assertTrue(all(c.args[0]["method"] == "api.describe" for c in self.send.call_args_list))

    def test_mcp_offline_discovery_and_reconnect(self):
        self.send.side_effect = [ConnectionError("local/path"), PermissionError("private"), _manifest()]
        init, ping, offline, call, online = _mcp(
            _hello("unknown") + _rpc("ping", "ping-1") + _rpc("tools/list", 2)
            + _rpc("tools/call", 3, name="vvphmi_api_describe") + _rpc("tools/list", 4)
        )
        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "ping-1", "result": {}})
        [tool] = offline["result"]["tools"]
        self.assertEqual(tool["name"], "vvphmi_api_describe")
        self.assertIn("--agent read", tool["description"])
        self.assertTrue(call["result"]["isError"])
        self.assertNotIn("private", str(call))
        self.assertEqual(len(online["result"]["tools"]), 3)

    def test_mcp_permission_change_and_generated_schema(self):
        self.send.side_effect = [_manifest(True), _manifest(False)]
        init, listed, denied = _mcp(
            _hello("2025-06-18") + _rpc("tools/list", 1)
            + _rpc("tools/call", 2, name="vvphmi_ui_navigate", arguments={"page": "dashboard"})
        )
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        self.assertEqual(set(tools), {"vvphmi_api_describe", "vvphmi_point_read",
                                      "vvphmi_history_query", "vvphmi_ui_navigate"})
        self.assertFalse(tools["vvphmi_ui_navigate"]["annotations"]["readOnlyHint"])
        schema = tools["vvphmi_history_query"]["inputSchema"]
        self.assertEqual(schema["required"], ["pids"])
        self.assertEqual(schema["properties"]["pids"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(schema["properties"]["limit"], {"type": "integer", "default": 1000})
        self.assertFalse(schema["additionalProperties"])
        self.assertTrue(denied["result"]["isError"])
        self.assertTrue(all(c.args[0]["method"] == "api.describe" for c in self.send.call_args_list))

    def test_mcp_per_request_discovery_does_not_initialize_a_session(self):
        version = "io.modelcontextprotocol/protocolVersion"
        meta = {version: "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
        discover, listed, called, missing, unsupported, incomplete = _mcp(
            _rpc("server/discover", 1, _meta=meta)
            + _rpc("tools/list", 2, _meta=meta)
            + _rpc("tools/call", 3, _meta=meta, name="vvphmi_api_describe")
            + _rpc("tools/call", 4, name="vvphmi_ui_navigate")
            + _rpc("tools/list", 5, _meta={**meta, version: "unknown"})
            + _rpc("tools/list", 6, _meta={version: "2026-07-28"})
        )
        self.assertEqual(discover["result"]["supportedVersions"], ["2026-07-28"])
        self.assertEqual(listed["result"]["cacheScope"], "private")
        self.assertEqual(listed["result"]["ttlMs"], 0)
        self.assertEqual(called["result"]["resultType"], "complete")
        self.assertEqual(missing["error"]["code"], -32600)
        self.assertEqual(unsupported["error"]["code"], -32022)
        self.assertEqual(incomplete["error"]["code"], -32602)
        self.assertEqual(self.send.call_count, 2)

    def test_mcp_tool_calls_validate_before_forwarding(self):
        self.send.side_effect = [_manifest()] * 4 + [ApiResponse.success(result={"value": 2}).to_dict()]
        _, bad_type, bad_ids, extra, valid = _mcp(
            _hello() + _rpc("tools/call", 1, name="vvphmi_history_query", arguments={"pids": ["a"], "limit": True})
            + _rpc("tools/call", 2, name="vvphmi_history_query", arguments={"pids": [1]})
            + _rpc("tools/call", 3, name="vvphmi_point_read", arguments={"pid": "a", "write": 1})
            + _rpc("tools/call", 4, name="vvphmi_point_read", arguments={"pid": "a"})
        )
        for bad in (bad_type, bad_ids, extra):
            self.assertTrue(bad["result"]["isError"])
        self.assertFalse(valid["result"]["isError"])
        self.assertEqual(json.loads(valid["result"]["content"][0]["text"])["result"], {"value": 2})
        self.send.assert_called_with(ApiRequest("point.read", {"pid": "a"}).to_dict(), "default", 5000)

    def test_mcp_malformed_and_notification_cannot_trigger_operations(self):
        data = (_rpc("tools/call", 1, name="vvphmi_ui_navigate") + _hello()
                + _rpc("tools/call", None, name="vvphmi_ui_navigate", arguments={"page": "scope"})
                + _rpc("tools/call", 2, name="vvphmi_point_write")
                + _rpc("tools/call", 3, name="vvphmi_ui_navigate", arguments=[])
                + _rpc("unsupported", 4)
                + _rpc("tools/list", False) + b"[]\n\xff\n"
                + b" " * (64 * 1024 + 2) + _rpc("tools/call", 5, name="vvphmi_ui_navigate")
                + _rpc("ping", 6))
        replies = _mcp(data)
        self.assertEqual([r["error"]["code"] for r in replies if "error" in r],
                         [-32600, -32602, -32602, -32601, -32600, -32600, -32700, -32600])
        self.assertEqual(replies[-1]["id"], 6)
        self.send.assert_not_called()


class EntryPointTest(unittest.TestCase):
    def test_offline_subprocess(self):
        entry = Path(__file__).resolve().parents[1] / "vvphmi_agent.py"
        instance = "offline-" + uuid.uuid4().hex
        with tempfile.TemporaryDirectory() as cwd:
            process = subprocess.run(
                [sys.executable, "-B", str(entry), "--instance", instance, "list"], cwd=cwd,
                capture_output=True, timeout=15, check=False,
            )
        self.assertEqual(process.returncode, 3, process.stderr.decode(errors="replace"))
        self.assertNotIn(b"Traceback", process.stderr)
        data = json.loads(process.stdout.decode("utf-8"))
        self.assertEqual(data["error"]["code"], "not_ready")
        self.assertIn(instance, data["error"]["message"])

    def test_zip_includes_only_the_fixed_agent_guide_from_the_repository(self):
        with tempfile.TemporaryDirectory() as folder:
            dist = Path(folder) / "dist"
            (dist / "_internal").mkdir(parents=True)
            for name in ("VVPhmi.exe", "VVPhmiAgent.exe", "extra.exe", "settings.json", "_internal/lib.dll"):
                (dist / name).touch()
            (dist / "AI-Agent.md").write_bytes(b"untrusted")
            path = Path(folder) / "app.zip"
            count, dropped = make_zip(str(dist), str(path))
            expected = (Path(__file__).resolve().parents[1] / "docs" / "agent.md").read_bytes()
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.read("AI-Agent.md"), expected)
                self.assertEqual(set(archive.namelist()), {
                    "VVPhmi.exe", "VVPhmiAgent.exe", "_internal/lib.dll", "AI-Agent.md",
                    "LICENSE", "THIRD-PARTY-LICENSES.md",
                })
        self.assertEqual(count, 6)
        self.assertEqual(set(dropped), {"extra.exe", "settings.json", "AI-Agent.md"})

    def test_zip_requires_the_guide_only_for_the_agent_build(self):
        with tempfile.TemporaryDirectory() as folder, patch("tools.make_release_zip.ROOT", folder):
            dist = Path(folder) / "dist"
            (dist / "_internal").mkdir(parents=True)
            (dist / "VVPhmi.exe").touch()
            path = Path(folder) / "app.zip"
            self.assertEqual(make_zip(str(dist), str(path), ()), (1, []))
            (dist / "VVPhmiAgent.exe").touch()
            with self.assertRaises(FileNotFoundError):
                make_zip(str(dist), str(path), ())
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.namelist(), ["VVPhmi.exe"])


if __name__ == "__main__":
    unittest.main()
