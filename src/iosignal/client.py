"""asyncio IOSignal client over WebSocket.

Behavior follows the JS client (iosignal src/client/IOCore.js) as the Kotlin client ports it:

- Anonymous connection (CID_REQ), or Boho login with :meth:`IOSignal.auth`. A logged-in ``ws://`` session
  encrypts signals, subscriptions, IAM and calls as ENC (Boho on Ascon, JS ENC_MODE.AUTO); ``wss://`` relies on TLS.
- Subscriptions are remembered and sent again after every reconnect.
- A keepalive task checks the connection every 3 s: reconnects with jitter and backoff, closes a connection
  whose server never says hello or stops answering, and PINGs when nothing was received for 40 s.

Sending is synchronous: :meth:`signal`, :meth:`subscribe` and the others queue packets for the socket's
writer task and return False when nothing is connected. Call them from the event loop thread (handlers do).

Handlers may be plain functions or coroutine functions; coroutines run as tasks. A handler that raises is
reported on the ``error`` event and never stops the receive loop.

Capabilities (iosignal protocol stage B): the client asks for ``want_caps`` in CID_REQ and the server answers
with the ones it has (``caps``, :meth:`IOSignal.can`). On them ride :meth:`IOSignal.deliver` (a signal with the
server's answer), the sender of a direct signal (``Signal.from_cid``, ``IOSignal.from_cid``) and the
``rx_skipped`` event. An older server agrees to none and everything else works as before.

Resume (stage C): a server with address CIDs and resume gives an anonymous client a key for its CID (CID_KEY,
kept in memory). The next connection logs in with it and gets the same CID (``IOSignal.resumed``); when the
server refuses (a restart, another address, too late) the client quietly asks for a new CID. No login state
is shown for it, and :meth:`IOSignal.login` on a resumed connection logs in on a new one.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import random
import time
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
from typing import Any, Awaitable, Callable, NamedTuple, Protocol

from . import mbp
from .boho import ENC_META, Boho
from .protocol import (
    IOMsg, PayloadType, Signal, State, decode_signal, encode_payload, encode_subscription_tags, encode_tag,
    max_message_bytes, signal_packet, signal_size, subscription_batches, tagged,
)

__all__ = ["IOSignal", "RpcResponse", "RpcError", "AuthError", "DeliverError", "Caps", "SignalCode", "Transport",
           "Presence", "PresenceChange",
           "websocket_transport", "cong_transport", "default_transport", "CongTransport", "EVENTS",
           "cid_req_packet", "server_caps", "signal_req_packet", "signal_res", "decode_signal_from", "rx_skipped_size"]

log = logging.getLogger("iosignal")

CONNECTION_CHECKER_PERIOD = 3.0
CLIENT_PING_PERIOD = 40.0
PONG_TIMEOUT = 15.0
# Only a PONG answers a PING: other messages show that the server reaches this client, not that what it
# sends reaches the server. A client that sent something pings ACTIVE_PING_PERIOD after the last PONG even
# while messages keep coming in. While they keep coming in, the PONG may wait behind them, so a PING without
# a PONG is closed after PONG_BUSY_TIMEOUT; with nothing coming in, after PONG_TIMEOUT. Sends that wait and
# do not move for SEND_STALL_TIMEOUT close the connection. (JS iosignal SIZE_LIMIT, the browser client's
# pongCheck; the Kotlin client the same, 2026-11-30.)
ACTIVE_PING_PERIOD = 20.0
PONG_BUSY_TIMEOUT = 60.0
SEND_STALL_TIMEOUT = 10.0
SERVER_HELLO_TIMEOUT = 15.0
RECONNECT_JITTER = 1.0
RECONNECT_BASE = 3.0
RECONNECT_MAX = 30.0
PROMISE_TIMEOUT = 5.0
LOGIN_ID_BYTES = 8

EVENTS = ("state", "ready", "message", "direct", "server_signal", "iam", "pong", "over_size", "rx_skipped", "error")

_SENDABLE = {State.OPEN, State.SERVER_READY, State.AUTH_REQ, State.AUTH_RES, State.AUTH_FAIL, State.READY}


class Transport(Protocol):
    """One open connection: binary messages in and out."""

    async def send(self, data: bytes) -> None: ...

    async def recv(self) -> bytes | str:
        """Next message; raises when the connection ends."""

    async def close(self) -> None: ...


Connector = Callable[[str], Awaitable[Transport]]


class CongTransport:
    """TCP with CongSocket framing (``cong://host:port``), as the JS IOCongSocket and the Arduino boards."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        from .cong import Parser
        self._reader, self._writer = reader, writer
        self._parser = Parser(1 << 24)
        self._ready: list[bytes] = []

    async def send(self, data: bytes) -> None:
        from .cong import pack
        self._writer.write(pack(bytes(data)))
        await self._writer.drain()

    async def recv(self) -> bytes:
        while not self._ready:
            chunk = await self._reader.read(65536)
            if not chunk:
                raise ConnectionError("closed by the server")
            self._ready.extend(self._parser.feed(chunk))
        return self._ready.pop(0)

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass


async def cong_transport(url: str) -> Transport:
    host, _, port = url[len("cong://"):].rstrip("/").rpartition(":")
    if not host or not port.isdigit():
        raise ValueError("a cong URL is cong://host:port")
    reader, writer = await asyncio.open_connection(host, int(port))
    return CongTransport(reader, writer)


async def default_transport(url: str) -> Transport:
    """``cong://`` over TCP, anything else (``ws://``, ``wss://``) with the ``websockets`` package."""
    if url.lower().startswith("cong://"):
        return await cong_transport(url)
    return await websocket_transport(url)


async def websocket_transport(url: str) -> Transport:
    """Default connector, with the ``websockets`` package. Its own protocol pings are off: IOSignal PINGs."""
    from websockets.asyncio.client import connect

    return await connect(url, max_size=None, ping_interval=None, compression=None, open_timeout=None)


@dataclass(frozen=True)
class RpcResponse:
    """Reply to :meth:`IOSignal.call`. Status 0~127 is success, 128~255 failure."""

    mid: int
    status: int
    body: Any
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status < 128


class RpcError(Exception):
    """A failed call: a failure ``response`` from the service, a timeout, or a closed connection."""

    def __init__(self, message: str, response: RpcResponse | None = None):
        super().__init__(message)
        self.response = response


class PingError(Exception):
    """A failed :meth:`IOSignal.ping_server`. ``code`` is the JS ``pingServer`` error code:
    ``INVALID_ARGUMENT``, ``NOT_READY``, ``BUSY``, ``TIMEOUT`` or ``CONNECTION_CLOSED``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class AuthError(Exception):
    """The server refused the login (AUTH_FAIL) or cleared it (AUTH_CLEAR)."""


class Caps(IntFlag):
    """Capability bits of CID_REQ and SERVER_CAPS (iosignal CAPS). Only ever appended."""

    SIGNAL_RESULT = 1  # the client sends SIGNAL_REQ and reads SIGNAL_RES: deliver()
    SENDER = 2  # the client reads SIGNAL_FROM: from_cid
    RX_SKIP_NOTICE = 4  # the client reads RX_SKIPPED: the rx_skipped event
    RESUME = 8  # the client reads CID_KEY and takes its anonymous CID back when it connects again: resumed


class SignalCode(IntEnum):
    """The code of SIGNAL_RES: what the server did with a SIGNAL_REQ (iosignal SIGNAL_CODE)."""

    OK = 0
    NO_TARGET = 1  # no such CID online (or its delivery policy refuses this sender)
    NO_SUBSCRIBER = 2  # nobody subscribes to the channel
    TOO_BIG = 3  # over the receiver's limit or the sender's max_message_bytes
    RATE_LIMITED = 4  # dropped by a quota
    DENIED = 5  # a reserved tag, a host's tag or refusal, members only
    BAD_TAG = 6  # the tag is too long or the request is malformed


class DeliverError(Exception):
    """A failed :meth:`IOSignal.deliver`. ``code`` is the JS ``deliver`` error code: the server's answer
    ``NO_TARGET``, ``NO_SUBSCRIBER``, ``TOO_BIG``, ``RATE_LIMITED``, ``DENIED`` or ``BAD_TAG`` (``ERROR`` for one
    this client does not know), or ``TIMEOUT``, ``CONNECTION_CLOSED``, ``UNSUPPORTED`` from the client."""

    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code)
        self.code = code


class PresenceChange(NamedTuple):
    """What a :meth:`IOSignal.presence` handler gets on every change (the JS handler's object)."""

    members: set[str]  # the CIDs known to be on the channel (the Presence's own set: copy it to keep it)
    joined: list[str]  # CIDs of this change; both lists are empty for a list or a number
    left: list[str]
    count: int
    complete: bool  # False until a list came, and when the server only tells the number


class Presence:
    """Who is on a channel, kept up to date by :meth:`IOSignal.presence`. ``stop()`` ends it."""

    def __init__(self, channel: str):
        self.channel = channel
        self.members: set[str] = set()
        self.count = 0
        self.complete = False
        self.stop: Callable[[], None] = lambda: None

    def __repr__(self) -> str:
        return f"Presence({self.channel!r}, count={self.count}, complete={self.complete})"

    def _apply(self, text: Any) -> PresenceChange | None:
        """One ``<channel>$who`` value: ``=a,b`` the list, ``&c,d`` more of it, ``+cid``, ``-cid``, ``*n`` only
        the number (more members than the server lists). None for anything else."""
        if not isinstance(text, str) or not text:
            return None
        kind = text[0]
        cids = text[1:].split(",") if len(text) > 1 else []
        joined: list[str] = []
        left: list[str] = []
        if kind == "=":
            self.members = set(cids)
            self.complete = True
        elif kind == "&":
            self.members.update(cids)
        elif kind == "+":
            joined = [c for c in dict.fromkeys(cids) if c not in self.members]
            self.members.update(joined)
        elif kind == "-":
            left = [c for c in dict.fromkeys(cids) if c in self.members]
            self.members.difference_update(left)
        elif kind == "*":
            digits = text[1:]
            if not (digits.isascii() and digits.isdigit()):
                return None
            self.members = set()
            self.count = int(digits)
            self.complete = False
            return PresenceChange(self.members, joined, left, self.count, False)
        else:
            return None
        if self.complete:
            self.count = len(self.members)
        elif kind == "+":
            self.count += 1 if joined else 0
        elif kind == "-":
            self.count = max(0, self.count - 1)
        return PresenceChange(self.members, joined, left, self.count, self.complete)


def cid_req_packet(caps: int = 0, rx_limit: int = 0) -> bytes:
    """``[CID_REQ]``, or ``[CID_REQ][rxLimit u32 LE][caps u32 LE]`` when asking for capabilities.

    ``rx_limit`` 0 is no receive limit. An older server reads the first five bytes only."""
    if not caps:
        return bytes([IOMsg.CID_REQ])
    return bytes([IOMsg.CID_REQ]) + rx_limit.to_bytes(4, "little") + int(caps).to_bytes(4, "little")


def server_caps(packet: bytes) -> int | None:
    """The capability bits of a SERVER_CAPS packet (u32 LE after the type). None if truncated."""
    return int.from_bytes(packet[1:5], "little") if len(packet) >= 5 else None


def rx_skipped_size(packet: bytes) -> int | None:
    """The size of an RX_SKIPPED packet (u32 LE after the type). None if truncated."""
    return int.from_bytes(packet[1:5], "little") if len(packet) >= 5 else None


def signal_req_packet(mid: int, signal: bytes) -> bytes:
    """``[SIGNAL_REQ][mid u16 LE]`` and the SIGNAL packet ``signal`` without its type byte."""
    return bytes([IOMsg.SIGNAL_REQ]) + mid.to_bytes(2, "little") + signal[1:]


def signal_res(packet: bytes) -> tuple[int, int, int] | None:
    """``(mid, code, count)`` of a SIGNAL_RES packet ``[type][mid u16 LE][code][count u16 LE]``. None if truncated."""
    if len(packet) < 6:
        return None
    return packet[1] | packet[2] << 8, packet[3], packet[4] | packet[5] << 8


def decode_signal_from(packet: bytes) -> Signal | None:
    """Decodes SIGNAL_FROM ``[type][fromLen][from]`` + the rest of a SIGNAL; the sender is ``Signal.from_cid``.
    None if truncated."""
    if len(packet) < 2 or len(packet) < 2 + packet[1]:
        return None
    from_len = packet[1]
    signal = decode_signal(packet[1 + from_len:])  # the byte before tagLen stands in for the type
    if signal is not None:
        signal.from_cid = bytes(packet[2:2 + from_len]).decode()
    return signal


# The sender of the direct signal being handled, per client: (client, cid). A context variable, so a
# coroutine handler (a task, which copies the context it was made in) keeps it across its awaits.
_FROM: contextvars.ContextVar = contextvars.ContextVar("iosignal_from", default=None)


def reconnect_delay(attempt: int, rnd: float, base: float = RECONNECT_BASE) -> float:
    """Wait before automatic attempt ``attempt`` (0: the first after a close); ``rnd`` in [0, 1)."""
    if attempt <= 0:
        return rnd * RECONNECT_JITTER
    return min(RECONNECT_MAX, base * 2 ** min(attempt - 1, 16)) * (0.8 + rnd * 0.4)


def _json_or_text(data: bytes) -> Any:
    text = data.decode(errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


class IOSignal:
    """IOSignal client. ``open()`` needs a running event loop.

    Events (:meth:`on_event`): ``state(State)``, ``ready(cid)``, ``message(Signal)`` for channel and
    CID-subscription signals, ``direct(Signal)`` for signals to this CID, ``server_signal(value)``,
    ``iam(value)``, ``pong()``, ``over_size()``, ``rx_skipped(size)`` (the server did not send a message of
    ``size`` bytes: over this client's receive limit; needs the RX_SKIP_NOTICE capability), ``error(Exception)``.
    """

    def __init__(self, url: str | None = None, *, connect: Connector | None = None):
        self.url = url or ""
        #: Address of the current or last connection: ``url``, or where a server redirected this client.
        self.connected_url = self.url
        #: Server-assigned client ID; empty until READY.
        self.cid = ""
        self.state = State.CLOSED
        #: ID given to :meth:`auth`, or None for an anonymous connection.
        self.auth_id: str | None = None
        #: Quota level from a server before iosignal 9.0; used while no ``max_message_bytes`` came.
        self.quota_level = 3
        #: Largest message this connection may send (iosignal 9.0+ QUOTA); None until told or unlimited.
        self.max_message_bytes: int | None = None
        self._quota_told = False
        #: Capabilities asked of the server in CID_REQ (:class:`Caps` bits). Set before the connection opens
        #: to ask for fewer; 0 sends the one-byte CID_REQ of older clients.
        self.want_caps: int = Caps.SIGNAL_RESULT | Caps.SENDER | Caps.RX_SKIP_NOTICE | Caps.RESUME
        #: True when this connection took back the anonymous CID of the one before it (Caps.RESUME): ``cid``
        #: is unchanged and those who subscribed to its tags still receive them. Set before ``ready``.
        self.resumed = False
        self._resume: tuple[bytes, str] | None = None  # (id 6 bytes, key) of this anonymous CID, memory only
        self._resume_login = False  # _boho is the resume login of this connection, not a login of the app
        self._resume_ok = False
        #: Capabilities agreed with the server on this connection (:class:`Caps` bits); 0 with an older
        #: server and while not connected. See :meth:`can`.
        self.caps = 0
        #: Reconnect while closed. :meth:`stop` clears it; :meth:`open` does not restore it, as in JS.
        self.auto_reconnect = True
        self.tx = 0
        self.rx = 0

        # Periods in seconds; tests shorten them.
        self.check_period = CONNECTION_CHECKER_PERIOD
        self.ping_period = CLIENT_PING_PERIOD
        self.pong_timeout = PONG_TIMEOUT
        self.active_ping_period = ACTIVE_PING_PERIOD
        self.pong_busy_timeout = PONG_BUSY_TIMEOUT
        self.send_stall_timeout = SEND_STALL_TIMEOUT
        self.hello_timeout = SERVER_HELLO_TIMEOUT
        self.reconnect_base = RECONNECT_BASE
        self.call_timeout = PROMISE_TIMEOUT

        self._connect_fn: Connector = connect or default_transport
        self._boho: Boho | None = None
        self._tls = False
        self._challenge: bytes | None = None
        self._channels: dict[str, None] = {}  # ordered set
        self._handlers: dict[str, list[Callable]] = {}
        self._presence_tags: dict[str, int] = {}  # '<channel>$who' -> presence() calls not stopped
        self._presence_keep: dict[str, bool] = {}  # tags the program had subscribed before presence()
        self._listeners: dict[str, list[Callable]] = {name: [] for name in EVENTS}
        self._state_waiters: list[tuple[frozenset[State], asyncio.Future]] = []
        self._pending: dict[int, asyncio.Future] = {}
        self._deliveries: dict[int, asyncio.Future] = {}  # deliver() futures; message IDs shared with _pending
        self._mid = 0
        self._tasks: set[asyncio.Task] = set()

        self._gen = 0  # increases with every socket; stale socket tasks compare against it
        self._socket_task: asyncio.Task | None = None
        self._queue: asyncio.Queue[bytes] | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._reconnect_attempts = 0
        self._next_connect_at = 0.0
        self._last_rx = time.monotonic()
        self._ping_sent_at = 0.0
        self._pings_out = 0  # PINGs sent on this socket that no PONG has answered yet
        self._pong_at = time.monotonic()  # last PONG, or the opening of the connection
        self._sent_since_ack = False  # something besides PING/PONG went out since then
        self._queued = 0  # packets handed to the writer task on this socket, and those it finished
        self._written = 0
        self._write_moved_at = time.monotonic()  # when _written last changed, or nothing waited
        self._ping_server_waiting = False
        self._send_error = ""  # why the last send was refused: "over size" or "not connected"
        self._hello_pending_since = 0.0
        self._closed_for_good = False

    # ---- properties

    @property
    def is_authorized(self) -> bool:
        return self._boho is not None and self._boho.is_authorized

    @property
    def is_encrypted(self) -> bool:
        """True when packets go as ENC: logged in over ``ws://``."""
        return self.is_authorized and not self._tls

    @property
    def signal_size_limit(self) -> int:
        if self._quota_told:
            return self.max_message_bytes if self.max_message_bytes is not None else 2 ** 63
        return signal_size(self.quota_level)

    @property
    def subscriptions(self) -> list[str]:
        return list(self._channels)

    @property
    def from_cid(self) -> str | None:
        """The CID that sent the direct signal (``@topic``) now being handled, when the server tells it (the
        SENDER capability); None otherwise and outside a handler.

        Valid inside tag handlers and ``direct`` event handlers of a direct signal: in a plain function while
        it runs, and in a coroutine handler for its whole life, awaits included (also in tasks it starts).
        Code that gets the signal another way (a queue, another thread, a callback scheduled for later) reads
        ``Signal.from_cid`` instead, which stays with the signal.
        """
        current = _FROM.get()
        return current[1] if current is not None and current[0] is self else None

    def can(self, name: str | int) -> bool:
        """True when the server agreed to a capability on this connection: a :class:`Caps` name
        (``"SIGNAL_RESULT"``, ``"SENDER"``, ``"RX_SKIP_NOTICE"``, ``"RESUME"``) or member. False for unknown names."""
        if isinstance(name, str):
            bit = Caps.__members__.get(name)
            return bit is not None and bool(self.caps & bit)
        return bool(name) and self.caps & name == name

    # ---- lifecycle

    def open(self, url: str | None = None) -> IOSignal:
        """Opens the connection now, replacing any current socket. Reconnect spacing starts over."""
        if self._closed_for_good:
            raise RuntimeError("IOSignal is closed")
        if url:
            self.url = url
        if not self.url:
            raise ValueError("no url")
        self._detach()
        self._reconnect_attempts = 0
        self._next_connect_at = 0.0
        self._connect(self.url)
        if self._keepalive_task is None:
            self._keepalive_task = self._own_task(self._keepalive_loop())
        return self

    def close(self) -> None:
        """Closes the current socket. With ``auto_reconnect``, the client reconnects later."""
        if self._socket_task is not None:
            self._schedule_reconnect()
        self._detach()
        if self.state != State.STOP:
            self._set_state(State.CLOSED)

    def stop(self) -> None:
        """Disables auto-reconnect and closes. ``open()`` can start it again."""
        self.auto_reconnect = False
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        self._detach()
        self._set_state(State.STOP)

    async def aclose(self) -> None:
        """Stops and waits for the socket and handler tasks to end. The instance is unusable afterward."""
        task = self._socket_task
        self.stop()
        self._closed_for_good = True
        pending = [t for t in (task, *self._tasks) if t is not None and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def __aenter__(self) -> IOSignal:
        if self.state in (State.CLOSED, State.STOP) and self.url:
            self.open()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def wait_for(self, *states: State, timeout: float | None = None) -> State:
        """Waits until the state is one of ``states`` (now or later) and returns it."""
        if self.state in states:
            return self.state
        fut = asyncio.get_running_loop().create_future()
        entry = (frozenset(states), fut)
        self._state_waiters.append(entry)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            # Python 3.10: asyncio.TimeoutError is not the builtin TimeoutError the docs promise.
            raise TimeoutError(f"state not reached in {timeout:g} s") from None
        finally:
            if entry in self._state_waiters:
                self._state_waiters.remove(entry)

    async def ready(self, timeout: float | None = 10.0) -> str:
        """Waits for READY and returns the CID. Raises AuthError on AUTH_FAIL/AUTH_CLEAR, TimeoutError on timeout."""
        state = await self.wait_for(State.READY, State.AUTH_FAIL, State.AUTH_CLEAR, timeout=timeout)
        if state != State.READY:
            raise AuthError(f"login refused ({state.name})")
        return self.cid

    # ---- login

    def auth(self, id_: str, key: str | None = None) -> IOSignal:
        """Logs in on every following connection: ``auth('id', 'key')`` or ``auth('id.key')``.

        The server makes the ID the CID. IDs longer than 8 UTF-8 bytes are cut to 8, as in Boho.
        Call before :meth:`open`, or use :meth:`login` on an open socket.
        """
        if key == "":
            key = None
        if not isinstance(id_, str) or not id_:
            raise ValueError("auth('id', 'key') or auth('id.key')")
        boho = Boho()
        if key is None:
            if not boho.set_id_key(id_) or id_.startswith(".") or id_.endswith("."):
                raise ValueError("auth('id', 'key') or auth('id.key')")
            login_id = id_.split(".", 1)[0]
        else:
            boho.set_id8(id_)
            boho.set_key(key)
            login_id = id_
        if len(login_id.encode()) > LOGIN_ID_BYTES:
            self._emit("error", ValueError(f"login ID {login_id!r} is longer than 8 bytes and is cut to them"))
        self._boho = boho
        self.auth_id = login_id
        self._resume = None  # a login has its own CID
        self._resume_login = False
        return self

    def login(self, id_: str, key: str | None = None) -> IOSignal:
        """:meth:`auth`, then logs in on the current socket with its challenge."""
        if self._resume_login:
            # The resume used this connection's login challenge: log in on a new connection.
            self._resume = None
            self._resume_login = self._resume_ok = False
            self.auth(id_, key)
            if self._socket_task is not None:
                self._redirect(self.url)
            return self
        self.auth(id_, key)
        if self._challenge is not None:
            packet = self._boho.auth_req(self._challenge)
            if packet is not None and self._send_raw(packet):
                self._set_state(State.AUTH_REQ)
        return self

    def clear_auth(self) -> None:
        """Connects anonymously from the next connection on."""
        self._boho = None
        self.auth_id = None
        self._resume_login = self._resume_ok = False

    # ---- receiving

    def on_event(self, name: str, handler: Callable) -> Callable:
        if name not in self._listeners:
            raise ValueError(f"unknown event {name!r}; one of {', '.join(EVENTS)}")
        self._listeners[name].append(handler)
        return handler

    def off_event(self, name: str, handler: Callable) -> None:
        if handler in self._listeners.get(name, []):
            self._listeners[name].remove(handler)

    def on(self, tag: str, handler: Callable[[Signal], Any]) -> Callable:
        """Registers a handler for an exact tag without subscribing. ``@`` receives every direct signal."""
        encode_tag(tag, allow_empty=False)
        self._handlers.setdefault(tag, []).append(handler)
        return handler

    def off(self, tag: str, handler: Callable | None = None) -> None:
        """Removes one handler, or all handlers of ``tag``."""
        handlers = self._handlers.get(tag)
        if not handlers:
            return
        if handler is None:
            handlers.clear()
        elif handler in handlers:
            handlers.remove(handler)
        if not handlers:
            del self._handlers[tag]

    def listen(self, tag: str, handler: Callable[[Signal], Any]) -> Callable:
        """:meth:`on` plus :meth:`subscribe` for channel and CID-subscription tags."""
        if not tag.startswith("@"):
            encode_subscription_tags(tag)
        self.on(tag, handler)
        if not tag.startswith("@"):
            self.subscribe(tag)
        return handler

    def presence(self, channel: str, handler: Callable[[PresenceChange], Any] | None = None) -> Presence:
        """Who is on a channel, JS ``presence(channel, handler)``: follows ``<channel>$who`` (a server with
        presence, the default from iosignal 10.16.0) and keeps the CIDs subscribed to the channel. It does not
        subscribe to the channel itself.

        Returns a :class:`Presence` (``members``, ``count``, ``complete``, ``stop()``). The handler is called
        on every change with a :class:`PresenceChange` ``(members, joined, left, count, complete)``: ``joined``
        and ``left`` are the CIDs of this change (both empty for a list; a long list comes in several calls).
        ``complete`` is False until a list came and when the server only tells the number (``count``; more
        members than its maxList). A reconnect brings the list again. ``stop()`` removes the handler and the
        subscription (kept when the program had subscribed to the tag itself or another presence uses it).

            room = io.presence("room", lambda c: print(c.joined, c.left, c.count))
        """
        if not isinstance(channel, str) or not channel or "@" in channel:
            raise ValueError("presence: a channel name")
        if handler is not None and not callable(handler):
            raise TypeError("handler is not callable")
        tag = channel + "$who"
        state = Presence(channel)
        keep = tag in self._channels and tag not in self._presence_tags  # the program's own subscription stays

        def on_who(signal: Signal) -> None:
            change = state._apply(signal.text if signal.type == PayloadType.TEXT else None)
            if change is not None and handler is not None:
                self._call(handler, (change,))

        def stop() -> None:
            state.stop = lambda: None
            self.off(tag, on_who)
            self._presence_tags[tag] -= 1
            if not self._presence_tags[tag]:
                del self._presence_tags[tag]
                if not self._presence_keep.pop(tag, False) and tag not in self._handlers:
                    self.unsubscribe(tag)

        self.listen(tag, on_who)
        self._presence_tags[tag] = self._presence_tags.get(tag, 0) + 1
        if keep:
            self._presence_keep[tag] = True
        state.stop = stop
        return state

    def subscribe(self, tags: str) -> bool:
        """Subscribes to exact tags (comma separated, no spaces). Remembered for reconnects."""
        encoded = encode_subscription_tags(tags)
        if not encoded:
            raise ValueError("subscription tag is empty")
        for t in tags.split(","):
            self._channels[t] = None
        if self.state == State.READY:
            return self._send_enc(tagged(IOMsg.SUBSCRIBE, encoded))
        return False

    def unsubscribe(self, tags: str) -> bool:
        encoded = encode_subscription_tags(tags)
        if not encoded:
            raise ValueError("use unsubscribe_all() to remove every subscription")
        for t in tags.split(","):
            self._channels.pop(t, None)
        return self._send_enc(tagged(IOMsg.UNSUBSCRIBE, encoded))

    def unsubscribe_all(self) -> bool:
        self._channels.clear()
        return self._send_enc(tagged(IOMsg.UNSUBSCRIBE, b""))

    # ---- sending

    def signal(self, tag: str, *values: Any) -> bool:
        """Sends a signal; the payload type follows JS ``signal(tag, ...args)``.

        none: EMPTY; str/int/float: TEXT; bytes: BINARY; dict/list/None: OBJECT; several: MBA if any is
        bytes, else MJSON. Returns False when it could not be queued (not connected, or over size).
        """
        if tag.startswith("@") and self.cid:
            encode_tag(self.cid + tag)  # the server prefixes the sender CID; that tag must still fit
        return self._send_enc(signal_packet(tag, *encode_payload(*values)))

    def iam(self, nick: str | None = None) -> bool:
        """Requests connection info (event ``iam``). A nick of 1~28 bytes renames this connection."""
        return self._send_enc(bytes([IOMsg.IAM]) + (nick.encode() if nick else b""))

    def ping(self) -> bool:
        sent = self._send_raw(bytes([IOMsg.PING]))
        if sent:
            self._pings_out += 1
            if not self._ping_sent_at:
                self._ping_sent_at = time.monotonic()
        return sent

    async def ping_server(self, timeout: float = 3.0) -> float:
        """Measures the round trip to the server: sends a PING and returns the milliseconds until its PONG
        (JS ``pingServer({timeoutMs})``, with the timeout in seconds). One measurement at a time.

        Raises PingError with ``code`` NOT_READY (the connection is not ready), BUSY (already measuring),
        TIMEOUT (no PONG in ``timeout`` seconds), CONNECTION_CLOSED (closed before the PONG) or
        INVALID_ARGUMENT (``timeout`` outside 0.001~60).
        """
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0.001 <= timeout <= 60:
            raise PingError("INVALID_ARGUMENT", "timeout must be a number of seconds from 0.001 to 60")
        if self.state != State.READY:
            raise PingError("NOT_READY", "the server connection is not ready")
        if self._ping_server_waiting:
            raise PingError("BUSY", "already waiting for a pong")
        self._ping_server_waiting = True
        fut = asyncio.get_running_loop().create_future()
        earlier = self._pings_out  # PONGs for PINGs already on the way (keepalive) come first

        def on_pong() -> None:
            nonlocal earlier
            if earlier > 0:
                earlier -= 1
            elif not fut.done():
                fut.set_result(None)

        def on_state(state: State) -> None:
            if state != State.READY and not fut.done():
                fut.set_exception(PingError("CONNECTION_CLOSED", "the connection closed before the pong"))

        self.on_event("pong", on_pong)
        self.on_event("state", on_state)
        started = time.perf_counter()
        try:
            if not self.ping():
                raise PingError("CONNECTION_CLOSED", "the ping could not be sent")
            await asyncio.wait_for(asyncio.shield(fut), timeout)
            return (time.perf_counter() - started) * 1000.0
        except asyncio.TimeoutError:
            raise PingError("TIMEOUT", f"no pong in {timeout:g} s") from None
        finally:
            self.off_event("pong", on_pong)
            self.off_event("state", on_state)
            self._ping_server_waiting = False
            if not fut.done():
                fut.cancel()

    async def call(self, target: str, topic: str, *args: Any, timeout: float | None = None) -> RpcResponse:
        """Remote service call (CALL / RESPONSE_MBP), JS ``call(target, topic, ...args)``.

        Raises RpcError for a failure status, a timeout, a closed connection, or a call that cannot be sent.
        """
        if not target or not topic:
            raise ValueError("call needs a target and a topic")
        arg_fields = mbp.args(args)
        self._mid = (self._mid + 1) & 0xFFFF
        mid = self._mid
        old = self._pending.pop(mid, None)
        if old is not None and not old.done():
            old.set_exception(RpcError("message ID reused"))
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        packet = mbp.pack(mbp.u8("#MsgType", IOMsg.CALL), mbp.u16("mid", mid), mbp.string("target", target),
                          mbp.string("topic", topic), arg_fields)
        if not self._send_enc(packet):
            self._pending.pop(mid, None)
            raise RpcError(self._send_error or "not connected")
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout if timeout is not None else self.call_timeout)
        except asyncio.TimeoutError:
            raise RpcError("timeout") from None
        finally:
            if self._pending.get(mid) is fut:
                del self._pending[mid]

    async def deliver(self, tag: str, *values: Any, timeout: float | None = None) -> int:
        """:meth:`signal` with the server's answer (SIGNAL_REQ / SIGNAL_RES), JS ``deliver(tag, ...args)``.

        Returns the number of connections the message was handed to: 1 for a direct ``cid@topic`` message,
        the subscribers reached for a channel. That the server handed it over does not mean a device acted on it.

        Raises DeliverError with ``code`` NO_TARGET (no such CID online), NO_SUBSCRIBER, TOO_BIG, RATE_LIMITED,
        DENIED, BAD_TAG, TIMEOUT (no answer in ``timeout`` seconds, default ``call_timeout``),
        CONNECTION_CLOSED (not ready, or closed before the answer) or UNSUPPORTED (the server did not agree
        to the SIGNAL_RESULT capability: see :meth:`can`). ValueError for a tag that does not fit.
        """
        if tag.startswith("@") and self.cid:
            encode_tag(self.cid + tag)
        packet = signal_packet(tag, *encode_payload(*values))
        if self.state != State.READY:
            raise DeliverError("CONNECTION_CLOSED", "not connected")
        if not self.can(Caps.SIGNAL_RESULT):
            raise DeliverError("UNSUPPORTED", "the server does not answer SIGNAL_REQ")
        self._mid = (self._mid + 1) & 0xFFFF
        mid = self._mid
        old = self._deliveries.pop(mid, None)
        if old is not None and not old.done():
            old.set_exception(DeliverError("TIMEOUT", "message ID reused"))
        fut = asyncio.get_running_loop().create_future()
        self._deliveries[mid] = fut
        if not self._send_enc(signal_req_packet(mid, packet)):
            self._deliveries.pop(mid, None)
            if self._send_error == "over size":
                raise DeliverError("TOO_BIG", "not sent: over this connection's max_message_bytes")
            raise DeliverError("CONNECTION_CLOSED", "not connected")
        wait = timeout if timeout is not None else self.call_timeout
        try:
            return await asyncio.wait_for(asyncio.shield(fut), wait)
        except asyncio.TimeoutError:
            raise DeliverError("TIMEOUT", f"no answer in {wait:g} s") from None
        finally:
            if self._deliveries.get(mid) is fut:
                del self._deliveries[mid]
            if fut.done() and not fut.cancelled():
                fut.exception()  # read, so a failure nobody awaited (cancelled caller) is not logged

    def signal_e2e(self, tag: str, data: bytes | str, key: str | bytes) -> bool:
        """Sends ``data`` sealed with an E2E key the server never sees (JS ``signal_e2e``): only a receiver with
        the key opens it, with :meth:`decrypt_e2e`. An anonymous connection sends it too, once ready (as in JS):
        the data is sealed, but without TLS the tag is readable. False when it could not be queued."""
        if not self.is_authorized and self.state != State.READY:
            return False  # still logging in: the tag would go out in plain text
        tag_bytes = encode_tag(tag)
        if tag.startswith("@") and self.cid:
            encode_tag(self.cid + tag)
        secret = (self._boho or Boho()).encrypt_e2e(data.encode() if isinstance(data, str) else bytes(data), key)
        header = bytes([IOMsg.SIGNAL_E2E, len(tag_bytes)]) + tag_bytes + bytes([PayloadType.BINARY])
        if not self.is_encrypted:
            return self._send_raw(header + secret)
        enc = self._boho.encrypt_session(header, IOMsg.ENC_E2E)  # the header only: the payload is sealed already
        if enc is None:
            return False
        return self._send_raw(enc + secret)

    def decrypt_e2e(self, data: bytes, key: str | bytes) -> bytes | None:
        """The plain bytes of a received E2E signal (``Signal.e2e``), or None for another key or a forgery."""
        boho = self._boho or Boho()
        return boho.decrypt_e2e(data, key)

    def _send_enc(self, packet: bytes) -> bool:
        """Encrypts signals, subscriptions, IAM and calls on a logged-in ws:// session.

        A ws:// connection that logs in sends none of them before the login is done: they would go out
        in plain text (False, as when not connected).
        """
        if not self.is_encrypted:
            if self._boho is not None and not self._tls and self.state != State.READY:
                self._send_error = "not connected"
                return False
            return self._send_raw(packet)
        enc = self._boho.encrypt_session(packet)
        if enc is None:
            self._send_error = "not connected"
            return False
        return self._send_raw(enc)

    def _send_raw(self, packet: bytes) -> bool:
        if len(packet) > self.signal_size_limit:
            self._send_error = "over size"
            self._emit("over_size")
            return False
        if self.state not in _SENDABLE or self._queue is None:
            self._send_error = "not connected"
            return False
        self._queue.put_nowait(packet)
        self.tx += 1
        if not self._queued - self._written:
            self._write_moved_at = time.monotonic()  # the wait for this one starts now
        self._queued += 1
        if packet[0] != IOMsg.PING and packet[0] != IOMsg.PONG:
            self._sent_since_ack = True
        return True

    # ---- connection

    def _connect(self, target: str) -> None:
        self._gen += 1
        self.connected_url = target
        self._tls = target.lower().startswith("wss://")
        self._quota_told = False
        self.max_message_bytes = None
        self._set_state(State.CONNECTING)
        self._hello_pending_since = time.monotonic()
        self._queue = asyncio.Queue()
        self._socket_task = self._own_task(self._run_socket(self._gen, target, self._queue))

    @staticmethod
    def _own_task(coro: Awaitable) -> asyncio.Task:
        """A task of the client itself. open() may be called from a handler of a direct signal: the task
        must not inherit that handler's from_cid."""
        ctx = contextvars.copy_context()
        ctx.run(_FROM.set, None)
        return ctx.run(asyncio.get_running_loop().create_task, coro)

    async def _run_socket(self, gen: int, target: str, queue: asyncio.Queue) -> None:
        transport: Transport | None = None
        writer: asyncio.Task | None = None
        error: BaseException | None = None
        try:
            transport = await self._connect_fn(target)
            if gen != self._gen:
                return
            self._last_rx = self._pong_at = time.monotonic()
            self._ping_sent_at = 0.0
            self._pings_out = 0
            self._sent_since_ack = False
            self._set_state(State.OPEN)
            writer = asyncio.get_running_loop().create_task(self._write(transport, queue))
            while True:
                data = await transport.recv()
                if gen != self._gen:
                    return
                if isinstance(data, str):
                    continue
                self.rx += 1
                self._last_rx = time.monotonic()
                try:
                    self._on_data(data)
                except Exception as e:  # noqa: BLE001 - a bad packet must not stop the loop
                    self._emit("error", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            error = e
        finally:
            if writer is not None:
                writer.cancel()
            if transport is not None:
                try:
                    await asyncio.shield(transport.close())
                except Exception:  # noqa: BLE001
                    pass
            # A detached socket (close, stop, redirect, abandon) already moved the generation on.
            if gen == self._gen:
                self._dropped(error)

    async def _write(self, transport: Transport, queue: asyncio.Queue) -> None:
        try:
            while True:
                packet = await queue.get()
                await transport.send(packet)
                if queue is self._queue:
                    self._written += 1
                    self._write_moved_at = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - closing ends recv() in the socket task, which reports the drop
            await transport.close()

    def _reset_socket_state(self) -> None:
        self._socket_task = None
        self._queue = None
        self.cid = ""
        self.caps = 0
        self._challenge = None
        self._ping_sent_at = 0.0
        self._pings_out = 0
        self._queued = self._written = 0
        self._hello_pending_since = 0.0
        if self._boho is not None:
            self._boho.deauthorize()
        self._fail_pending("Connection closed")

    def _detach(self) -> None:
        task = self._socket_task
        if task is None:
            return
        self._gen += 1
        self._reset_socket_state()
        task.cancel()

    def _dropped(self, error: BaseException | None) -> None:
        self._gen += 1
        self._reset_socket_state()
        self._schedule_reconnect()
        if self.state != State.STOP:
            self._set_state(State.CLOSED)
        if error is not None:
            self._emit("error", error)

    def _abandon(self, reason: str) -> None:
        """Drops a connection the server is not answering on."""
        if self._socket_task is None:
            return
        self._emit("error", ConnectionError(reason))
        self._detach()
        self._schedule_reconnect()
        if self.state != State.STOP:
            self._set_state(State.CLOSED)

    def _schedule_reconnect(self) -> None:
        self._next_connect_at = time.monotonic() + reconnect_delay(
            self._reconnect_attempts, random.random(), self.reconnect_base)
        self._reconnect_attempts += 1

    def _fail_pending(self, reason: str) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(RpcError(reason))
        deliveries, self._deliveries = self._deliveries, {}
        for fut in deliveries.values():
            if not fut.done():
                fut.set_exception(DeliverError("CONNECTION_CLOSED", reason))

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self.check_period)
            try:
                self._keepalive()
            except Exception as e:  # noqa: BLE001
                self._emit("error", e)

    def _keepalive(self) -> None:
        now = time.monotonic()
        if self._socket_task is None:
            if self.auto_reconnect and self.state != State.STOP and now >= self._next_connect_at:
                self._connect(self.url)
            return
        if self._hello_pending_since and now - self._hello_pending_since > self.hello_timeout:
            self._abandon(f"no reply from the server in {self.hello_timeout:g} s")
            return
        if self._ping_sent_at:
            # No PONG: dead, or dead one way. With nothing coming in after pong_timeout; while messages keep
            # coming in the PONG may be behind them, so after pong_busy_timeout.
            waited = now - self._ping_sent_at
            quiet = now - self._last_rx > self.pong_timeout
            if waited > self.pong_timeout and (quiet or waited > self.pong_busy_timeout):
                self._abandon(f"no reply from the server in {self.pong_timeout:g} s; reconnecting" if quiet else
                              f"no PONG in {self.pong_busy_timeout:g} s although messages keep coming in; reconnecting")
                return
        # Sends waiting with none finished: the writer is blocked (the transport's buffer is full and does
        # not drain). Small messages fit the system's socket buffer and do not show here; the PING after
        # sending covers those.
        if self._queued > self._written and now - self._write_moved_at > self.send_stall_timeout:
            self._abandon(f"nothing went out in {self.send_stall_timeout:g} s; reconnecting")
            return
        # Quiet for ping_period (sending does not show the server is there), or sent something with no PONG
        # for active_ping_period (receiving does not show the server gets it).
        if not self._ping_sent_at and (now - self._last_rx > self.ping_period or
                                       (self._sent_since_ack and now - self._pong_at > self.active_ping_period)):
            self.ping()

    def _redirect(self, new_url: str) -> None:
        self._set_state(State.REDIRECTING)
        self._detach()
        self._schedule_reconnect()  # url stays: when this connection ends, ask our own server again
        self._connect(new_url)

    def _set_state(self, state: State) -> None:
        if self.state == state:
            return
        self.state = state
        for entry in list(self._state_waiters):
            states, fut = entry
            if state in states and not fut.done():
                fut.set_result(state)
        self._emit("state", state)

    # ---- incoming packets

    def _on_data(self, received: bytes) -> None:
        if not received:
            return
        buffer = received
        if received[0] == IOMsg.ENC:
            buffer = self._boho.decrypt_session(received) if self._boho else None
            if buffer is None:
                return  # dropped, as in JS
        elif received[0] == IOMsg.ENC_E2E:  # session-encrypted SIGNAL_E2E header, then the E2E payload
            header = self._boho.decrypt_session(received) if self._boho else None
            if header is None:
                return
            buffer = header + bytes(received[ENC_META + len(header):])
        if not buffer:
            return
        t = buffer[0]
        if t == IOMsg.SERVER_TIME_NONCE:
            self._hello_pending_since = 0.0
            self._challenge = bytes(buffer)
            self._set_state(State.SERVER_READY)
            if self._resume_login:  # left from the connection before
                self._boho = None
            self._resume_login = self._resume_ok = False
            if self._boho is None and self._resume is not None and int(self.want_caps) & Caps.RESUME:
                # Take the anonymous CID back: a login with the ID '?' | id | 0 and the key. The app sees
                # no login state; AUTH_FAIL just asks for a new CID.
                boho = Boho()
                boho.set_id8(b"?" + self._resume[0] + b"\x00")
                boho.set_key(self._resume[1])
                packet = boho.auth_req(buffer)
                if packet is not None and self._send_raw(packet):
                    self._boho = boho
                    self._resume_login = True
                else:
                    self._resume = None
                    self._send_cid_req()
            elif self._boho is None:
                self._send_cid_req()
            else:
                packet = self._boho.auth_req(buffer)  # CID_REQ follows AUTH_RES
                if packet is None:
                    self._set_state(State.AUTH_FAIL)
                    self._emit("error", ValueError("malformed SERVER_TIME_NONCE"))
                elif self._send_raw(packet):
                    self._set_state(State.AUTH_REQ)
        elif t == IOMsg.AUTH_RES and self._resume_login:
            if self._boho.verify_auth_res(buffer):
                self._resume_ok = True
                self._send_cid_req()
            else:  # not the server that gave the key: start over on a new connection
                self._resume = None
                self._boho = None
                self._resume_login = False
                self.close()
        elif t == IOMsg.AUTH_FAIL and self._resume_login:
            # The CID could not be taken back: forget it and go on as a new anonymous connection.
            self._resume = None
            self._boho = None
            self._resume_login = False
            self._send_cid_req()
        elif t == IOMsg.AUTH_RES:
            if self._boho is not None and self._boho.verify_auth_res(buffer):
                self._set_state(State.AUTH_RES)
                self._send_cid_req()
            else:
                self._set_state(State.AUTH_FAIL)
        elif t == IOMsg.AUTH_FAIL:
            if self._boho is not None:
                self._boho.deauthorize()
            self._set_state(State.AUTH_FAIL)
        elif t == IOMsg.CID_RES:
            self.cid = buffer[1:].decode()
            self.resumed = self._resume_ok
            self._reconnect_attempts = 0
            self._set_state(State.READY)  # before re-subscribing, as the JS client does
            for batch in subscription_batches(self._channels):
                self._send_enc(tagged(IOMsg.SUBSCRIBE, encode_tag(batch)))
            self._emit("ready", self.cid)
        elif t == IOMsg.SIGNAL or t == IOMsg.SIGNAL_E2E:
            signal = decode_signal(buffer)
            if signal is not None:
                signal.e2e = t == IOMsg.SIGNAL_E2E
                self._dispatch(signal)
        elif t == IOMsg.SIGNAL_FROM:
            signal = decode_signal_from(buffer)
            if signal is not None:
                self._dispatch(signal)
        elif t == IOMsg.SIGNAL_RES:
            res = signal_res(buffer)
            if res is not None:
                self._on_signal_res(*res)
        elif t == IOMsg.SERVER_CAPS:
            caps = server_caps(buffer)
            if caps is not None:
                self.caps = caps & int(self.want_caps)
        elif t == IOMsg.CID_KEY:
            if len(buffer) == 29 and self.auth_id is None:
                self._resume = (bytes(buffer[1:7]), bytes(buffer[7:]).decode("ascii", "replace"))
        elif t == IOMsg.RX_SKIPPED:
            # A message of this size was not sent to us: larger than the receive limit we gave.
            size = rx_skipped_size(buffer)
            if size is not None:
                self._emit("rx_skipped", size)
        elif t == IOMsg.PING:
            self._send_raw(bytes([IOMsg.PONG]))
        elif t == IOMsg.PONG:
            if self._pings_out > 0:
                self._pings_out -= 1
            # Only a PONG answers a PING (see ACTIVE_PING_PERIOD).
            self._ping_sent_at = 0.0
            self._pong_at = time.monotonic()
            self._sent_since_ack = False
            self._emit("pong")
        elif t == IOMsg.QUOTA_LEVEL:
            if len(buffer) > 1:
                self.quota_level = buffer[1]
        elif t == IOMsg.QUOTA:
            if len(buffer) >= 5:
                self.max_message_bytes = max_message_bytes(buffer)
                self._quota_told = True
        elif t == IOMsg.IAM_RES:
            self._emit("iam", _json_or_text(buffer[1:]))
        elif t == IOMsg.SERVER_SIGNAL:
            self._emit("server_signal", _json_or_text(buffer[1:]))
        elif t == IOMsg.OVER_SIZE:
            self._emit("over_size")
        elif t == IOMsg.RESPONSE_MBP:
            self._on_response(buffer)
        elif t == IOMsg.AUTH_CLEAR:
            # Duplicate login (keepNew), or a members-only server refusing an anonymous connection.
            self.clear_auth()
            self._set_state(State.AUTH_CLEAR)
            self.stop()
        elif t == IOMsg.SERVER_REDIRECT:
            if len(buffer) == 7:  # IPv4 and port: a TCP (cong://) server
                self._redirect("cong://%d.%d.%d.%d:%d" % (buffer[1], buffer[2], buffer[3], buffer[4],
                                                          (buffer[5] << 8) | buffer[6]))
            else:
                self._redirect(buffer[1:].decode())

    def _send_cid_req(self) -> None:
        self.caps = 0  # of one connection: agreed again by the SERVER_CAPS that follows, if any
        self._send_raw(cid_req_packet(int(self.want_caps)))

    def _on_signal_res(self, mid: int, code: int, count: int) -> None:
        """SIGNAL_RES: settles the deliver() of that message ID."""
        fut = self._deliveries.pop(mid, None)
        if fut is None or fut.done():
            return
        if code == SignalCode.OK:
            fut.set_result(count)
            return
        try:
            name = SignalCode(code).name
        except ValueError:  # a code from a newer server
            name = "ERROR"
        fut.set_exception(DeliverError(name))

    def _on_response(self, buffer: bytes) -> None:
        res = mbp.unpack(buffer)
        if res is None or not isinstance(res.get("mid"), int):
            return
        mid = res["mid"]
        status = res.get("status", 255)
        fut = self._pending.pop(mid, None)
        if fut is None or fut.done():
            return
        response = RpcResponse(mid, status if isinstance(status, int) else 255, res.get("body"), dict(res.fields))
        if response.ok:
            fut.set_result(response)
        else:
            fut.set_exception(RpcError(f"rpc failed: status {response.status}", response))

    def _dispatch(self, signal: Signal) -> None:
        """Same order as JS: direct signals go to ``@`` and their tag, others to the tag; then the event."""
        if signal.is_direct:
            # from_cid is the sender while these handlers run (and in the tasks of coroutine handlers).
            token = _FROM.set((self, signal.from_cid))
            try:
                self._invoke("@", signal)
                if signal.tag != "@":
                    self._invoke(signal.tag, signal)
                self._emit("direct", signal)
            finally:
                _FROM.reset(token)
        else:
            self._invoke(signal.tag, signal)
            self._emit("message", signal)

    def _invoke(self, tag: str, signal: Signal) -> None:
        for handler in list(self._handlers.get(tag, ())):
            self._call(handler, (signal,))

    def _emit(self, name: str, *args: Any) -> None:
        handlers = self._listeners[name]
        if name == "error" and not handlers:
            log.warning("iosignal error: %r", args[0] if args else None)
            return
        for handler in list(handlers):
            self._call(handler, args, report=name != "error")

    def _call(self, handler: Callable, args: tuple, report: bool = True) -> None:
        try:
            result = handler(*args)
            if inspect.isawaitable(result):
                task = asyncio.ensure_future(result)
                self._tasks.add(task)
                task.add_done_callback(self._task_done)
        except Exception as e:  # noqa: BLE001
            if report:
                self._emit("error", e)
            else:
                log.exception("iosignal error handler raised")

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._emit("error", task.exception())
