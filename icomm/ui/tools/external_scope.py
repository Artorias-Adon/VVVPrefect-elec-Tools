"""从工具菜单切换到示波器页的外接数据源。"""

from .base import Tool, ToolContext, register_tool


@register_tool
class ExternalScopeTool(Tool):
    name = "外接示波器"
    group = "观察"
    order = 20
    description = "在示波器页读取外接仪器的单帧波形"

    def open(self, context: ToolContext) -> None:
        if context.open_external_scope is not None:
            context.open_external_scope()
