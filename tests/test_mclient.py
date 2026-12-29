"""mclient keep-alive (2026-11-30): only a PONG answers a PING, with room for a busy downlink, and a write
that does not finish closes the connection. A small cong server in this process stands in for the broker."""
import asyncio
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from iosignal import cong, mclient  # noqa: E402
from iosignal.boho import Boho  # noqa: E402
from iosignal.mclient import Client  # noqa: E402
from iosignal.protocol import IOMsg, State, signal_packet  # noqa: E402


class CongServer:
    """Hello, CID, PONG (unless ``answer`` is off), and ``feed`` messages every 20 ms when ``feeding``.
    ``reading`` off stops reading from the client, so its writes pile up."""

    def __init__(self):
        self.answer = True
        self.feeding = False
        self.reading = True
        self.pings = 0
        self.conns = 0
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return "cong://127.0.0.1:%d" % self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()

    async def _client(self, reader, writer):
        self.conns += 1
        parser = cong.Parser(1 << 20)
        writer.write(cong.pack(Boho().server_time_nonce()))
        feeder = asyncio.get_running_loop().create_task(self._feed(writer))
        try:
            while True:
                while not self.reading:
                    await asyncio.sleep(0.01)
                chunk = await reader.read(65536)
                if not chunk:
                    return
                for frame in parser.feed(chunk):
                    if frame[0] == IOMsg.CID_REQ:
                        writer.write(cong.pack(bytes([IOMsg.CID_RES]) + b"?m%d" % self.conns))
                    elif frame[0] == IOMsg.PING:
                        self.pings += 1
                        if self.answer:
                            writer.write(cong.pack(bytes([IOMsg.PONG])))
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            feeder.cancel()
            writer.close()

    async def _feed(self, writer):
        while True:
            if self.feeding:
                writer.write(cong.pack(signal_packet("feed", 1, b"x")))
            await asyncio.sleep(0.02)


async def until(predicate, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


class MClientTimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_quiet_client_asks_for_the_server_time(self):
        """Only encrypted packets carry the server's time; a client that only sends asks for one now and then."""
        asked = []

        async def serve(reader, writer):
            s = Boho()
            s.set_key("key")
            writer.write(cong.pack(s.server_time_nonce()))
            parser = cong.Parser(4096)
            while chunk := await reader.read(4096):
                for p in parser.feed(chunk):
                    if p[0] == IOMsg.CID_REQ:
                        writer.write(cong.pack(s.encrypt_session(bytes([IOMsg.CID_RES]) + b"abc")))
                    elif not s.is_authorized:
                        writer.write(cong.pack(s.verify_auth_req(p)))
                    elif p[0] == IOMsg.ENC:
                        asked.append(s.decrypt_session(p))
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        io = Client("cong://127.0.0.1:%d" % server.sockets[0].getsockname()[1], auth=("dev", "key"))
        io.watch_period = 0.02
        with unittest.mock.patch.object(mclient, "TIME_MS", 50):
            task = asyncio.get_running_loop().create_task(io.run())
            try:
                await until(lambda: len(asked) >= 2)
            finally:
                io.stop()
                task.cancel()
                server.close()
        self.assertEqual(bytes([IOMsg.SUBSCRIBE_REQ, 0, 0, 0, 8]) + b"abc@time", asked[-1])


class MClientKeepAliveTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, **periods):
        self.server = CongServer()
        url = await self.server.start()
        io = Client(url)
        io.watch_period = 0.02
        for name, value in periods.items():
            setattr(io, name, value)
        self.errors = []
        io.on_error = self.errors.append
        self.states = []
        io.on_state = self.states.append
        task = asyncio.get_running_loop().create_task(io.run())

        async def cleanup():
            io.stop()
            try:
                await asyncio.wait_for(task, 2)
            except Exception:  # noqa: BLE001
                task.cancel()
            self.server.reading = True  # let a paused handler end
            await asyncio.wait_for(self.server.close(), 5)
        self.addAsyncCleanup(cleanup)
        await io.ready(3000)
        return io

    async def test_messages_do_not_answer_a_ping_and_a_busy_link_waits_longer(self):
        io = await self.start(ping_period_ms=60000, active_ping_ms=100, pong_timeout_ms=100, pong_busy_timeout_ms=600)
        self.server.feeding = True
        for _ in range(5):                       # both ways working: PINGs after sending get PONGs
            io.signal("other", "a")
            await asyncio.sleep(0.1)
        self.assertEqual(State.READY, io.state)
        self.assertGreater(self.server.pings, 0)
        self.server.answer = False               # the server stops answering; its messages keep coming
        io.signal("other", "lost")
        started = asyncio.get_running_loop().time()
        await until(lambda: io.state != State.READY)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.5, "waited past pong_timeout_ms")
        self.assertIn("no PONG although messages keep coming in", self.errors)

    async def test_a_quiet_ping_without_pong_closes_after_pong_timeout(self):
        io = await self.start(ping_period_ms=50, pong_timeout_ms=100, pong_busy_timeout_ms=5000)
        await asyncio.sleep(0.2)
        self.assertEqual(State.READY, io.state)  # answered PINGs keep it
        self.server.answer = False
        started = asyncio.get_running_loop().time()
        await until(lambda: io.state != State.READY)
        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        self.assertIn("no reply to ping", self.errors)

    async def test_sending_pings_only_while_something_was_sent(self):
        io = await self.start(ping_period_ms=60000, active_ping_ms=100)
        await until(lambda: self.server.pings >= 1)   # the check PING after CID_REQ
        await until(lambda: not io._sent_since_ack)
        before = self.server.pings
        await asyncio.sleep(0.3)
        self.assertEqual(before, self.server.pings, "nothing sent since the PONG: no PING")
        io.signal("other", "a")
        await until(lambda: self.server.pings > before)

    async def test_a_write_that_does_not_finish_closes_the_connection(self):
        io = await self.start(ping_period_ms=60000, active_ping_ms=60000, send_stall_ms=300)
        self.server.reading = False
        big = "x" * 60000
        for _ in range(200):                     # far more than the socket buffers hold
            io.signal("bulk", big)
        await until(lambda: io.state != State.READY, timeout=5)
        self.assertIn("send stall", self.errors, self.errors)


if __name__ == "__main__":
    unittest.main()
