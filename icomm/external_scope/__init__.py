"""Siglent SDS3034X HD analog Y-T voltage preview over a raw SCPI socket.

EN11H programming guide, pp. 1024–1037 and 1094–1097. Large acquisitions
are sampled uniformly across the record in one DATA? transfer. Output times
are seconds relative to trigger and the values include the probe attenuation.
Only remote waveform export settings are written; acquisition remains under
front-panel control. The instrument should have a single remote controller.
"""

from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
import math
import re
import socket
import struct
from threading import Thread
from time import monotonic


MAX_PREVIEW_POINTS = 100_000
_RESTORE_TIMEOUT_S = 0.5


class ScopeError(ValueError):
    """The endpoint or returned data cannot provide the requested waveform."""


@dataclass(frozen=True)
class Identity:
    manufacturer: str
    model: str
    serial: str
    firmware: str

    @property
    def supported(self):
        return _reader_for(self) is not None


@dataclass(frozen=True)
class Frame:
    identity: Identity
    channel: int
    samples: tuple
    sample_interval_s: float
    start_time_s: float
    source_points: int
    stride: int


class _Session:
    def __init__(self, sock, reader, deadline):
        self.sock = sock
        self.reader = reader
        self.buffer = bytearray()
        self.deadline = deadline

    def set_io_timeout(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("示波器操作超时")
        self.sock.settimeout(remaining)

    def send(self, *commands):
        self.set_io_timeout()
        self.sock.sendall(("\n".join(commands) + "\n").encode("ascii"))

    def text(self, command):
        self.send(command)
        for _ in range(4):  # A previous binary block can leave LF LF or CRLF.
            row = bytearray()
            while len(row) < 2048:
                char = self.take(1)
                if char == b"\n":
                    break
                row += char
            else:
                raise ScopeError("示波器文本响应不完整或过长")
            if row.strip():
                return row.decode("ascii").strip()
        raise ScopeError("示波器返回空响应")

    def identity(self):
        fields = [item.strip() for item in self.text("*IDN?").split(",")]
        if len(fields) != 4 or not all(fields):
            raise ScopeError("无效的 *IDN? 身份响应（需要厂家、型号、序列号、固件版本）")
        return Identity(*fields)

    def take(self, count):
        while len(self.buffer) < count:
            # read1 performs at most one raw read, even with a slow trickle.
            # Recompute the remaining time before every blocking operation.
            self.set_io_timeout()
            chunk = self.reader.read1(min(65536, max(4096, count - len(self.buffer))))
            if not chunk:
                raise ScopeError("示波器在传输完成前断开")
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def block(self, command, label, limit):
        self.send(command)
        prefix = bytearray()
        for _ in range(24):
            char = self.take(1)
            if char == b"#":
                break
            prefix += char
        else:
            raise ScopeError("缺少波形二进制块头")
        if prefix.strip() not in (b"", label):
            raise ScopeError("无法识别波形二进制块类型")
        digits = self.take(1)
        if digits not in b"123456789":
            raise ScopeError("无法识别波形二进制块长度位数")
        field = self.take(int(digits))
        if not field.isdigit() or not 0 < int(field) <= limit:
            raise ScopeError("示波器返回的波形块长度超出范围")
        return self.take(int(field))


@contextmanager
def _connect(host, port, timeout):
    if not isinstance(host, str) or not host.strip():
        raise ValueError("请输入示波器 IP 地址或主机名")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("示波器端口必须为 1 到 65535")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("连接超时必须为正数")
    deadline = monotonic() + timeout
    connected = Future()

    def dial():
        # System DNS resolution cannot be interrupted by a Python socket
        # timeout. A late connection is closed without sending any commands.
        try:
            sock = socket.create_connection((host.strip(), port), timeout)
        except Exception as exc:
            if connected.set_running_or_notify_cancel():
                connected.set_exception(exc)
        else:
            if connected.set_running_or_notify_cancel():
                connected.set_result(sock)
            else:
                sock.close()

    Thread(target=dial, daemon=True, name="scope-connect").start()
    try:
        sock = connected.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError:
        if not connected.cancel() and connected.exception() is None:
            connected.result().close()
        raise TimeoutError("示波器连接超时") from None
    with sock:
        with sock.makefile("rb") as reader:
            yield _Session(sock, reader, deadline)


def read_identity(host, port=5025, timeout=5.0):
    """Identify exactly one endpoint with the common *IDN? query."""
    with _connect(host, port, timeout) as session:
        return session.identity()


def _count(value, label, minimum=1):
    try:
        number = float(value)
    except ValueError:
        raise ScopeError(f"无效的{label}：{value!r}") from None
    if not number.is_integer() or not minimum <= number <= 2_147_483_647:
        raise ScopeError(f"无效的{label}：{value!r}")
    return int(number)


@dataclass(frozen=True)
class _Transfer:
    source: str
    width: str
    order: str
    start: int
    interval: int
    points: int

    @classmethod
    def current(cls, session):
        source = session.text(":WAV:SOUR?").upper()
        width = session.text(":WAV:WIDT?").upper()
        order = session.text(":WAV:BYT?").upper()
        if (not re.fullmatch(r"[CFD][0-9]{1,2}", source) or
                width not in ("BYTE", "WORD") or order not in ("MSB", "LSB")):
            raise ScopeError("无法识别现有波形传输设置")
        return cls(source, width, order,
                   _count(session.text(":WAV:STAR?"), "起点", 0),
                   _count(session.text(":WAV:INT?"), "传输间隔", 0),
                   _count(session.text(":WAV:POIN?"), "传输点数", 0))

    def apply(self, session):
        # The permissible ranges of STAR, INT and POIN depend on one another.
        session.send(f":WAV:SOUR {self.source}", f":WAV:WIDT {self.width}",
                     f":WAV:BYT {self.order}", ":WAV:STAR 0", ":WAV:POIN 1",
                     f":WAV:INT {self.interval}", f":WAV:STAR {self.start}",
                     f":WAV:POIN {self.points}")


@dataclass(frozen=True)
class _Calibration:
    gain: float
    offset: float
    codes_per_div: float
    probe: float
    interval: float
    delay: float
    time_div: float

    @classmethod
    def read(cls, session, channel, stride):
        # Query seconds/div directly: EN11H notes the timebase enum varies by model.
        time_div = float(session.text(":TIM:SCAL?"))
        data = session.block(":WAV:PRE?", b"DESC,", 4096)
        if (len(data) < 346 or not data.startswith(b"WAVEDESC") or
                struct.unpack_from("<i", data, 36)[0] != len(data)):
            raise ScopeError("无效的 WAVEDESC 波形前导")
        if struct.unpack_from("<hh", data, 32) != (1, 0):
            raise ScopeError("波形前导的位宽或字节序与 WORD/LSB 不一致")
        source = struct.unpack_from("<h", data, 344)[0]
        first, interval = struct.unpack_from("<ii", data, 132)
        if source != channel - 1 or first != 0 or interval != stride:
            raise ScopeError("波形前导与选定的通道、起点或抽取间隔不一致")
        adc_bits = struct.unpack_from("<h", data, 172)[0]
        if not 9 <= adc_bits <= 16:
            raise ScopeError(f"未识别的高清波形分辨率：{adc_bits} bit")
        gain, offset, codes = struct.unpack_from("<fff", data, 156)
        probe = struct.unpack_from("<f", data, 328)[0]
        dt, delay = struct.unpack_from("<fd", data, 176)
        if (not all(map(math.isfinite, (gain, offset, codes, probe, dt, delay, time_div)))
                or min(gain, codes, probe, dt, time_div) <= 0):
            raise ScopeError("示波器波形前导包含无效的电压或时间标定")
        return cls(gain, offset, codes, probe, dt, delay, time_div)


def _siglent_sds3034x_hd(identity):
    vendor = " ".join(identity.manufacturer.upper().split())
    model = re.sub(r"[ _-]", "", identity.model.upper())
    return vendor in ("SIGLENT", "SIGLENT TECHNOLOGIES") and model == "SDS3034XHD"


def _read_siglent(session, identity, channel):
    if session.text(":ACQ:MODE?").upper() != "YT" or session.text(":ACQ:SEQ?").upper() != "OFF":
        raise ScopeError("波形预览需要 Y-T 模式并关闭分段采集")
    if session.text(f":CHAN{channel}:SWIT?").upper() != "ON":
        raise ScopeError(f"示波器 CH{channel} 未开启")
    if session.text(f":CHAN{channel}:UNIT?").upper() != "V":
        raise ScopeError(f"示波器 CH{channel} 当前单位不是 V")
    previous = _Transfer.current(session)
    source_points = _count(session.text(":ACQ:POIN?"), "采集点数")
    limit = min(MAX_PREVIEW_POINTS, _count(session.text(":WAV:MAXP?"), "单次传输点数"))
    stride = (source_points + limit - 1) // limit
    points = (source_points - 1) // stride + 1
    preview = _Transfer(f"C{channel}", "WORD", "LSB", 0, stride, points)
    read_error = None
    try:
        preview.apply(session)
        if session.text(":WAV:BYT?").upper() != "LSB":
            raise ScopeError("示波器未切换到小端波形传输")
        cal = _Calibration.read(session, channel, stride)
        raw = session.block(":WAV:DATA?", b"DAT2,", points * 2)
        if len(raw) != points * 2:
            raise ScopeError("波形长度与预期的 WORD 采样点数不一致")
        if (_count(session.text(":ACQ:POIN?"), "采集点数") != source_points or
                _Calibration.read(session, channel, stride) != cal):
            raise ScopeError("采集期间示波器标定发生变化，请重新读取")
    except (OSError, ValueError) as exc:
        read_error = exc
        raise
    finally:
        # Also restore after rejected/malformed frames; a disconnected
        # instrument may retain the last remote transfer settings.
        try:
            session.deadline = monotonic() + _RESTORE_TIMEOUT_S
            previous.apply(session)
        except OSError as exc:
            message = "无法发送示波器原传输设置，请在仪器上核对"
            if read_error is not None:
                message = f"{read_error}；{message}"
            raise ScopeError(message) from exc
    samples = tuple((code / cal.codes_per_div * cal.gain - cal.offset) * cal.probe
                    for (code,) in struct.iter_unpack("<h", raw))
    return Frame(identity, channel, samples, cal.interval * stride,
                 cal.delay - 5 * cal.time_div, source_points, stride)


_DRIVERS = ((_siglent_sds3034x_hd, _read_siglent),)


def _reader_for(identity):
    return next((read for matches, read in _DRIVERS if matches(identity)), None)


def read_frame(host, channel, port=5025, timeout=5.0):
    """Read one main-window voltage preview without starting or stopping acquisition.

    The current Y-T acquisition must use a voltage channel and have sequence
    mode off. The last sample is at most one preview interval from the end of
    the record. Each call independently identifies its own socket peer.
    """
    if type(channel) is not int or not 1 <= channel <= 4:
        raise ValueError("示波器通道必须为 CH1 至 CH4")
    with _connect(host, port, timeout) as session:
        identity = session.identity()
        reader = _reader_for(identity)
        if reader is None:
            raise ScopeError(f"尚未支持 {identity.manufacturer} {identity.model} 波形协议")
        return reader(session, identity, channel)
