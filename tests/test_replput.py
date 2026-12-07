# Files.put (replhost.py) against a simulated board, no network: pacing below the server's message quota, and
# stopping at once on a quota notice, a refusal from the board, or a board that stops answering. Same cases as
# web/test/put_check.mjs for the web IDE.
import asyncio
import json
import struct
import time
import unittest

from _path import iosignal  # noqa: F401
from iosignal.replhost import FsError, ReplSession
from iosignal.replproto import DATA, FS


class FakeIO:
    cid = "me"

    def __init__(self):
        self.events = {}

    def on(self, tag, handler):
        pass

    def on_event(self, name, handler):
        self.events.setdefault(name, []).append(handler)

    def off_event(self, name, handler):
        self.events.get(name, []).remove(handler)

    def emit(self, name, body):
        for h in list(self.events.get(name, [])):
            h(body)


def setup(mode, ack_every=4096):
    """mode: 'fast' | 'refuse' (offset error after 3 frames) | 'stall' (no acks after 3 frames) | 'quota'."""
    io = FakeIO()
    s = ReplSession(io, "b", bytes(16), forward_secrecy=False)
    st = {"at": 0, "acked": 0, "frames": 0, "times": [], "ops": []}
    loop = asyncio.get_running_loop()

    def later(fn):
        def run():
            fn()
            s.changed.set()
        loop.call_soon(run)

    def send_frame(kind, data=b"", sealer=None):
        if kind == FS:
            req = json.loads(data)
            st["ops"].append(req["op"])
            if req["op"] == "put":
                st["at"] = st["acked"] = 0
                st["size"] = req["size"]
                later(lambda: s.files._reply({"op": "put", "ok": True}))
            elif req["op"] == "close":
                later(lambda: s.files._reply({"op": "close", "ok": True, "size": st["at"], "sha256": req["sha256"]}))
        elif kind == DATA:
            st["times"].append(time.monotonic())
            st["frames"] += 1
            if mode == "refuse" and st["frames"] == 3:
                return later(lambda: s.files._reply({"op": "put", "ok": False, "error": "offset 2800, expected 1400"}))
            if mode == "quota" and st["frames"] == 3:
                return later(lambda: io.emit("server_signal", {"event": "quota_exceeded",
                                                               "data": {"kind": "msgPerSec", "limit": 50, "quota": "anonymous"}}))
            if mode == "stall" and st["frames"] >= 3:
                return
            st["at"] += len(data) - 4
            st["most_in_flight"] = max(st.get("most_in_flight", 0), st["at"] - st["acked"])
            if st["at"] - st["acked"] >= ack_every or st["at"] == st.get("size"):
                st["acked"] = st["at"]
                at = st["at"]
                later(lambda: s.files._reply({"op": "ack", "at": at}))

    s.send_frame = send_frame
    return s, st, io


DATA_64K = bytes(64 * 1024)


