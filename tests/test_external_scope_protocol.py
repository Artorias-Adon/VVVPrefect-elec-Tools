import io
import struct
from threading import Event
import unittest
from unittest.mock import patch

from icomm import external_scope as driver


def block(tag, payload, digits=9):
    size = f"{len(payload):0{digits}d}".encode("ascii")
    return tag + b"#" + str(digits).encode("ascii") + size + payload + b"\n\n"


class _Replies(io.RawIOBase):
    """Short TCP reads, including splits inside binary headers and WORDs."""
    def __init__(self, instrument):
        self.instrument = instrument
        self.pending = bytearray()

    def readable(self):
        return True

    def readinto(self, buffer):
        count = min(len(buffer), self.instrument.fragment, len(self.pending))
        buffer[:count] = self.pending[:count]
        del self.pending[:count]
        return count


class _Connection:
    def __init__(self, scope):
        self.scope = scope
        self.replies = _Replies(scope)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.replies.close()

    def settimeout(self, timeout):
        self.scope.socket_timeouts.append(timeout)

    def makefile(self, mode):
        assert mode == "rb"
        return io.BufferedReader(self.replies)

    def sendall(self, batch):
        for command in batch.decode("ascii").splitlines():
            self.scope.commands.append(command)
            self.replies.pending.extend(self.scope.respond(command))


class FakeScope:
    """Stateful test instrument for protocol and GUI integration tests."""
    def __init__(self):
        self.codes = [-256, 10, 13, 256]
        self.idn = "Siglent Technologies,SDS3034X HD,SERIAL42,1.2.3"
        self.fragment = 3
        self.settings = {":WAV:SOUR": "C2", ":WAV:WIDT": "BYTE", ":WAV:BYT": "MSB",
                         ":WAV:STAR": "1", ":WAV:INT": "1", ":WAV:POIN": "2"}
        self.mode = "YT"
        self.sequence = "OFF"
        self.enabled = "ON"
        self.unit = "V"
        self.max_points = 2_000_000
        self.gain = 0.5
        self.delay = 1e-6
        self.interval_s = 2e-9
        self.comm_type = 1
        self.comm_order = 0
        self.data_reply = None
        self.commands = []
        self.connections = []
        self.socket_timeouts = []
        self.prefix = True

    def connect(self, address, timeout):
        self.connections.append((address, timeout))
        return _Connection(self)

    def preamble(self):
        descriptor = bytearray(346)
        descriptor[:8] = b"WAVEDESC"
        struct.pack_into("<hhi", descriptor, 32, self.comm_type, self.comm_order, len(descriptor))
        struct.pack_into("<i", descriptor, 116, len(self.codes))
        struct.pack_into("<ii", descriptor, 132, int(self.settings[":WAV:STAR"]),
                         int(self.settings[":WAV:INT"]))
        struct.pack_into("<fff", descriptor, 156, self.gain, 0.25, 256)
        struct.pack_into("<h", descriptor, 172, 12)
        struct.pack_into("<fd", descriptor, 176, self.interval_s, self.delay)
        struct.pack_into("<f", descriptor, 328, 10)
        struct.pack_into("<h", descriptor, 344, int(self.settings[":WAV:SOUR"][1:]) - 1)
        return block(b"DESC," if self.prefix else b"", descriptor)

    def respond(self, command):
        if command == ":WAV:PRE?":
            return self.preamble()
        if command == ":WAV:DATA?":
            if self.data_reply is not None:
                return self.data_reply
            stride = int(self.settings[":WAV:INT"])
            points = int(self.settings[":WAV:POIN"])
            values = self.codes[::stride][:points]
            return block(b"DAT2," if self.prefix else b"",
                         struct.pack(f"<{len(values)}h", *values), 6)
        if command.endswith("?"):
            values = {"*IDN": self.idn, ":ACQ:MODE": self.mode, ":ACQ:SEQ": self.sequence,
                      ":ACQ:POIN": f"{len(self.codes):.8e}", ":WAV:MAXP": str(self.max_points),
                      ":TIM:SCAL": "5.0E-7", **self.settings}
            if command.startswith(":CHAN") and command.endswith(":UNIT?"):
                reply = self.unit
            elif command.startswith(":CHAN") and command.endswith(":SWIT?"):
                reply = self.enabled
            else:
                reply = values[command[:-1]]
            return reply.encode("ascii") + b"\r\n"
        name, value = command.split(" ")
        if name not in self.settings:
            raise AssertionError(f"unexpected write {command}")
        self.settings[name] = value
        return b""


