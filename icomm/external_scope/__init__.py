"""Model-specific analog voltage preview over a raw SCPI socket."""

from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import islice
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


class UnsupportedScope(ScopeError):
    def __init__(self, identity):
        super().__init__(f"尚未支持 {identity.manufacturer} {identity.model} 波形协议")
        self.identity = identity


@dataclass(frozen=True)
class Identity:
    manufacturer: str
    model: str
    serial: str
    firmware: str

    @property
    def supported(self):
        return match_profile(self) is not None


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
        labels = (label,) if isinstance(label, bytes) else label
        if prefix.strip() not in (b"", *labels):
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
    def read(cls, session, channel, stride, expected_bytes, *, memory_descriptor=False):
        # Query seconds/div directly: EN11H notes the timebase enum varies by model.
        time_div = float(session.text(":TIM:SCAL?"))
        data = session.block(":WAV:PRE?", b"DESC,", 4096)
        if (len(data) < 346 or not data.startswith(b"WAVEDESC") or
                struct.unpack_from("<i", data, 36)[0] != len(data)):
            raise ScopeError("无效的 WAVEDESC 波形前导")
        if struct.unpack_from("<hh", data, 32) != (1, 0):
            raise ScopeError("波形前导的位宽或字节序与 WORD/LSB 不一致")
        reported_bytes = struct.unpack_from("<i", data, 60)[0]
        # Some T3DSO3024HD firmware reports the memory size instead of the preview size.
        memory_points = struct.unpack_from("<i", data, 116)[0]
        if reported_bytes not in (0, expected_bytes) and not (
            memory_descriptor and memory_points * 2 == reported_bytes and reported_bytes >= expected_bytes
        ):
            raise ScopeError("波形前导的传输字节数与请求不一致")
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


def _read_wavedesc(session, identity, channel, *, teledyne=False):
    if session.text(":ACQ:MODE?").upper() != "YT" or session.text(":ACQ:SEQ?").upper() != "OFF":
        raise ScopeError("波形预览需要 Y-T 模式并关闭分段采集")
    if session.text(f":CHAN{channel}:SWIT?").upper() != "ON":
        raise ScopeError(f"示波器 CH{channel} 未开启")
    if session.text(f":CHAN{channel}:UNIT?").upper() != "V":
        raise ScopeError(f"示波器 CH{channel} 当前单位不是 V")
    previous = _Transfer.current(session)
    source_points = _count(session.text(":ACQ:POIN?"), "采集点数")
    limit = 2048 if teledyne else min(
        MAX_PREVIEW_POINTS, _count(session.text(":WAV:MAXP?"), "单次传输点数")
    )
    stride = (source_points + limit - 1) // limit
    points = (source_points - 1) // stride + 1
    preview = _Transfer(f"C{channel}", "WORD", "LSB", 0, stride, points)
    expected_bytes = points * 2
    data_labels = (b"DAT2,", f"C{channel}:WF DAT2,".encode()) if teledyne else (b"DAT2,",)
    read_error = None
    try:
        preview.apply(session)
        if teledyne and _Transfer.current(session) != preview:
            raise ScopeError("示波器未应用请求的波形传输设置")
        if not teledyne and session.text(":WAV:BYT?").upper() != "LSB":
            raise ScopeError("示波器未切换到小端波形传输")
        cal = _Calibration.read(session, channel, stride, expected_bytes, memory_descriptor=teledyne)
        raw = session.block(":WAV:DATA?", data_labels, expected_bytes)
        if len(raw) != points * 2:
            raise ScopeError("波形长度与预期的 WORD 采样点数不一致")
        if (_count(session.text(":ACQ:POIN?"), "采集点数") != source_points or
                _Calibration.read(session, channel, stride, expected_bytes, memory_descriptor=teledyne) != cal):
            raise ScopeError("采集期间示波器标定发生变化，请重新读取")
    except (OSError, ValueError) as exc:
        read_error = exc
        raise
    finally:
        # Also restore after rejected/malformed frames; a disconnected
        # instrument may retain the last remote transfer settings.
        try:
            session.deadline = monotonic() + (2.0 if teledyne else _RESTORE_TIMEOUT_S)
            previous.apply(session)
        except (OSError, ValueError) as exc:
            message = "无法发送示波器原传输设置，请在仪器上核对"
            if read_error is not None:
                message = f"{read_error}；{message}"
            raise ScopeError(message) from exc
        if teledyne:
            try:
                if _Transfer.current(session) != previous:
                    raise ScopeError("波形传输设置恢复后的回读值不一致")
            except (OSError, ValueError) as exc:
                message = "无法回读确认示波器原传输设置，请在仪器上核对"
                if read_error is not None:
                    message = f"{read_error}；{message}"
                raise ScopeError(message) from exc
    samples = tuple((code / cal.codes_per_div * cal.gain - cal.offset) * cal.probe
                    for (code,) in struct.iter_unpack("<h", raw))
    return Frame(identity, channel, samples, cal.interval * stride,
                 cal.delay - 5 * cal.time_div, source_points, stride)


