# Client behavior against an in-memory server built on the Python Boho server side (no network).
import asyncio
import unittest

from _path import iosignal  # noqa: F401
from iosignal import mbp
from iosignal.boho import Boho
from iosignal.client import (
    AuthError, Caps, DeliverError, IOSignal, PingError, RpcError, SignalCode, cid_req_packet, decode_signal_from,
    reconnect_delay, rx_skipped_size, server_caps, signal_req_packet, signal_res,
)
from iosignal.protocol import IOMsg, PayloadType, State, decode_signal, encode_payload, signal_packet


class FakeTransport:
    def __init__(self, server, url):
        self.server, self.url = server, url
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.boho = None  # server-side session when logged in
        self.cid = None
        self.caps = 0  # agreed in CID_REQ

    async def send(self, data):
        if self.closed:
            raise ConnectionError("closed")
        while self.server.stall_sends and not self.closed:  # a transport whose buffer does not drain
            await asyncio.sleep(0.01)
        self.server.handle(self, bytes(data))

    async def recv(self):
        item = await self.inbox.get()
        if item is None:
            raise ConnectionError("closed by server")
        return item

    async def close(self):
        if not self.closed:
            self.closed = True
            self.inbox.put_nowait(None)
            self.server.conns.discard(self)

    def push(self, data):
        """Server -> client, encrypted when the connection is logged in."""
        if self.boho is not None:
            data = self.boho.encrypt_session(data)
        self.inbox.put_nowait(data)


class FakeServer:
    """Enough of the iosignal server: hello, CID, idKey login (key = ID), signals, subscriptions, ping, calls,
    capabilities (``caps``: what this server has; 0 is a server from before them)."""

    def __init__(self, auth=True, hello=True, answer=True):
        self.auth, self.hello, self.answer = auth, hello, answer
        self.conns: set[FakeTransport] = set()
        self.urls = []
        self.received = []  # (conn, plaintext packet)
        self.subscribed = []
        self.next_cid = 0
        self.refuse = 0
        self.stall_sends = False
        self.caps = 7  # SIGNAL_RESULT | SENDER | RX_SKIP_NOTICE
        self.route_direct = True  # 'cid@topic' signals reach that connection (a subclass may route itself)
        self.reserved = {}  # resume: id 6 bytes -> (cid, key), given with CID_KEY when caps has RESUME (8)
        self.resume_tries = 0

    async def connect(self, url):
        self.urls.append(url)
        if self.refuse:
            self.refuse -= 1
            raise ConnectionRefusedError("refused")
        t = FakeTransport(self, url)
        self.conns.add(t)
        if self.hello:
            t.challenge_boho = Boho()
            t.inbox.put_nowait(t.challenge_boho.server_time_nonce())
        return t

    def handle(self, t, data):
        if not self.answer:
            return
        if data[0] == IOMsg.ENC:
            data = t.boho.decrypt_session(data)
            assert data is not None, "server could not decrypt"
        self.received.append((t, data))
        kind = data[0]
        if kind == IOMsg.CID_REQ:
            if t.cid is None:
                self.next_cid += 1
                t.cid = f"?a{self.next_cid}"
            # Capabilities: only a CID_REQ of 9 bytes gets SERVER_CAPS, before CID_RES.
            t.caps = int.from_bytes(data[5:9], "little") & self.caps if len(data) >= 9 else 0
            if len(data) >= 9 and self.caps:
                t.push(bytes([IOMsg.SERVER_CAPS]) + t.caps.to_bytes(4, "little"))
            t.push(bytes([IOMsg.CID_RES]) + t.cid.encode())
            if t.caps & 8 and t.boho is None:
                rid = bytes([self.next_cid]) * 6
                key = ("k%d" % self.next_cid).ljust(22, "x")
                self.reserved[rid] = (t.cid, key)
                t.push(bytes([IOMsg.CID_KEY]) + rid + key.encode())
        elif kind == IOMsg.AUTH_REQ and data[1] == 0x3F:  # resume: '?' | id 6 | 0
            self.resume_tries += 1
            b = t.challenge_boho
            entry = self.reserved.get(bytes(data[2:8]))
            res = None
            if entry is not None:
                b.set_key(entry[1])
                res = b.verify_auth_req(data)
            if res is None:
                t.inbox.put_nowait(bytes([IOMsg.AUTH_FAIL]))
            else:
                t.inbox.put_nowait(res)
                t.boho = b
                t.cid = entry[0]
        elif kind == IOMsg.AUTH_REQ:
            b = t.challenge_boho
            login = b.id8_of(data).rstrip(b"\x00")
            b.set_key(login)
            res = b.verify_auth_req(data) if self.auth else None
            if res is None:
                t.inbox.put_nowait(bytes([IOMsg.AUTH_FAIL]))
            else:
                t.inbox.put_nowait(res)
                t.boho = b
                t.cid = login.decode()
        elif kind == IOMsg.SUBSCRIBE:
            self.subscribed.append(data[2:2 + data[1]].decode())
        elif kind == IOMsg.PING:
            t.push(bytes([IOMsg.PONG]))
        elif kind == IOMsg.CALL:
            req = mbp.unpack(data)
            if req["topic"] == "echo":
                body = {"args": req.args}
                status = 0
            elif req["topic"] == "slow":
                return
            else:
                body, status = "TEST_FAIL", 200
            t.push(mbp.pack(mbp.u8("#t", IOMsg.RESPONSE_MBP), mbp.u8("status", status), mbp.u16("mid", req["mid"]),
                            mbp.value("body", body)))
        elif kind == IOMsg.SIGNAL_REQ:
            if t.caps & 1:
                self.signal_req(t, data)
        elif kind == IOMsg.SIGNAL:
            if self.route_direct:
                self.direct(t, data)
            sig = decode_signal(data)
            # Echo channel: what is sent to "echo" comes back on "echo-back".
            if sig.tag == "echo":
                t.push(signal_packet("echo-back", sig.type, data[3 + data[1]:]))

    def direct(self, t, signal):
        """'cid@topic' goes to that connection as '@topic', with the sender when the receiver asked (SENDER)."""
        tag = signal[2:2 + signal[1]].decode()
        cid, at, topic = tag.partition("@")
        to = next((c for c in self.conns if c.cid == cid), None) if at and cid else None
        if to is None:
            return False
        body = bytes([1 + len(topic)]) + b"@" + topic.encode() + signal[2 + signal[1]:]
        if to.caps & 2:
            to.push(bytes([IOMsg.SIGNAL_FROM, len(t.cid)]) + t.cid.encode() + body)
        else:
            to.push(bytes([IOMsg.SIGNAL]) + body)
        return True

    def signal_req(self, t, data):
        """[SIGNAL_REQ][mid u16 LE] + a SIGNAL without its type byte. 'silent…' tags get no answer."""
        signal = bytes([IOMsg.SIGNAL]) + data[3:]
        tag = signal[2:2 + signal[1]].decode()
        if tag.startswith("silent"):
            return
        if "@" in tag:
            code, count = (0, 1) if self.direct(t, signal) else (1, 0)
        elif tag.startswith("$"):
            code, count = 5, 0
        elif tag == "odd":
            code, count = 99, 0  # a code this client does not know
        else:
            count = self.subscribed.count(tag)
            code = 0 if count else 2
        t.push(bytes([IOMsg.SIGNAL_RES]) + data[1:3] + bytes([code]) + count.to_bytes(2, "little"))

    def drop_all(self):
        for t in list(self.conns):
            t.closed = True
            t.inbox.put_nowait(None)
        self.conns.clear()

    def signals(self, conn=None):
        return [decode_signal(d) for c, d in self.received if d[0] == IOMsg.SIGNAL and (conn is None or c is conn)]