class PutTest(unittest.IsolatedAsyncioTestCase):
    async def test_paced(self):
        s, st, io = setup("fast")
        await s.files.put("/x", DATA_64K, max_frames_per_sec=40, bulk_rate=0)
        t = st["times"]
        most = max(sum(1 for x in t if a <= x < a + 1.0) for a in t)
        self.assertLessEqual(most, 41)
        self.assertEqual(io.events["server_signal"], [])  # the listener is gone

    async def test_stops(self):
        for mode, words, most in (("quota", "quota", 1.0), ("refuse", "went missing", 1.0), ("stall", "did not answer", 2.0)):
            with self.subTest(mode):
                s, st, io = setup(mode)
                t = time.monotonic()
                with self.assertRaises(FsError) as e:
                    await s.files.put("/x", DATA_64K, stall=1.0)
                self.assertIn(words, str(e.exception))
                self.assertLess(time.monotonic() - t, most)
                self.assertIn("abort", st["ops"])
                self.assertEqual(io.events["server_signal"], [])

    async def test_bulk(self):
        # Bulk pacing: the first 10 kB at the frame pace, the rest at bulk_rate bytes/s; a small file is not slowed.
        s, st, io = setup("fast")
        t0 = time.monotonic()
        await s.files.put("/x", bytes(8 * 1024), max_frames_per_sec=0, bulk_rate=16384)
        self.assertLess(time.monotonic() - t0, 0.3)
        s, st, io = setup("fast")
        t0 = time.monotonic()
        await s.files.put("/x", bytes(40 * 1024), max_frames_per_sec=0, bulk_free=10240, bulk_rate=65536)
        took = time.monotonic() - t0
        self.assertGreater(took, (40 * 1024 - 10240 - 1400) / 65536)
        self.assertLess(took, 1.5)
        fast = [x for x in st["times"] if x < st["times"][0] + 0.05]
        self.assertGreaterEqual(len(fast), 7)  # the first 10 kB went at once

    async def test_frame_limit(self):
        # A small board (ESP8266) asks for frames of at most info.frame bytes: file pieces with their 4-byte offset,
        # and REPL input, fit; a board without it gets the usual sizes.
        s, st, io = setup("fast", ack_every=1024)  # as an ESP8266 acks
        sizes = []
        inner = s.send_frame

        def record(kind, data=b"", sealer=None):
            sizes.append((kind, len(data)))
            return inner(kind, data, sealer)
        s.send_frame = record
        s.info = {"frame": 256}
        await s.files.put("/x", bytes(5000), max_frames_per_sec=0, bulk_rate=0)
        data_sizes = [n for k, n in sizes if k == DATA]
        self.assertEqual(max(data_sizes), 256)
        self.assertEqual(sum(n - 4 for n in data_sizes), 5000)
        self.assertLessEqual(st["most_in_flight"], 8 * 256)
        from iosignal.replproto import IN
        s.sealer = object()
        sizes.clear()
        s.send(b"x" * 1000)
        self.assertEqual([n for k, n in sizes if k == IN], [256, 256, 256, 232])
        s2, st2, _ = setup("fast")
        s2.info = {"mpy": "1.29.0"}
        self.assertEqual(s2.frame_limit(), 0)
        await s2.files.put("/x", bytes(3000), max_frames_per_sec=0, bulk_rate=0)


def board_sending(s, data, pieces=None, gap=0.05, chunk=1536):
    """A board that answers get and sends ``pieces`` (indexes; None: all) every ``gap`` seconds, then end."""
    import hashlib
    loop = asyncio.get_running_loop()
    parts = [data[i:i + chunk] for i in range(0, len(data), chunk)]

    async def run():
        for i, part in enumerate(parts):
            await asyncio.sleep(gap)
            if pieces is None or i in pieces:
                s.files._data(struct.pack("<I", i * chunk) + part)
                s.changed.set()
        s.files._reply({"op": "end", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        s.changed.set()

    def send_frame(kind, payload=b"", sealer=None):
        req = json.loads(payload)
        if req["op"] == "get":
            loop.call_soon(lambda: (s.files._reply({"op": "get", "ok": True, "size": len(data)}), s.changed.set()))
            loop.create_task(run())
    s.send_frame = send_frame


class GetTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_board_is_not_cut(self):
        # A paced board: longer than stall in total, never stalled.
        s = ReplSession(FakeIO(), "b", bytes(16), forward_secrecy=False)
        data = bytes(range(256)) * 40
        board_sending(s, data, gap=0.1)
        self.assertEqual(data, await s.files.get("/x", stall=0.5))

    async def test_missing_and_stalled(self):
        s = ReplSession(FakeIO(), "b", bytes(16), forward_secrecy=False)
        board_sending(s, bytes(10000), pieces={0, 1, 2, 4, 5, 6})
        with self.assertRaises(FsError) as e:
            await s.files.get("/x", stall=1.0)
        self.assertIn("pieces went missing", str(e.exception))
        s = ReplSession(FakeIO(), "b", bytes(16), forward_secrecy=False)
        board_sending(s, bytes(10000), gap=3.0)
        t0 = time.monotonic()
        with self.assertRaises(FsError) as e:
            await s.files.get("/x", stall=0.3)
        self.assertIn("nothing arrived", str(e.exception))
        self.assertLess(time.monotonic() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
