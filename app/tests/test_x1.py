"""Synthetic passive X1 traffic. No CAN adapter or captures required."""
import unittest
from dataclasses import replace
from itertools import permutations

from rx8.model import CanFrame
from rx8.x1 import X1Decoder, decode_payload

PARTS = [bytes.fromhex(s) for s in ("0C 1F 41", "0D 28", "05 78", "10 04 D2", "3C 1C E8")]
PAYLOAD = b"\x41" + b"".join(PARTS)
EXPECTED = {
    0x0C: {"obd_rpm": 2000.25},
    0x0D: {"obd_speed_kph": 40},
    0x05: {"obd_coolant_c": 80},
    0x10: {"obd_maf_g_s": 12.34},
    0x3C: {"obd_cat1_c": 700},
}
FF = CanFrame(1.0, "can0", 0x7E8, b"\x10\x0e" + PAYLOAD[:6])
CF1 = replace(FF, timestamp=1.003, data=b"\x21" + PAYLOAD[6:13])
CF2 = replace(FF, timestamp=1.004, data=b"\x22" + PAYLOAD[13:])


class X1Tests(unittest.TestCase):
    def test_pid_order_and_scaling(self):
        for order in permutations(PARTS):
            self.assertEqual(decode_payload(b"\x41" + b"".join(order)), EXPECTED)
        low = bytes.fromhex("41 0C 0000 0D 00 05 00 10 0000 3C 0001")
        self.assertEqual(decode_payload(low)[0x3C], {"obd_cat1_c": -39.9})
        self.assertEqual(decode_payload(low)[0x05], {"obd_coolant_c": -40})

    def test_invalid_payloads(self):
        for data in (b"", PAYLOAD[1:], PAYLOAD[:-1], PAYLOAD + b"\0",
                     b"\x7f" + PAYLOAD[1:], PAYLOAD[:-3] + PARTS[0],
                     PAYLOAD[:-3] + b"\x3e\x00\x01"):
            self.assertIsNone(decode_payload(data))

    def test_only_emits_on_completion(self):
        decoder = X1Decoder()
        for _ in range(2):
            self.assertIsNone(decoder.feed(FF))
            self.assertIsNone(decoder.feed(CF1))
            self.assertEqual(decoder.feed(CF2), EXPECTED)
            self.assertIsNone(decoder.feed(CF2))

    def test_interleaving_padding_and_equal_times(self):
        decoder = X1Decoder()
        req = replace(FF, can_id=0x7DF, data=bytes.fromhex("06 01 0C 0D 05 10 3C 00"))
        flow = replace(FF, can_id=0x7E0, data=bytes.fromhex("30 00 00 00 00 00 00 00"))
        for f in (req, FF, flow, CF1, replace(FF, can_id=0x7E9), replace(FF, can_id=0x201)):
            self.assertIsNone(decoder.feed(replace(f, timestamp=1.0)))
        self.assertEqual(decoder.feed(replace(CF2, timestamp=1.0, data=CF2.data + b"\xaa"*6)), EXPECTED)

    def test_only_standard_rx_pcm(self):
        for flags in (dict(is_extended=True), dict(is_fd=True), dict(is_remote=True),
                      dict(is_error=True), dict(can_id=0x7E9), dict(channel="tx")):
            for index in range(3):
                frames = [FF, CF1, CF2]
                frames[index] = replace(frames[index], **flags)
                decoder = X1Decoder()
                for f in frames:
                    self.assertIsNone(decoder.feed(f))

    def test_bad_fragment_sequences(self):
        for frames in (
            [CF1, CF2], [FF, CF2, CF1, CF2], [FF, CF1, CF1, CF2],
            [replace(FF, data=FF.data[:-1]), CF1, CF2],
            [replace(FF, data=b"\x10\x0d" + PAYLOAD[:6]), CF1, CF2],
            [FF, replace(CF1, data=CF1.data[:-1]), CF2],
            [FF, CF1, replace(CF2, data=b"\x22")],
            [FF, CF1, replace(CF2, data=CF2.data + b"\x00"*7)],
            [FF, replace(CF1, channel="can1"), CF2],
            [FF, replace(CF1, timestamp=0.999), CF2],
            [FF, replace(CF1, timestamp=1.075), replace(CF2, timestamp=1.12)],
        ):
            decoder = X1Decoder()
            for f in frames:
                self.assertIsNone(decoder.feed(f))

    def test_interruptions_and_recovery(self):
        for event in (None, replace(CF1, can_id=0x7DF, data=b"\x02\x01\x0c"),
                      replace(CF1, can_id=0x7E0, data=b"\x02\x01\x05"),
                      replace(CF1, data=b"\x03\x7f\x01\x11"),
                      replace(CF1, data=b"\x04\x41\x3c\x1c\xe8"),
                      replace(CF1, can_id=0, is_error=True),
                      replace(CF1, timestamp=float("nan")),
                      replace(CF1, data=b"\x23\x00")):
            decoder = X1Decoder()
            decoder.feed(FF)
            decoder.feed(CF1)
            if event is None:
                decoder.reset()
            else:
                self.assertIsNone(decoder.feed(event))
            self.assertIsNone(decoder.feed(CF2))
            decoder.feed(FF)
            decoder.feed(CF1)
            self.assertEqual(decoder.feed(CF2), EXPECTED)


if __name__ == "__main__":
    unittest.main()
