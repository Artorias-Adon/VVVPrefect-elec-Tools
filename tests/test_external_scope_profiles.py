"""Synthetic wire replies for the supported manufacturer waveform profiles."""

import struct
import unittest
from unittest.mock import patch

from icomm import external_scope as scope
from tests.test_external_scope_protocol import FakeScope, block


class ScriptedScope(FakeScope):
    def __init__(self, make, model, settings, queries):
        super().__init__()
        self.idn = f"{make},{model},DEMO,1.0"
        self.settings = settings
        self.queries = queries

    def respond(self, command):
        if command in self.queries:
            value = self.queries[command]
            if isinstance(value, bytes):
                return value
            return value.encode() + b"\n"
        if command.endswith("?") and command[:-1] in self.settings:
            value = self.settings[command[:-1]]
            if command == ":HEAD?" and value == "1":
                return b":HEADER 1\n"
            return value.encode() + b"\n"
        return super().respond(command)


class ScopeProfilesTest(unittest.TestCase):
    def acquire(self, instrument, channel=1, **options):
        with patch.object(scope.socket, "create_connection", instrument.connect):
            return scope.read_frame("scope.example", channel, **options)

    def test_identifies_documented_families_and_channel_counts(self):
        for make, model, channels in (
            ("SIGLENT Technologies", "SDS3054X HD", 4),
            ("Teledyne Test Tools", "T3DSO3024HD", 1),
            ("RIGOL TECHNOLOGIES", "DS1054Z", 4),
            ("RIGOL TECHNOLOGIES", "DS1202Z-E", 2),
            ("RIGOL TECHNOLOGIES", "DHO802", 2),
            ("Agilent Technologies", "MSO-X 2012A", 2),
            ("Keysight Technologies", "DSO-X 3014A", 4),
            ("Keysight Technologies", "DSOX3024T", 4),
            ("Keysight Technologies", "MSOX4024A", 4),
            ("Keysight Technologies", "MSOX6002A", 2),
            ("TEKTRONIX", "MDO3012", 2),
            ("TEKTRONIX", "DPO3034", 4),
            ("TEKTRONIX", "DPO4104B", 4),
            ("Rohde&Schwarz", "RTB2004", 4),
        ):
            with self.subTest(model=model):
                identity = scope.Identity(make, model, "DEMO", "1")
                self.assertEqual(scope.match_profile(identity).channels(identity), tuple(range(1, channels + 1)))

    def test_rigol_screen_preview_and_restores_memory_settings(self):
        for model, count in (("DS1054Z", 1200), ("DS1202Z-E", 1200), ("DHO804", 1000)):
            with self.subTest(model=model):
                settings = {":WAV:SOUR": "CHAN2", ":WAV:MODE": "RAW", ":WAV:FORM": "WORD",
                            ":WAV:STOP": "5000", ":WAV:STAR": "1201"}
                instrument = ScriptedScope("RIGOL TECHNOLOGIES", model, settings.copy(), {
                    ":CHAN1:UNIT?": "VOLT",
                    ":WAV:PRE?": f"0,0,{count},1,0.002,0.007,1,0.5,10,120",
                    ":WAV:DATA?": block(b"", bytes([130, 132]) * (count // 2)),
                })
                frame = self.acquire(instrument)
                self.assertEqual(frame.samples[:2], (0.0, 1.0))
                self.assertAlmostEqual(frame.start_time_s, 0.005)
                self.assertEqual(instrument.settings, settings)
                self.assertNotIn(":STOP", instrument.commands)

    def test_keysight_uses_distinct_vertical_origin_and_rejects_holes(self):
        settings = {":WAV:SOUR": "CHAN2", ":WAV:POIN:MODE": "RAW", ":WAV:POIN": "2000",
                    ":WAV:FORM": "WORD", ":WAV:UNS": "0"}
        instrument = ScriptedScope("KEYSIGHT TECHNOLOGIES", "DSOX3024T", settings.copy(), {
            ":TIM:MODE?": "MAIN", ":CHAN1:UNIT?": "VOLT", ":WAV:PRE?": "0,0,4,1,0.002,0.007,1,0.5,10,120",
            ":WAV:DATA?": block(b"", bytes([120, 122, 123, 124])),
        })
        self.assertEqual(self.acquire(instrument).samples, (10.0, 11.0, 11.5, 12.0))
        self.assertEqual(instrument.settings, settings)
        instrument.queries[":WAV:DATA?"] = block(b"", bytes([120, 0, 123, 124]))
        with self.assertRaisesRegex(scope.ScopeError, "缺失点"):
            self.acquire(instrument)
        self.assertEqual(instrument.settings, settings)

    def test_tek_big_endian_word_and_header_restoration(self):
        settings = {":HEAD": "1", ":DAT:SOU": "CH2", ":DAT:ENC": "ASCII",
                    ":DAT:WID": "1", ":DAT:STAR": "2", ":DAT:STOP": "3"}
        for model, channel, points, point_offset, start in (
            ("MDO3012", 1, 4, 1, 0.005),
            ("DPO3034", 4, 1000, 0, 0.007),
        ):
            with self.subTest(model=model):
                instrument = ScriptedScope("TEKTRONIX", model, settings.copy(), {
                    ":HOR:RECO?": str(points), ":WFMOUTPRE:BN_FMT?": "RI", ":WFMOUTPRE:BYT_OR?": "MSB",
                    ":WFMOUTPRE:BYT_NR?": "2", ":WFMOUTPRE:PT_FMT?": "Y",
                    ":WFMOUTPRE:YUNIT?": '"V"', ":WFMOUTPRE:XUNIT?": '"s"',
                    ":WFMOUTPRE:XINCR?": "0.002", ":WFMOUTPRE:XZERO?": "0.007",
                    ":WFMOUTPRE:PT_OFF?": str(point_offset),
                    ":WFMOUTPRE:YMULT?": "0.5", ":WFMOUTPRE:YOFF?": "10", ":WFMOUTPRE:YZERO?": "1",
                    ":CURVE?": block(b"", struct.pack(">4h", -2, 0, 10, 12) * (points // 4)),
                })
                frame = self.acquire(instrument, channel)
                self.assertEqual(frame.samples[:4], (-5.0, -4.0, 1.0, 2.0))
                self.assertEqual(len(frame.samples), points)
                self.assertAlmostEqual(frame.start_time_s, start)
                self.assertIn(f":DAT:SOU CH{channel}", instrument.commands)
                self.assertEqual(instrument.settings, settings)

    def test_rtb_little_endian_real_with_inclusive_final_sample(self):
        instrument = ScriptedScope("Rohde&Schwarz", "RTB2004",
                                   {":FORM": "ASCII", ":FORM:BORD": "MSBF"}, {
            ":PROB1:SET:ATT:UNIT?": "V", ":CHAN1:DATA:HEAD?": "-0.002,0.004,4,1",
            ":CHAN1:DATA?": block(b"", struct.pack("<4f", -1.25, 0, 0.5, 1.25)),
        })
        frame = self.acquire(instrument)
        self.assertEqual(frame.samples, (-1.25, 0.0, 0.5, 1.25))
        self.assertAlmostEqual(frame.sample_interval_s, 0.002)
        self.assertEqual(instrument.settings, {":FORM": "ASCII", ":FORM:BORD": "MSBF"})

    def test_teledyne_uses_channel_one_and_accepts_its_prefixed_binary_block(self):
        instrument = FakeScope()
        instrument.idn = "Teledyne Test Tools,T3DSO3024HD,DEMO,1.0"
        instrument.data_reply = block(b"C1:WF DAT2,", struct.pack("<4h", *instrument.codes))
        original = instrument.settings.copy()
        frame = self.acquire(instrument)
        self.assertEqual(frame.samples, (-7.5, -2.3046875, -2.24609375, 2.5))
        self.assertEqual(instrument.settings, original)
        with self.assertRaisesRegex(scope.ScopeError, "CH2"):
            self.acquire(instrument, 2)
        self.assertEqual(instrument.commands[-1], "*IDN?")

    def test_manual_profile_needs_same_vendor_and_the_same_identified_peer(self):
        instrument = FakeScope()
        instrument.idn = "SIGLENT,Unknown Model,DEMO,1"
        profile = "siglent-sds3000x-hd"
        with self.assertRaises(scope.UnsupportedScope):
            self.acquire(instrument)
        self.assertEqual(instrument.commands, ["*IDN?"])
        self.assertEqual(self.acquire(instrument, profile_key=profile).samples[0], -7.5)
        instrument.commands.clear()
        with self.assertRaises(scope.UnsupportedScope):
            self.acquire(instrument, profile_key="rigol-z")
        with self.assertRaises(scope.UnsupportedScope):
            self.acquire(instrument, profile_key=profile,
                         expected_identity=scope.Identity("SIGLENT", "Unknown Model", "OTHER", "1"))
        self.assertEqual(instrument.commands, ["*IDN?", "*IDN?"])
