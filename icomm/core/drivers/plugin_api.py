"""外部通道驱动 API v1。契约及便携包约束见 docs/external-drivers.md。"""

from ..models import ChannelDef, DeviceDef, PointDef
from .base import ChannelDriver, DriverError, DriverNotOpen, OptionField, PointResult

DRIVER_API_VERSION = 1

__all__ = [
    "DRIVER_API_VERSION",
    "ChannelDef",
    "DeviceDef",
    "PointDef",
    "ChannelDriver",
    "DriverError",
    "DriverNotOpen",
    "OptionField",
    "PointResult",
]