class ExternalScopeTests(unittest.TestCase):
    def setUp(self):
        self.scope = FakeScope()
        self.before = self.scope.settings.copy()
        mocked = patch.object(driver.socket, "create_connection", self.scope.connect)
        mocked.start()
        self.addCleanup(mocked.stop)

    def test_identifies_only_selected_host(self):
        identity = driver.read_identity("test-host", 6000, 1.5)
        self.assertEqual(self.scope.connections, [(("test-host", 6000), 1.5)])
        self.assertEqual(self.scope.commands, ["*IDN?"])
        self.assertEqual((identity.model, identity.serial, identity.firmware),
                         ("SDS3034X HD", "SERIAL42", "1.2.3"))
        self.assertTrue(identity.supported)

    def test_frame_reidentifies_before_any_vendor_command(self):
        identity = driver.read_identity("scope")
        self.assertTrue(identity.supported)
        for unknown in ("Other,SDS3034X HD,s,v", "Siglent Technologies,SDS3034X HD2,s,v"):
            with self.subTest(unknown=unknown):
                self.scope.idn = unknown
                with self.assertRaises(driver.ScopeError):
                    driver.read_frame("scope", 2)
        self.assertEqual(self.scope.commands, ["*IDN?"] * 3)
        self.assertEqual(len(self.scope.connections), 3)

    def test_rejects_malformed_identity_and_invalid_channel(self):
        self.scope.idn = "Siglent Technologies,SDS3034X HD"
        with self.assertRaises(driver.ScopeError):
            driver.read_frame("scope", 2)
        for channel in (0, 5, True, "2", 2.0):
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                driver.read_frame("scope", channel)
        self.assertEqual(self.scope.commands, ["*IDN?"])

    def test_signed_word_voltage_seconds_and_settings_restore(self):
        self.scope.fragment = 1
        for ch in range(1, 5):
            with self.subTest(channel=ch):
                frame = driver.read_frame("scope", ch)
                self.assertEqual(frame.channel, ch)
                self.assertTrue(frame.identity.supported)
                self.assertEqual(frame.samples, (-7.5, -2.3046875, -2.24609375, 2.5))
                self.assertAlmostEqual(frame.start_time_s, -1.5e-6, places=16)
                self.assertAlmostEqual(frame.sample_interval_s, 2e-9, delta=1e-16)
                self.assertEqual(self.scope.settings, self.before)
        self.assertEqual(self.scope.commands.count(":WAV:DATA?"), 4)

    def test_full_time_window_is_decimated_in_one_transfer(self):
        self.scope.codes = list(range(11))
        self.scope.max_points = 4
        self.scope.prefix = False
        frame = driver.read_frame("test-host", 4)
        self.assertEqual((frame.source_points, frame.stride), (11, 3))
        self.assertEqual(frame.samples, tuple((v / 256 * 0.5 - 0.25) * 10 for v in (0, 3, 6, 9)))
        self.assertAlmostEqual(frame.sample_interval_s, 6e-9, places=15)
        self.assertEqual(self.scope.commands.count(":WAV:DATA?"), 1)

    def test_binary_block_errors_restore_export_state(self):
        for invalid in (b"DAT2,#0", b"DAT2,#2a3", b"DAT2,#9111111111",
                        b"DAT2,#18\x01\x02", b"DAT2,#12xx\n\n", b"OTHER,#18abcdefgh"):
            with self.subTest(invalid=invalid):
                self.scope.data_reply = invalid
                with self.assertRaises(driver.ScopeError):
                    driver.read_frame("scope", 1)
                self.assertEqual(self.scope.settings, self.before)

    def test_restore_write_failure_reports_the_original_error(self):
        respond = self.scope.respond

        def fail_restore(command):
            if command == ":WAV:SOUR C2":
                raise BrokenPipeError()
            return respond(command)

        with patch.object(self.scope, "respond", fail_restore):
            with self.assertRaisesRegex(driver.ScopeError, "无法发送示波器原传输设置"):
                driver.read_frame("scope", 1)
            self.scope.settings = self.before.copy()
            self.scope.data_reply = b"INVALID,#18abcdefgh"
            with self.assertRaisesRegex(driver.ScopeError, "二进制块类型.*无法发送示波器原传输设置"):
                driver.read_frame("scope", 1)

    def test_acquisition_mode_units_and_disabled_channel(self):
        for setting, value in (("mode", "XY"), ("mode", "ROLL"), ("sequence", "ON"),
                               ("enabled", "OFF"), ("unit", "A")):
            with self.subTest(setting=setting, value=value):
                with patch.object(self.scope, setting, value), self.assertRaises(driver.ScopeError):
                    driver.read_frame("scope", 1)
                self.assertNotIn(":WAV:DATA?", self.scope.commands)
                self.assertEqual(self.scope.settings, self.before)

    def test_bad_or_changed_calibration_rejected(self):
        with patch.object(self.scope, "gain", float("nan")), self.assertRaises(driver.ScopeError):
            driver.read_frame("scope", 1)
        values = iter((0.5, 1.0))

        def changing_calibration():
            self.scope.gain = next(values)
            return FakeScope.preamble(self.scope)

        with patch.object(self.scope, "preamble", changing_calibration), self.assertRaises(driver.ScopeError):
            driver.read_frame("scope", 1)
        self.assertIn(":WAV:DATA?", self.scope.commands)
        self.assertEqual(self.scope.settings, self.before)

    def test_descriptor_must_match_requested_transfer(self):
        for field, value in (("comm_order", 1), ("comm_type", 0)):
            with self.subTest(field=field), patch.object(self.scope, field, value):
                with self.assertRaises(driver.ScopeError):
                    driver.read_frame("scope", 1)
                self.assertNotIn(":WAV:DATA?", self.scope.commands)
                self.assertEqual(self.scope.settings, self.before)

    def test_changed_record_length_is_rejected(self):
        respond = self.scope.respond

        def depth_changes(command):
            data = respond(command)
            if command == ":WAV:DATA?":
                self.scope.codes.append(12)
            return data

        with patch.object(self.scope, "respond", depth_changes), self.assertRaises(driver.ScopeError):
            driver.read_frame("scope", 2)
        self.assertEqual(self.scope.settings, self.before)

    def test_total_deadline_stops_trickling_bytes_but_allows_restoration(self):
        clock = [0.0]
        raw_read = _Replies.readinto
        self.scope.fragment = 1

        def trickle(raw, buffer):
            if self.scope.commands[-1] == ":WAV:DATA?":
                clock[0] += 0.015
            return raw_read(raw, buffer)

        with patch.object(driver, "monotonic", lambda: clock[0]), patch.object(_Replies, "readinto", trickle):
            with self.assertRaises(TimeoutError):
                driver.read_frame("scope", 3, timeout=0.05)
        self.assertEqual(self.scope.settings, self.before)
        self.assertLessEqual(self.scope.socket_timeouts[-1], 0.5)

    def test_late_dns_or_connection_is_closed_without_commands(self):
        release = Event()
        closed = Event()

        def slow_connect(address, timeout):
            release.wait(2.0)
            sock = self.scope.connect(address, timeout)
            close = sock.close

            def mark_closed():
                close()
                closed.set()

            sock.close = mark_closed
            return sock

        with patch.object(driver.socket, "create_connection", slow_connect):
            try:
                with self.assertRaises(TimeoutError):
                    driver.read_identity("scope", timeout=0.03)
            finally:
                release.set()
            self.assertTrue(closed.wait(2.0))
        self.assertEqual(self.scope.commands, [])


if __name__ == "__main__":
    unittest.main()
