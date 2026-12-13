"""独立测试插件。只在内存构造合成报文，切勿用于真实设备。"""

from struct import pack, unpack

from icomm.core.drivers.plugin_api import ChannelDriver, DriverError, OptionField, PointResult

VVPHMI_DRIVER_API = 1


class SyntheticFrameDriver(ChannelDriver):
    driver_name = "serial_frame"
    description = "合成帧回归（内存模拟）"
    link_types = ("rtu",)
    multi_device = False

    def __init__(self, channel):
        super().__init__(channel)
        self._open = False
        self._values = {0: 123, 1: 7}

    @classmethod
    def option_schema(cls, link):
        faults = ("clean", "checksum", "partial", "timeout")
        return [
            OptionField("read_fault", "模拟读响应", "choice", "clean", faults),
            OptionField("write_fault", "模拟写响应", "choice", "clean", faults),
        ]

    @classmethod
    def point_areas(cls):
        return [("synthetic", "合成测试区")]

    @property
    def is_open(self):
        return self._open

    def open(self):
        self._open = True

    def close(self):
        self._open = False

    @staticmethod
    def _frame(operation, address, value):
        payload = pack(">BBH", operation, address, value)
        return payload + bytes([sum(payload) & 0xFF])

    def _exchange(self, operation, address, value, fault):
        if not self.is_open:
            raise DriverError("模拟链路未打开")
        self.emit_frame("TX", self._frame(operation, address, value).hex(" "))
        expected = self._values[address] if operation == 1 else value
        response = self._frame(operation, address, expected)
        if fault == "checksum":
            response = response[:-1] + bytes([response[-1] ^ 1])
        elif fault == "partial":
            response = response[:2]
        elif fault == "timeout":
            response = b""

        if not response:
            raise DriverError("合成响应超时")
        self.emit_frame("RX", response.hex(" "))
        if len(response) != 5:
            raise DriverError("合成响应半帧")
        if (sum(response[:-1]) & 0xFF) != response[-1]:
            raise DriverError("合成响应校验失败")
        op, reply_address, reply_value = unpack(">BBH", response[:-1])
        if (op, reply_address) != (operation, address):
            raise DriverError("合成响应地址不匹配")
        return reply_value

    def read_points(self, device, points):
        results = {}
        for point in points:
            try:
                if point.register != "synthetic" or point.address not in self._values:
                    raise DriverError("点位超出合成测试区")
                value = self._exchange(1, point.address, 0, self.channel.options.get("read_fault"))
            except DriverError as exc:
                results[point.name] = PointResult(point.name, ok=False, error=str(exc))
            else:
                results[point.name] = PointResult(point.name, value, raw_value=value)
        return results

    def write_point(self, device, point, value):
        if not point.writable or point.register != "synthetic" or point.address != 1:
            raise DriverError("不允许写入此合成点位")
        if type(value) not in (int, float) or not 0 <= value <= 65535 or value != int(value):
            raise DriverError("合成写值超出范围")
        value = int(value)
        acknowledged = self._exchange(2, point.address, value, self.channel.options.get("write_fault"))
        if acknowledged != value:
            raise DriverError("合成写入应答值不匹配")
        self._values[point.address] = acknowledged


DRIVERS = (SyntheticFrameDriver,)
