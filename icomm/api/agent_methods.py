"""本机 Agent 的权限上限。服务端与客户端共用，新增脚本 API 不会自动开放。"""

READ_METHODS = frozenset({
    "api.ping", "api.describe", "project.info", "engine.status", "device.list",
    "point.list", "point.read", "point.read_many", "point.snapshot", "point.waveform",
    "history.query", "alarm.list", "storage.stats", "ui.state", "startup.get", "scope.status",
})

# 控制模式在只读基础上额外允许的操作。
CONTROL_METHODS = frozenset({
    "engine.start", "engine.stop", "ui.navigate", "ui.search", "scope.add",
    "startup.preview", "startup.animation", "app.close",
})
