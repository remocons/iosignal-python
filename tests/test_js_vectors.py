# Compares with bytes the JS implementations produced (tests/fixtures/js-vectors.json, from tools/js-vectors.mjs).
import json
import os
import unittest

from _path import iosignal  # noqa: F401
from iosignal import mbp
from iosignal.client import (
    Caps, SignalCode, cid_req_packet, decode_signal_from, rx_skipped_size, server_caps, signal_req_packet, signal_res,
)
from iosignal.protocol import decode_signal, encode_payload, signal_packet

with open(os.path.join(os.path.dirname(__file__), "fixtures", "js-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)


def from_json(v):
    if isinstance(v, dict):
        if set(v) == {"$hex"}:
            return bytes.fromhex(v["$hex"])
        return {k: from_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [from_json(x) for x in v]
    return v


class JsVectorsTest(unittest.TestCase):
    def test_number_text(self):
        for n, text in VECTORS["numberText"]:
            self.assertEqual(text, mbp.number_text(n), n)

    def test_mba_pack_and_unpack(self):
        for case in VECTORS["mba"]:
            values = from_json(case["args"])
            self.assertEqual(case["hex"], mbp.pack(mbp.args(values)).hex(), values)
            self.assertEqual(values, mbp.unpack(bytes.fromhex(case["hex"])).args, values)

    def test_typed(self):
        fields = VECTORS["typed"]["fields"]
        packed = mbp.pack(*(mbp.typed(name, t, v) for name, t, v in fields))
        self.assertEqual(VECTORS["typed"]["hex"], packed.hex())
        expected = {name: v for name, t, v in fields if "#" not in name}
        self.assertEqual(expected, mbp.unpack(packed).fields)

    def test_signals(self):
        for case in VECTORS["signals"]:
            values = from_json(case["args"])
            packet = signal_packet(case["tag"], *encode_payload(*values))
            self.assertEqual(case["hex"], packet.hex(), case)
            signal = decode_signal(bytes.fromhex(case["hex"]))
            self.assertEqual(case["tag"], signal.tag)
            expected = [str(v) if isinstance(v, (int, float)) and len(values) == 1 else v for v in values]
            self.assertEqual(expected, signal.args, case)

    def test_capability_packets(self):
        """What a JS server and JS clients exchanged (CIDs differ with every run of the generator)."""
        v = VECTORS["capsSession"]
        self.assertEqual(v["capBits"], {c.name: c.value for c in Caps})
        self.assertEqual(v["codes"], {c.name: c.value for c in SignalCode})
        self.assertEqual(v["wantCaps"], Caps.SIGNAL_RESULT | Caps.SENDER | Caps.RX_SKIP_NOTICE)  # the same default
        self.assertEqual(v["cidReq"], cid_req_packet(v["wantCaps"]).hex())
        self.assertEqual(v["caps"], server_caps(bytes.fromhex(v["serverCaps"])) & v["wantCaps"])
        limited = v["limited"]
        self.assertEqual(limited["cidReq"], cid_req_packet(limited["wantCaps"], limited["rxLimit"]).hex())
        for case in v["delivers"]:
            packet = signal_packet(case["tag"], *encode_payload(*from_json(case["args"])))
            self.assertEqual(case["request"], signal_req_packet(case["mid"], packet).hex(), case)
            mid, code, count = signal_res(bytes.fromhex(case["response"]))
            self.assertEqual((case["mid"], case["code"], case["count"]), (mid, SignalCode(code).name, count), case)
        case = v["signalFrom"]
        signal = decode_signal_from(bytes.fromhex(case["hex"]))
        self.assertEqual((case["from"], case["tag"], case["args"]), (signal.from_cid, signal.tag, signal.args))
        self.assertEqual(v["rxSkipped"]["size"], rx_skipped_size(bytes.fromhex(v["rxSkipped"]["hex"])))


if __name__ == "__main__":
    unittest.main()