async def until(predicate, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.005)


class ClientTest(unittest.IsolatedAsyncioTestCase):
    def make(self, server, **periods):
        io = IOSignal("ws://test", connect=server.connect)
        io.check_period = periods.get("check", 0.02)
        io.reconnect_base = periods.get("base", 0.02)
        for k in ("ping_period", "pong_timeout", "hello_timeout", "call_timeout", "active_ping_period",
                  "pong_busy_timeout", "send_stall_timeout"):
            if k in periods:
                setattr(io, k, periods[k])
        self.errors = []
        io.on_event("error", self.errors.append)
        self.addAsyncCleanup(io.aclose)
        return io

    async def test_anonymous_ready_subscribes_and_dispatches(self):
        server = FakeServer()
        io = self.make(server)
        got, messages, states = [], [], []
        io.listen("echo-back", got.append)
        io.on_event("message", messages.append)
        io.on_event("state", states.append)
        io.open()
        cid = await io.ready()
        self.assertEqual("?a1", cid)
        self.assertFalse(io.is_encrypted)
        await until(lambda: server.subscribed == ["echo-back"])
        self.assertTrue(io.signal("echo", "hi"))
        await until(lambda: got)
        self.assertEqual(("echo-back", "hi"), (got[0].tag, got[0].text))
        self.assertIs(got[0], messages[0])
        self.assertEqual([State.CONNECTING, State.OPEN, State.SERVER_READY, State.READY], states)
        self.assertEqual([], self.errors)

    async def test_payload_types_on_the_wire(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        io.signal("room")
        io.signal("room", 42)
        io.signal("room", {"a": 1})
        io.signal("room", "x", b"\x01")
        await until(lambda: len(server.signals()) == 4)
        s = server.signals()
        self.assertEqual([PayloadType.EMPTY, PayloadType.TEXT, PayloadType.OBJECT, PayloadType.MBA], [x.type for x in s])
        self.assertEqual(["x", b"\x01"], s[3].args)

    async def test_login_encrypts_both_ways(self):
        server = FakeServer()
        io = self.make(server)
        io.auth("dev1", "dev1")
        got = []
        io.listen("echo-back", got.append)
        io.open()
        self.assertEqual("dev1", await io.ready())
        self.assertTrue(io.is_authorized and io.is_encrypted)
        io.signal("echo", "안녕")
        await until(lambda: got)
        self.assertEqual("안녕", got[0].text)
        self.assertIn("echo-back", server.subscribed)

    async def test_id_dot_key_form(self):
        server = FakeServer()
        io = self.make(server)
        io.auth("dev2.dev2")
        self.assertEqual("dev2", io.auth_id)
        io.open()
        self.assertEqual("dev2", await io.ready())
        with self.assertRaises(ValueError):
            io.auth("nodot")

    async def test_wrong_key(self):
        server = FakeServer()
        io = self.make(server)
        io.auth("dev1", "nope")
        io.open()
        with self.assertRaises(AuthError):
            await io.ready()
        self.assertEqual(State.AUTH_FAIL, io.state)
        self.assertEqual("", io.cid)

    async def test_server_without_login_answers_auth_fail(self):
        server = FakeServer(auth=False)
        io = self.make(server)
        io.auth("dev1", "dev1")
        io.open()
        with self.assertRaises(AuthError):
            await io.ready()

    async def test_login_on_open_socket(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        self.assertEqual("?a1", await io.ready())
        io.login("dev3", "dev3")
        await until(lambda: io.cid == "dev3")
        self.assertTrue(io.is_encrypted)

    async def test_calls(self):
        server = FakeServer()
        io = self.make(server, call_timeout=0.1)
        with self.assertRaises(RpcError):
            await io.call("svc", "echo")  # not connected
        io.open()
        await io.ready()
        res = await io.call("svc", "echo", "a", 2, True)
        self.assertTrue(res.ok)
        self.assertEqual({"args": ["a", 2, True]}, res.body)
        with self.assertRaises(RpcError) as failed:
            await io.call("svc", "nope")
        self.assertEqual(200, failed.exception.response.status)
        self.assertEqual("TEST_FAIL", failed.exception.response.body)
        with self.assertRaises(RpcError) as slow:
            await io.call("svc", "slow")
        self.assertEqual("timeout", str(slow.exception))

    async def test_capabilities_are_agreed_in_cid_req(self):
        server = FakeServer()
        io = self.make(server)
        self.assertEqual(Caps.SIGNAL_RESULT | Caps.SENDER | Caps.RX_SKIP_NOTICE | Caps.RESUME, io.want_caps)
        self.assertEqual(0, io.caps)
        io.open()
        await io.ready()
        req = next(d for _, d in server.received if d[0] == IOMsg.CID_REQ)
        self.assertEqual(bytes([0xC1, 0, 0, 0, 0, 15, 0, 0, 0]), req)
        self.assertEqual(7, io.caps)
        self.assertEqual([True, True, True, False, False, True, False],
                         [io.can("SIGNAL_RESULT"), io.can("SENDER"), io.can("RX_SKIP_NOTICE"), io.can("RESUME"),
                          io.can("NOPE"), io.can(Caps.SENDER), io.can(Caps.RESUME)])
        io.close()
        self.assertEqual(0, io.caps)  # of one connection
        await io.wait_for(State.READY, timeout=2)
        await until(lambda: io.caps == 7)

    async def test_resume_takes_the_anonymous_cid_back(self):
        server = FakeServer()
        server.caps = 15
        io = self.make(server)
        states = []
        io.on_event("state", states.append)
        got = []
        io.listen("echo-back", got.append)
        io.open()
        cid = await io.ready()
        self.assertFalse(io.resumed)
        await until(lambda: io._resume is not None)
        self.assertTrue(io.can("RESUME"))
        self.assertFalse(io.is_authorized)

        server.drop_all()
        await io.wait_for(State.CLOSED, timeout=2)
        await io.wait_for(State.READY, timeout=2)
        self.assertEqual(cid, io.cid)
        self.assertTrue(io.resumed)
        self.assertEqual(1, server.resume_tries)
        self.assertTrue(io.is_authorized)  # for Boho: the session may be encrypted
        self.assertIsNone(io.auth_id)
        # No login state was shown, and the connection works (encrypted both ways here).
        self.assertFalse({State.AUTH_REQ, State.AUTH_RES, State.AUTH_FAIL} & set(states))
        io.signal("echo", "after")
        await until(lambda: got)
        self.assertEqual("after", got[0].text)

        # The server forgot: refused without an error or a login state, a new CID and a new key.
        server.reserved.clear()
        server.drop_all()
        await io.wait_for(State.CLOSED, timeout=2)
        await io.wait_for(State.READY, timeout=2)
        self.assertNotEqual(cid, io.cid)
        self.assertFalse(io.resumed)
        self.assertFalse(io.is_authorized)
        self.assertEqual(2, server.resume_tries)
        self.assertFalse({State.AUTH_REQ, State.AUTH_RES, State.AUTH_FAIL} & set(states))
        await until(lambda: io._resume is not None)
        self.assertEqual([], [e for e in self.errors if not isinstance(e, ConnectionError)])  # only our drops

        # A wrong key is refused the same way.
        io._resume = (io._resume[0], "z" * 22)
        second = io.cid
        server.drop_all()
        await io.wait_for(State.CLOSED, timeout=2)
        await io.wait_for(State.READY, timeout=2)
        self.assertNotEqual(second, io.cid)
        self.assertFalse(io.resumed)

    async def test_resume_is_not_tried_without_the_capability_or_with_a_login(self):
        server = FakeServer()
        server.caps = 15
        io = self.make(server)
        io.want_caps = 7
        io.open()
        await io.ready()
        await asyncio.sleep(0.05)
        self.assertIsNone(io._resume)  # not asked: no key
        self.assertEqual({}, server.reserved)

        member = self.make(server)
        member.auth("dev", "dev")
        member.open()
        self.assertEqual("dev", await member.ready())
        await asyncio.sleep(0.05)
        self.assertIsNone(member._resume)
        server.drop_all()
        await member.wait_for(State.CLOSED, timeout=2)
        await member.wait_for(State.READY, timeout=2)
        self.assertEqual(("dev", False, 0), (member.cid, member.resumed, server.resume_tries))

    async def test_login_on_a_resumed_connection_uses_a_new_one(self):
        server = FakeServer()
        server.caps = 15
        io = self.make(server)
        io.open()
        cid = await io.ready()
        await until(lambda: io._resume is not None)
        server.drop_all()
        await io.wait_for(State.CLOSED, timeout=2)
        await io.wait_for(State.READY, timeout=2)
        self.assertEqual((cid, True), (io.cid, io.resumed))
        connections = len(server.urls)
        io.login("dev", "dev")
        await until(lambda: io.cid == "dev" and io.state == State.READY)
        self.assertEqual(connections + 1, len(server.urls))
        self.assertFalse(io.resumed)
        self.assertIsNone(io._resume)
        self.assertEqual("dev", io.auth_id)

    async def test_asking_for_no_capabilities_sends_the_old_cid_req(self):
        server = FakeServer()
        io = self.make(server)
        io.want_caps = 0
        io.open()
        await io.ready()
        self.assertEqual([bytes([0xC1])], [d for _, d in server.received if d[0] == IOMsg.CID_REQ])
        self.assertEqual(0, io.caps)
        with self.assertRaises(DeliverError) as e:
            await io.deliver("room", 1)
        self.assertEqual("UNSUPPORTED", e.exception.code)

    async def test_capabilities_are_what_both_sides_have(self):
        server = FakeServer()
        server.caps = Caps.SENDER | Caps.RESUME
        io = self.make(server)
        io.want_caps = Caps.SIGNAL_RESULT | Caps.SENDER
        io.open()
        await io.ready()
        self.assertEqual(Caps.SENDER, io.caps)  # RESUME was not asked for
        one = self.make(FakeServer())
        one.want_caps = Caps.SIGNAL_RESULT
        one.open()
        await one.ready()
        self.assertEqual(Caps.SIGNAL_RESULT, one.caps)

    async def test_an_older_server_agrees_to_nothing(self):
        server = FakeServer()
        server.caps = 0  # reads the first five bytes of CID_REQ and sends no SERVER_CAPS
        io = self.make(server)
        io.auth("dev1", "dev1").open()
        await io.ready()
        self.assertEqual(0, io.caps)
        self.assertTrue(io.signal("echo", "still works"))
        with self.assertRaises(DeliverError) as e:
            await io.deliver("room", 1)
        self.assertEqual("UNSUPPORTED", e.exception.code)

    async def test_presence(self):
        server = FakeServer()
        io = self.make(server)
        with self.assertRaises(ValueError):
            io.presence("")
        with self.assertRaises(ValueError):
            io.presence("cid@x")
        with self.assertRaises(TypeError):
            io.presence("room", "not a function")
        changes = []
        room = io.presence("room", lambda c: changes.append((sorted(c.members), c.joined, c.left, c.count, c.complete)))
        self.assertEqual((set(), 0, False), (room.members, room.count, room.complete))
        io.open()
        await io.ready()
        await until(lambda: "room$who" in server.subscribed)
        self.assertNotIn("room", server.subscribed)  # not the channel itself
        conn = next(iter(server.conns))

        async def who(text, tag="room$who"):
            n = len(server.received)
            conn.push(signal_packet(tag, *encode_payload(text)))
            io.ping()  # in order behind the pushed signal
            await until(lambda: len(server.received) > n)
            await asyncio.sleep(0.01)

        await who("=a,b")
        await who("&c")  # the list goes on
        await who("+d")
        await who("+d")  # already there
        await who("-a")
        await who("-zz")  # not there
        await who("+e,f")
        self.assertEqual([
            (["a", "b"], [], [], 2, True), (["a", "b", "c"], [], [], 3, True), (["a", "b", "c", "d"], ["d"], [], 4, True),
            (["a", "b", "c", "d"], [], [], 4, True), (["b", "c", "d"], [], ["a"], 3, True),
            (["b", "c", "d"], [], [], 3, True), (["b", "c", "d", "e", "f"], ["e", "f"], [], 5, True),
        ], changes)
        self.assertEqual(({"b", "c", "d", "e", "f"}, 5, True), (room.members, room.count, room.complete))
        # Not for the handler: an empty value, an unknown first character, a bad number, not text.
        del changes[:]
        for bad in ("", "?x", "*", "*-1", "*1.5", "*x"):
            await who(bad)
        conn.push(signal_packet("room$who", *encode_payload(b"=x")))
        await who("=")  # nobody
        self.assertEqual([([], [], [], 0, True)], changes)
        # Over the server's maxList: only the number, then single changes move it.
        del changes[:]
        await who("*600")
        await who("+x")
        await who("-x")
        await who("-y")
        self.assertEqual([([], [], [], 600, False), (["x"], ["x"], [], 601, False), ([], [], ["x"], 600, False),
                          ([], [], [], 599, False)], changes)
        await who("=a")
        self.assertEqual((["a"], [], [], 1, True), changes[-1])

        # Two watchers of one channel share the subscription; stop() of the last one drops it.
        other = io.presence("room")
        await who("+b")
        self.assertEqual(({"b"}, 1, False), (other.members, other.count, other.complete))  # it saw no list yet
        del changes[:]
        room.stop()
        room.stop()  # twice is fine
        await who("+c")
        self.assertEqual([], changes)
        self.assertEqual({"b", "c"}, other.members)
        self.assertIn("room$who", io.subscriptions)
        other.stop()
        self.assertNotIn("room$who", io.subscriptions)
        await until(lambda: any(d[0] == IOMsg.UNSUBSCRIBE and b"room$who" in d for _, d in server.received))
        # A tag the program subscribed itself stays subscribed; a coroutine handler runs as a task.
        io.subscribe("#lobby$who")
        seen = []

        async def later(change):
            seen.append(change.count)

        lobby = io.presence("#lobby", later)
        await who("=a,b,c", "#lobby$who")
        self.assertEqual([3], seen)
        lobby.stop()
        self.assertIn("#lobby$who", io.subscriptions)
        self.assertEqual([], self.errors)

    async def test_presence_list_comes_again_after_a_reconnect(self):
        server = FakeServer()
        io = self.make(server)
        room = io.presence("room")
        io.open()
        await io.ready()
        next(iter(server.conns)).push(signal_packet("room$who", *encode_payload("=a,b")))
        await until(lambda: room.count == 2)
        del server.subscribed[:]
        server.drop_all()
        await until(lambda: "room$who" in server.subscribed)  # subscribed again by itself
        next(iter(server.conns)).push(signal_packet("room$who", *encode_payload("=c")))
        await until(lambda: room.members == {"c"})
        self.assertEqual((1, True), (room.count, room.complete))

    async def test_deliver(self):
        server = FakeServer()
        a, b = self.make(server, call_timeout=0.1), self.make(server)
        with self.assertRaises(DeliverError) as e:
            await a.deliver("room", 1)  # not connected
        self.assertEqual("CONNECTION_CLOSED", e.exception.code)
        got = []
        b.on("@ask", got.append)
        b.listen("room", lambda s: None)
        a.open()
        b.open()
        await a.ready()
        await b.ready()
        await until(lambda: server.subscribed == ["room"])

        self.assertEqual(1, await a.deliver(b.cid + "@ask", "hello", 2))
        req = next(d for _, d in server.received if d[0] == IOMsg.SIGNAL_REQ)
        mid = req[1] | req[2] << 8
        self.assertEqual(bytes([0xD1, mid & 0xFF, mid >> 8]) + signal_packet(b.cid + "@ask", PayloadType.MJSON,
                                                                           b'["hello",2]')[1:], req)
        await until(lambda: got)
        self.assertEqual(("@ask", ["hello", 2]), (got[0].tag, got[0].args))
        self.assertEqual(1, await a.deliver("room"))  # a channel: its subscribers; an empty payload
        for tag, code in (("?nobody@ask", "NO_TARGET"), ("empty-room", "NO_SUBSCRIBER"), ("$own", "DENIED"),
                          ("odd", "ERROR"), ("silent", "TIMEOUT")):
            with self.assertRaises(DeliverError) as e:
                await a.deliver(tag, "x")
            self.assertEqual(code, e.exception.code, tag)
        with self.assertRaises(DeliverError) as e:
            await a.deliver("silent", "x", timeout=0.01)
        self.assertEqual("TIMEOUT", e.exception.code)
        self.assertEqual({}, a._deliveries)
        with self.assertRaises(ValueError):
            await a.deliver("x" * 256)

        # Message IDs are shared with call(): the answers do not cross.
        results = await asyncio.gather(a.call("svc", "echo", 1), a.deliver(b.cid + "@ask", 1), a.call("svc", "echo", 2))
        self.assertEqual([{"args": [1]}, 1, {"args": [2]}], [results[0].body, results[1], results[2].body])

        a.max_message_bytes, a._quota_told = 100, True
        with self.assertRaises(DeliverError) as e:
            await a.deliver("room", b"x" * 200)
        self.assertEqual("TOO_BIG", e.exception.code)
        a.max_message_bytes = None

        pending = asyncio.ensure_future(a.deliver("silent", "late", timeout=5))
        await asyncio.sleep(0.01)
        a.close()
        with self.assertRaises(DeliverError) as e:
            await pending
        self.assertEqual("CONNECTION_CLOSED", e.exception.code)
        with self.assertRaises(DeliverError) as e:
            await a.deliver(b.cid + "@ask", "late")
        self.assertEqual("CONNECTION_CLOSED", e.exception.code)
        self.assertEqual([], self.errors)

    async def test_deliver_on_a_logged_in_connection(self):
        server = FakeServer()
        io = self.make(server)
        io.auth("dev1", "dev1").open()
        await io.ready()
        self.assertEqual(7, io.caps)
        note = []
        io.on("@note", lambda s: note.append((io.from_cid, s.from_cid, s.text)))
        self.assertEqual(1, await io.deliver("dev1@note", "to myself"))
        await until(lambda: note)
        self.assertEqual([("dev1", "dev1", "to myself")], note)
        with self.assertRaises(DeliverError) as e:
            await io.deliver("nobody@note", "x")
        self.assertEqual("NO_TARGET", e.exception.code)

    async def test_a_direct_signal_names_its_sender(self):
        server = FakeServer()
        asker, answerer, plain = self.make(server), self.make(server), self.make(server)
        plain.want_caps = 0
        for io in (asker, answerer, plain):
            io.open()
            await io.ready()
        during, later, signals = [], [], []

        def on_ask(signal):
            during.append(answerer.from_cid)
            answerer.signal(answerer.from_cid + "@answer", signal.text + "!")

        async def slow(signal):  # a coroutine handler: a task, started after the dispatch returned
            await asyncio.sleep(0.02)
            later.append((answerer.from_cid, asker.from_cid))

        answerer.on("@ask", on_ask)
        answerer.on("@ask", slow)
        answerer.on("@", lambda s: during.append(answerer.from_cid))
        answerer.on_event("direct", lambda s: (during.append(answerer.from_cid), signals.append(s)))
        answers = []
        asker.on("@answer", answers.append)
        asker.signal(answerer.cid + "@ask", "why")
        await until(lambda: answers and later)
        self.assertEqual(("@answer", "why!", answerer.cid), (answers[0].tag, answers[0].text, answers[0].from_cid))
        self.assertEqual([asker.cid] * 3, during)
        self.assertEqual([(asker.cid, None)], later)
        self.assertEqual(asker.cid, signals[0].from_cid)  # stays with the signal
        self.assertEqual([None, None], [answerer.from_cid, asker.from_cid])  # outside a handler

        # A receiver that did not ask gets the plain SIGNAL: the same signal, no sender.
        seen = []
        plain.on("@ask", lambda s: seen.append((plain.from_cid, s.from_cid, s.tag, s.text)))
        asker.signal(plain.cid + "@ask", "why")
        await until(lambda: seen)
        self.assertEqual([(None, None, "@ask", "why")], seen)

        # A channel signal has no sender, and neither has a connection opened from a direct handler.
        room = []
        answerer.listen("echo-back", lambda s: room.append((answerer.from_cid, s.from_cid)))
        answerer.on("@again", lambda s: answerer.open())
        asker.signal(answerer.cid + "@again")
        await asyncio.sleep(0.02)
        await answerer.ready()
        await until(lambda: server.subscribed.count("echo-back") >= 2)
        answerer.signal("echo", "x")
        await until(lambda: room)
        self.assertEqual([(None, None)], room)
        self.assertEqual([], self.errors)

    async def test_rx_skipped_event(self):
        server = FakeServer()
        io = self.make(server)
        sizes = []
        io.on_event("rx_skipped", sizes.append)
        io.open()
        await io.ready()
        conn = next(iter(server.conns))
        conn.push(bytes([IOMsg.RX_SKIPPED, 0x9D, 0x01, 0, 0]))
        conn.push(bytes([IOMsg.RX_SKIPPED, 1]))  # truncated: ignored
        conn.push(bytes([IOMsg.SERVER_CAPS, 1]))
        conn.push(bytes([IOMsg.SIGNAL_RES, 1, 0]))
        conn.push(bytes([IOMsg.SIGNAL_FROM, 9, 65]))
        await io.ping_server()
        self.assertEqual([413], sizes)
        self.assertEqual(7, io.caps)
        self.assertEqual([], self.errors)

    async def test_pending_call_fails_when_connection_closes(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        call = asyncio.ensure_future(io.call("svc", "slow", timeout=5))
        await asyncio.sleep(0.01)
        io.close()
        with self.assertRaises(RpcError) as closed:
            await call
        self.assertEqual("Connection closed", str(closed.exception))

    async def test_reconnect_resubscribes(self):
        server = FakeServer()
        io = self.make(server)
        io.subscribe("a,b")
        io.open()
        await io.ready()
        await until(lambda: server.subscribed == ["a,b"])
        server.drop_all()
        await io.wait_for(State.CLOSED, timeout=1)
        self.assertEqual("", io.cid)
        await io.wait_for(State.READY, timeout=2)
        await until(lambda: server.subscribed == ["a,b", "a,b"])
        self.assertEqual("?a2", io.cid)

    async def test_connect_failure_retries(self):
        server = FakeServer()
        server.refuse = 2
        io = self.make(server)
        io.open()
        await io.ready(timeout=3)
        self.assertEqual(3, len(server.urls))
        self.assertTrue(any(isinstance(e, ConnectionRefusedError) for e in self.errors))

    async def test_silent_server_is_abandoned_after_ping(self):
        server = FakeServer()
        io = self.make(server, ping_period=0.05, pong_timeout=0.1)
        io.open()
        await io.ready()
        await asyncio.sleep(0.15)  # PINGs are answered: stays
        self.assertEqual(State.READY, io.state)
        server.answer = False
        await io.wait_for(State.CLOSED, timeout=2)
        self.assertTrue(any("no reply" in str(e) for e in self.errors))
        server.answer = True
        await io.wait_for(State.READY, timeout=2)

    async def _feed(self, server, stop):
        """Server -> every client: a message on "feed" every 20 ms (a busy downlink)."""
        while not stop.is_set():
            for t in list(server.conns):
                t.push(signal_packet("feed", 1, b"x"))
            await asyncio.sleep(0.02)

    async def test_messages_do_not_answer_a_ping_and_a_busy_link_waits_longer(self):
        # The server stops taking what the client sends (a link dead one way) but its messages keep coming in.
        server = FakeServer()
        io = self.make(server, ping_period=60, active_ping_period=0.1, pong_timeout=0.1, pong_busy_timeout=0.6)
        io.open()
        await io.ready()
        io.subscribe("feed")
        stop = asyncio.Event()
        feeder = asyncio.get_running_loop().create_task(self._feed(server, stop))
        self.addAsyncCleanup(lambda: (stop.set(), feeder)[1])
        # Working both ways: PINGs after sending get PONGs, the connection stays.
        for _ in range(5):
            io.signal("other", "a")
            await asyncio.sleep(0.1)
        self.assertEqual(State.READY, io.state)
        self.assertTrue(any(d[0] == IOMsg.PING for _, d in server.received))
        server.answer = False
        io.signal("other", "lost")
        started = asyncio.get_running_loop().time()
        await io.wait_for(State.CLOSED, timeout=3)
        took = asyncio.get_running_loop().time() - started
        self.assertGreaterEqual(took, 0.5, "waited for a PONG behind the incoming messages")
        self.assertTrue(any("no PONG in 0.6 s although messages keep coming in" in str(e) for e in self.errors),
                        self.errors)
        server.answer = True
        await io.wait_for(State.READY, timeout=2)

    async def test_a_quiet_ping_without_pong_closes_after_pong_timeout(self):
        server = FakeServer()
        io = self.make(server, ping_period=0.05, pong_timeout=0.1, pong_busy_timeout=5)
        io.open()
        await io.ready()
        server.answer = False
        started = asyncio.get_running_loop().time()
        await io.wait_for(State.CLOSED, timeout=2)
        self.assertLess(asyncio.get_running_loop().time() - started, 1.0, "quiet: not the busy wait")
        self.assertTrue(any("no reply from the server in 0.1 s" in str(e) for e in self.errors), self.errors)

    async def test_sending_pings_only_while_something_was_sent(self):
        server = FakeServer()
        io = self.make(server, ping_period=60, active_ping_period=0.1)
        io.open()
        await io.ready()
        await io.ping_server()                   # a PONG: nothing sent since
        before = sum(1 for _, d in server.received if d[0] == IOMsg.PING)
        await asyncio.sleep(0.3)
        self.assertEqual(before, sum(1 for _, d in server.received if d[0] == IOMsg.PING), "nothing sent: no PING")
        io.signal("other", "a")
        await until(lambda: sum(1 for _, d in server.received if d[0] == IOMsg.PING) > before)
        await until(lambda: not io._sent_since_ack)  # its PONG

    async def test_a_send_that_does_not_move_closes_the_connection(self):
        server = FakeServer()
        io = self.make(server, ping_period=60, active_ping_period=60, send_stall_timeout=0.2)
        io.open()
        await io.ready()
        server.stall_sends = True
        io.signal("other", "stuck")
        await io.wait_for(State.CLOSED, timeout=2)
        self.assertTrue(any("nothing went out in 0.2 s" in str(e) for e in self.errors), self.errors)
        server.stall_sends = False
        await io.wait_for(State.READY, timeout=2)

    async def test_ping_server(self):
        server = FakeServer()
        io = self.make(server)
        with self.assertRaises(PingError) as e:
            await io.ping_server()
        self.assertEqual("NOT_READY", e.exception.code)
        io.open()
        await io.ready()
        ms = await io.ping_server()
        self.assertIsInstance(ms, float)
        self.assertGreaterEqual(ms, 0.0)
        for bad in (0, 61, "1", True):
            with self.assertRaises(PingError) as e:
                await io.ping_server(bad)
            self.assertEqual("INVALID_ARGUMENT", e.exception.code)

        server.answer = False
        first = asyncio.ensure_future(io.ping_server(0.1))
        await asyncio.sleep(0.01)
        with self.assertRaises(PingError) as e:
            await io.ping_server()
        self.assertEqual("BUSY", e.exception.code)
        with self.assertRaises(PingError) as e:
            await first
        self.assertEqual("TIMEOUT", e.exception.code)

        waiting = asyncio.ensure_future(io.ping_server(5))
        await asyncio.sleep(0.01)
        io.close()
        with self.assertRaises(PingError) as e:
            await waiting
        self.assertEqual("CONNECTION_CLOSED", e.exception.code)
        server.answer = True
        await io.wait_for(State.READY, timeout=2)
        self.assertGreaterEqual(await io.ping_server(), 0.0)  # the guard was released

    async def test_logged_in_ws_sends_nothing_plain_before_ready(self):
        server = FakeServer()
        io = self.make(server)
        sent_at_open = []
        io.on_event("state", lambda s: sent_at_open.append(io.signal("room#t", "secret"))
                    if s == State.OPEN else None)
        io.auth("dev1", "dev1").open()
        await io.ready()
        self.assertEqual([False], sent_at_open)
        self.assertFalse(any(b"secret" in p for _, p in server.received))
        self.assertTrue(io.signal("room#t", "after"))

    async def test_ready_timeout_is_builtin_timeout_error(self):
        server = FakeServer(hello=False)
        io = self.make(server)
        io.open()
        with self.assertRaises(TimeoutError):
            await io.ready(timeout=0.05)

    async def test_ping_server_waits_past_earlier_pongs(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        server.answer = False
        io.ping()  # a keepalive PING still on the way
        first = asyncio.ensure_future(io.ping_server(2))
        await asyncio.sleep(0.01)
        conn = next(iter(server.conns))
        conn.push(bytes([IOMsg.PONG]))  # answers the earlier PING only
        await asyncio.sleep(0.05)
        self.assertFalse(first.done())
        conn.push(bytes([IOMsg.PONG]))
        self.assertGreaterEqual(await first, 0.0)

    async def test_over_size_call_says_so(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        io.max_message_bytes, io._quota_told = 100, True
        with self.assertRaises(RpcError) as e:
            await io.call("svc", "echo", b"x" * 200)
        self.assertEqual("over size", str(e.exception))
        io.close()
        with self.assertRaises(RpcError) as e:
            await io.call("svc", "echo", 1)
        self.assertEqual("not connected", str(e.exception))

    async def test_no_hello_is_abandoned(self):
        server = FakeServer(hello=False)
        io = self.make(server, hello_timeout=0.05)
        io.open()
        await io.wait_for(State.CLOSED, timeout=1)
        self.assertTrue(any("no reply" in str(e) for e in self.errors))

    async def test_stop_does_not_reconnect(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        io.stop()
        await asyncio.sleep(0.1)
        self.assertEqual(State.STOP, io.state)
        self.assertEqual(1, len(server.urls))
        self.assertFalse(io.signal("x", "y"))

    async def test_auth_clear_stops(self):
        server = FakeServer()
        io = self.make(server)
        io.auth("dev1", "dev1")
        io.open()
        await io.ready()
        next(iter(server.conns)).push(bytes([IOMsg.AUTH_CLEAR]))
        await io.wait_for(State.STOP, timeout=1)
        self.assertIsNone(io.auth_id)

    async def test_redirect_then_back_to_own_url(self):
        server = FakeServer()
        io = self.make(server)
        io.open()
        await io.ready()
        next(iter(server.conns)).push(bytes([IOMsg.SERVER_REDIRECT]) + b"ws://broker")
        await until(lambda: io.connected_url == "ws://broker" and io.state == State.READY)
        self.assertEqual("ws://test", io.url)
        server.drop_all()
        await until(lambda: io.connected_url == "ws://test" and io.state == State.READY)

    async def test_quota_and_over_size(self):
        server = FakeServer()
        io = self.make(server)
        over = []
        io.on_event("over_size", lambda: over.append(1))
        io.open()
        await io.ready()
        next(iter(server.conns)).push(bytes([IOMsg.QUOTA]) + (20).to_bytes(4, "little"))
        await until(lambda: io.max_message_bytes == 20)
        self.assertTrue(io.signal("t", "short"))
        self.assertFalse(io.signal("t", "x" * 30))
        self.assertEqual([1], over)

    async def test_direct_and_handler_errors(self):
        server = FakeServer()
        io = self.make(server)
        seen, directs, async_seen = [], [], []

        def bad(sig):
            raise RuntimeError("handler bug")

        async def later(sig):
            await asyncio.sleep(0)
            async_seen.append(sig.tag)

        io.on("@", lambda s: seen.append(("@", s.tag)))
        io.on("@set", bad)
        io.on("@set", lambda s: seen.append(("@set", s.text)))
        io.on("@set", later)
        io.on_event("direct", directs.append)
        io.open()
        await io.ready()
        conn = next(iter(server.conns))
        conn.push(signal_packet("@set", *encode_payload("1")))
        conn.push(signal_packet("@", *encode_payload("2")))
        await until(lambda: len(directs) == 2 and async_seen)
        self.assertEqual([("@", "@set"), ("@set", "1"), ("@", "@")], seen)
        self.assertEqual(["@set"], async_seen)
        self.assertEqual(["handler bug"], [str(e) for e in self.errors])
        self.assertEqual(State.READY, io.state)

    async def test_tag_checks(self):
        io = self.make(FakeServer())
        with self.assertRaises(ValueError):
            io.subscribe("room,@set")
        with self.assertRaises(ValueError):
            io.on("", lambda s: None)
        with self.assertRaises(ValueError):
            io.on_event("nope", lambda: None)

    async def test_iam_and_server_signal_are_parsed(self):
        server = FakeServer()
        io = self.make(server)
        iam, ss = [], []
        io.on_event("iam", iam.append)
        io.on_event("server_signal", ss.append)
        io.open()
        await io.ready()
        conn = next(iter(server.conns))
        conn.push(bytes([IOMsg.IAM_RES]) + b'{"ip":"1.2.3.4"}')
        conn.push(bytes([IOMsg.SERVER_SIGNAL]) + b"plain")
        await until(lambda: iam and ss)
        self.assertEqual({"ip": "1.2.3.4"}, iam[0])
        self.assertEqual("plain", ss[0])

    def test_capability_packets(self):
        self.assertEqual(b"\xc1", cid_req_packet())
        self.assertEqual(b"\xc1", cid_req_packet(0, 160))
        self.assertEqual(bytes([0xC1, 0, 0, 0, 0, 7, 0, 0, 0]), cid_req_packet(7))
        self.assertEqual(bytes([0xC1, 0xA0, 0, 0, 0, 4, 0, 0, 0]), cid_req_packet(Caps.RX_SKIP_NOTICE, 160))
        self.assertEqual(bytes([0xC1, 4, 3, 2, 1, 0x0F, 0, 0, 0x80]), cid_req_packet(0x8000000F, 0x01020304))
        self.assertEqual(0x80000007, server_caps(bytes([0xC8, 7, 0, 0, 0x80])))
        self.assertIsNone(server_caps(bytes([0xC8, 7, 0, 0])))
        self.assertEqual(0x01020304, rx_skipped_size(bytes([0xC9, 4, 3, 2, 1])))
        self.assertIsNone(rx_skipped_size(bytes([0xC9])))
        self.assertEqual(bytes([0xD1, 0x34, 0x12, 4]) + b"room" + bytes([1]) + b"hi\x00",
                         signal_req_packet(0x1234, signal_packet("room", *encode_payload("hi"))))
        self.assertEqual((0x1234, 2, 0x0201), signal_res(bytes([0xD8, 0x34, 0x12, 2, 1, 2])))
        self.assertIsNone(signal_res(bytes([0xD8, 0x34, 0x12, 2, 1])))
        self.assertEqual(["OK", "NO_TARGET", "NO_SUBSCRIBER", "TOO_BIG", "RATE_LIMITED", "DENIED", "BAD_TAG"],
                         [SignalCode(n).name for n in range(7)])
        self.assertEqual((0xC8, 0xC9, 0xD7, 0xD8, 0xD1), (IOMsg.SERVER_CAPS, IOMsg.RX_SKIPPED, IOMsg.SIGNAL_FROM,
                                                         IOMsg.SIGNAL_RES, IOMsg.SIGNAL_REQ))
        packet = bytes([0xD7, 3]) + b"?ab" + bytes([4]) + b"@ask" + bytes([1]) + b"why\x00"
        signal = decode_signal_from(packet)
        self.assertEqual(("?ab", "@ask", PayloadType.TEXT, b"why"), (signal.from_cid, signal.tag, signal.type, signal.data))
        self.assertEqual("", decode_signal_from(bytes([0xD7, 0, 1]) + b"@" + bytes([0])).from_cid)
        for cut in (packet[:1], packet[:4], packet[:6], packet[:9]):
            self.assertIsNone(decode_signal_from(cut), cut)
        self.assertIsNone(decode_signal(signal_packet("room", 0)).from_cid)

    def test_reconnect_delay(self):
        self.assertEqual(0.5, reconnect_delay(0, 0.5))
        self.assertAlmostEqual(3.0, reconnect_delay(1, 0.5))
        self.assertAlmostEqual(6.0, reconnect_delay(2, 0.5))
        self.assertAlmostEqual(30.0, reconnect_delay(10, 0.5))
        self.assertAlmostEqual(24.0, reconnect_delay(10, 0.0))


if __name__ == "__main__":
    unittest.main()