def _read_teledyne(session, identity, channel):
    return _read_wavedesc(session, identity, channel, teledyne=True)


def _setting(session, command):
    value = session.text(command + "?").upper()
    if command == ":HEAD":
        value = re.sub(r"^:?HEAD(?:ER)?\s+", "", value)
    if not re.fullmatch(r"[A-Z0-9_+.-]+(?:(?:,|:)[A-Z0-9_+.-]+)*", value):
        raise ScopeError(f"无法识别 {command} 的传输设置")
    return value


@contextmanager
def _preserved_settings(session, *commands):
    previous = {command: _setting(session, command) for command in commands}
    failure = None
    try:
        yield
    except (OSError, ValueError) as exc:
        failure = exc
        raise
    finally:
        session.deadline = monotonic() + 2.0
        try:
            # Restore dependent controls in their declared order, e.g. mode before point count.
            session.send(*(f"{command} {value}" for command, value in previous.items()))
            if any(_setting(session, command) != value for command, value in previous.items()):
                raise ScopeError("恢复后的设置与原值不一致")
        except (OSError, ValueError) as exc:
            message = "无法确认原传输设置已恢复，请在仪器上核对"
            if failure is not None:
                message = f"{failure}；{message}"
            raise ScopeError(message) from exc


def _numbers(text, size):
    try:
        values = tuple(map(float, text.split(",")))
    except ValueError:
        raise ScopeError("示波器波形前导包含无效数字") from None
    if len(values) != size or not all(map(math.isfinite, values)):
        raise ScopeError("示波器波形前导的字段数或标定无效")
    return values


def _byte_preview(session, identity, channel, *, rigol, range_points=None):
    preamble = _numbers(session.text(":WAV:PRE?"), 10)
    encoding, kind, count, _, dt, x0, xref, dy, y0, yref = preamble
    data_types = (0,) if rigol else (0, 2, 3)
    if encoding != 0 or kind not in data_types or dt <= 0 or dy <= 0:
        raise ScopeError("只支持普通时域电压波形的 BYTE 传输")
    points = _count(count, "预览点数")
    if range_points is not None and points != range_points:
        raise ScopeError("波形前导与仪器返回的预览范围不一致")
    if points > MAX_PREVIEW_POINTS:
        raise ScopeError("仪器预览点数过多，请缩小记录后重试")
    data = session.block(":WAV:DATA?", b"", points)
    if len(data) != points or _numbers(session.text(":WAV:PRE?"), 10) != preamble:
        raise ScopeError("波形点数或标定发生变化，请重新读取")
    if rigol:
        samples = tuple((code - y0 - yref) * dy for code in data)
    else:
        if 0 in data:
            raise ScopeError("波形包含仪器标记的缺失点，请等待采集完成后重试")
        samples = tuple((code - yref) * dy + y0 for code in data)
    return Frame(identity, channel, samples, dt, x0 - xref * dt, points, 1)


def _voltage_unit(session, command):
    if session.text(command).strip('"').upper() not in ("V", "VOLT", "VOLTAGE"):
        raise ScopeError("示波器当前通道的单位不是 V")


def _read_rigol(session, identity, channel, *, screen_points):
    _voltage_unit(session, f":CHAN{channel}:UNIT?")
    with _preserved_settings(session, ":WAV:SOUR", ":WAV:MODE", ":WAV:FORM", ":WAV:STOP", ":WAV:STAR"):
        session.send(f":WAV:SOUR CHAN{channel}", ":WAV:MODE NORM", ":WAV:FORM BYTE",
                     ":WAV:STAR 1", f":WAV:STOP {screen_points}")
        if _setting(session, ":WAV:SOUR") not in (f"CHAN{channel}", f"CHANNEL{channel}"):
            raise ScopeError("示波器未切换到指定通道")
        if _count(session.text(":WAV:STAR?"), "起始点") != 1:
            raise ScopeError("示波器未切换到屏幕首点")
        points = _count(session.text(":WAV:STOP?"), "末尾点")
        return _byte_preview(session, identity, channel, rigol=True, range_points=points)


def _read_keysight(session, identity, channel):
    if _setting(session, ":TIM:MODE") != "MAIN":
        raise ScopeError("请在仪器上选择主时基后读取波形")
    _voltage_unit(session, f":CHAN{channel}:UNIT?")
    with _preserved_settings(session, ":WAV:SOUR", ":WAV:POIN:MODE", ":WAV:POIN", ":WAV:FORM", ":WAV:UNS"):
        session.send(f":WAV:SOUR CHAN{channel}", ":WAV:POIN:MODE NORM", ":WAV:POIN 1000",
                     ":WAV:FORM BYTE", ":WAV:UNS 1")
        if (_setting(session, ":WAV:SOUR") not in (f"CHAN{channel}", f"CHANNEL{channel}") or
                _setting(session, ":WAV:UNS") not in ("1", "ON")):
            raise ScopeError("未确认示波器已切换至指定通道的无符号 BYTE 传输")
        return _byte_preview(session, identity, channel, rigol=False)


def _tek_calibration(session):
    _voltage_unit(session, ":WFMOUTPRE:YUNIT?")
    if session.text(":WFMOUTPRE:XUNIT?").strip('"').upper() != "S":
        raise ScopeError("当前波形不是时域波形")
    values = tuple(float(session.text(f":WFMOUTPRE:{name}?")) for name in
                   ("XINCR", "XZERO", "PT_OFF", "YMULT", "YOFF", "YZERO"))
    if not all(map(math.isfinite, values)) or min(values[0], values[3]) <= 0:
        raise ScopeError("示波器波形标定无效")
    return values


def _read_tek(session, identity, channel):
    with _preserved_settings(session, ":HEAD"):
        session.send(":HEAD 0")
        with _preserved_settings(session, ":DAT:SOU", ":DAT:ENC", ":DAT:WID", ":DAT:STOP", ":DAT:STAR"):
            session.send(f":DAT:SOU CH{channel}", ":DAT:ENC RIB", ":DAT:WID 2", ":DAT:STAR 1")
            source_points = _count(session.text(":HOR:RECO?"), "采集点数")
            limit = min(source_points, MAX_PREVIEW_POINTS)
            session.send(f":DAT:STOP {limit}")
            if (_setting(session, ":DAT:SOU") != f"CH{channel}" or
                    _setting(session, ":WFMOUTPRE:BN_FMT") != "RI" or
                    _setting(session, ":WFMOUTPRE:BYT_OR") != "MSB" or
                    _setting(session, ":WFMOUTPRE:BYT_NR") != "2" or
                    _setting(session, ":WFMOUTPRE:PT_FMT") != "Y" or
                    _count(session.text(":DAT:STAR?"), "起始点") != 1):
                raise ScopeError("未确认示波器已应用指定通道的波形传输设置")
            points = _count(session.text(":DAT:STOP?"), "末尾点")
            if points > limit:
                raise ScopeError("示波器预览范围超出请求")
            calibration = _tek_calibration(session)
            raw = session.block(":CURVE?", b"", points * 2)
            if len(raw) != points * 2 or _tek_calibration(session) != calibration:
                raise ScopeError("波形点数或标定发生变化，请重新读取")
    dt, x0, xref, dy, yref, y0 = calibration
    samples = tuple((code - yref) * dy + y0 for code, in struct.iter_unpack(">h", raw))
    return Frame(identity, channel, samples, dt, x0 - xref * dt, source_points, 1)


def _read_rtb(session, identity, channel):
    _voltage_unit(session, f":PROB{channel}:SET:ATT:UNIT?")
    path = f":CHAN{channel}:DATA"
    with _preserved_settings(session, ":FORM", ":FORM:BORD"):
        session.send(":FORM REAL", ":FORM:BORD LSBF")
        if (_setting(session, ":FORM") not in ("REAL", "REAL,32") or
                _setting(session, ":FORM:BORD") not in ("LSBF", "LSBFIRST")):
            raise ScopeError("未确认示波器已切换至小端浮点传输")
        header = _numbers(session.text(path + ":HEAD?"), 4)
        start, stop, count, values_per_sample = header
        points = _count(count, "记录点数", 2)
        if values_per_sample != 1 or stop <= start:
            raise ScopeError("只支持单值时域波形，暂不支持峰值包络")
        if points > 2_000_000:
            raise ScopeError("记录过长，请在仪器上缩短波形记录后重试")
        raw = session.block(path + "?", b"", points * 4)
        if len(raw) != points * 4 or _numbers(session.text(path + ":HEAD?"), 4) != header:
            raise ScopeError("波形点数或标定发生变化，请重新读取")
    stride = (points + MAX_PREVIEW_POINTS - 1) // MAX_PREVIEW_POINTS
    samples = tuple(value for value, in islice(struct.iter_unpack("<f", raw), 0, None, stride))
    return Frame(identity, channel, samples, (stop - start) / (points - 1) * stride, start, points, stride)


def _normalized(value):
    return re.sub(r"[^A-Z0-9+]", "", value.upper())


@dataclass(frozen=True)
class ScopeProfile:
    key: str
    label: str
    vendors: tuple[str, ...]
    models: str
    reader: Callable
    max_channels: int = 4

    def accepts_vendor(self, identity):
        return _normalized(identity.manufacturer) in self.vendors

    def matches(self, identity):
        return self.accepts_vendor(identity) and re.fullmatch(self.models, _normalized(identity.model)) is not None

    def channels(self, identity):
        # These supported analog model numbers encode two/four channels in their
        # final digit. An unlisted model selected manually starts safely at CH1.
        if not self.matches(identity):
            return (1,)
        model = _normalized(identity.model)
        count = 2 if re.search(r"(?:\d{2}2)(?:[A-Z+]*)(?:HD)?$", model) else 4
        return tuple(range(1, min(count, self.max_channels) + 1))


SCOPE_PROFILES = (
    ScopeProfile("siglent-sds3000x-hd", "SIGLENT SDS3000X HD", ("SIGLENT", "SIGLENTTECHNOLOGIES"),
                 r"SDS(?:3034|3054|3104)XHD", _read_wavedesc),
    ScopeProfile("teledyne-t3dso3024hd", "Teledyne T3DSO3024HD", ("TELEDYNETESTTOOLS",),
                 r"T3DSO3024HD", _read_teledyne, max_channels=1),
    ScopeProfile("rigol-z", "RIGOL DS1000Z / MSO1000Z", ("RIGOL", "RIGOLTECHNOLOGIES"),
                 r"(?:DS|MSO)1(?:05|07|10)4Z(?:S|PLUS|\+)?", partial(_read_rigol, screen_points=1200)),
    ScopeProfile("rigol-z-e", "RIGOL DS1000Z-E", ("RIGOL", "RIGOLTECHNOLOGIES"),
                 r"DS1(?:10|20)2ZE", partial(_read_rigol, screen_points=1200)),
    ScopeProfile("rigol-dho", "RIGOL DHO800 / DHO900", ("RIGOL", "RIGOLTECHNOLOGIES"),
                 r"DHO[89]\d[24]S?", partial(_read_rigol, screen_points=1000)),
    ScopeProfile("keysight-infiniivision-x", "InfiniiVision 2000 X / 3000(X/T) / 4000 X / 6000 X",
                 ("KEYSIGHTTECHNOLOGIES", "KEYSIGHT", "AGILENTTECHNOLOGIES", "AGILENT"),
                 r"(?:DSO|MSO)X(?:2\d\d[24]A|3\d\d[24][AT]|4\d\d[24]A|600[24]A)", _read_keysight),
    ScopeProfile("tek-mdo", "Tektronix DPO3034 / MDO3000 / MDO4000 / MSO4000B / DPO4000B",
                 ("TEKTRONIX", "TEKTRONIXINC"),
                 r"(?:DPO3034|MDO3\d\d[24]|MDO4\d\d[24][BC]?|(?:MSO|DPO)4\d\d[24]B)", _read_tek),
    ScopeProfile("rohde-rtb", "Rohde & Schwarz RTB2000", ("ROHDESCHWARZ",),
                 r"RTB200[24]", _read_rtb),
)


def match_profile(identity, profile_key=None):
    automatic = next((profile for profile in SCOPE_PROFILES if profile.matches(identity)), None)
    if automatic is not None or profile_key is None:
        return automatic
    return next((profile for profile in SCOPE_PROFILES
                 if profile.key == profile_key and profile.accepts_vendor(identity)), None)


def read_frame(host, channel, port=5025, timeout=5.0, *, profile_key=None, expected_identity=None):
    """Read a voltage preview, rechecking the peer before any family-specific commands."""
    if type(channel) is not int or not 1 <= channel <= 4:
        raise ValueError("示波器通道必须为 CH1 至 CH4")
    with _connect(host, port, timeout) as session:
        identity = session.identity()
        if expected_identity is not None and expected_identity != identity:
            raise UnsupportedScope(identity)
        profile = match_profile(identity, profile_key)
        if profile is None:
            raise UnsupportedScope(identity)
        if channel not in profile.channels(identity):
            raise ScopeError(f"{profile.label} 不支持预览 CH{channel}")
        frame = profile.reader(session, identity, channel)
        end = frame.start_time_s + (len(frame.samples) - 1) * frame.sample_interval_s
        if (not frame.samples or not math.isfinite(end) or frame.sample_interval_s <= 0 or
                not all(math.isfinite(value) for value in frame.samples)):
            raise ScopeError("波形包含无效的时间或电压值")
        return frame
