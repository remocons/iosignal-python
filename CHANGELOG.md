# Changelog

## 0.4.0 (2026-12-29)

- **Security, boards: a board without a REPL key now has an open remote REPL. Before, no key meant off.** Anyone who
  finds the board (a search on the same network, or its CID) can read and change its files and run code on it, and read
  the Wi-Fi password and device key stored on it. **Before you update a board that has no key**, put one on it
  (`tools/mpy_repl_key.py` or the USB setup page), or add `"repl": false` to `/iosignal.json` to keep the remote REPL
  off. Boards with a key are not affected. The board prints a line at start when it is open.
- `iosignal-repl --open` opens a board without a REPL key.
- A REPL key of hex digits only that is odd or shorter than 32 digits is an error now; it was taken as a passphrase.
- Boards take the time from the IOSignal server instead of NTP, and follow it while connected.
- Boards turn off their own Wi-Fi access point at start (`"ap": true` in `/iosignal.json` keeps it).
- Devices and boards: a command the device does not know leaves the state unchanged (before, it was kept as `last`),
  and each command is answered with one `$state`, also when `on_command` calls `set()`.
- Boards: `board.unsubscribe(tag, fn)`; `board.subscribe` also passes JSON values, as text. A board that is not a
  device answers commands and `?` with `$state`.
- Boards: after a short connection the pause before the next try keeps growing; it starts over after 30 s online.

## 0.3.2 (2026-12-26)

- `signal_e2e()` also sends from an anonymous connection, once it is ready (it returned False before). The data is
  sealed as before; without TLS the tag is readable on the network.
- Boards: the package is the same as 0.3.1.

## 0.3.1 (2026-12-08)

- Boards: `mip` installs precompiled `.mpy` files (`mpy/`). With the sources of 0.3.0 an ESP32-C3 had no memory left
  for Wi-Fi after compiling them (`WiFi Out of Memory`) and never came online.
- A board that got an earlier version with `mip` has `.py` files, which MicroPython takes before `.mpy` files: delete
  the files in `/lib/iosignal` before installing again. Boards set up over USB (web page, `mpy_board_setup.py`) were
  not affected.

## 0.3.0 (2026-12-08)

- Device rules: momentary events on `<cid>@event` (`press=b1;n=17`). `iosignal.devices`: `parse_event`,
  `format_event`, `Event`, `Ui.has_event` (`e=1` in `$ui`), `format_ui(event=True)`, and
  `Device(..., events=True)` with `device.event(name, value)`, which numbers each event 0..255.
- Boards: the same events. `board.device(..., events=True)` puts `e=1` into `$ui`, and `device.event("press", "b1")`
  sends `press=b1;n=<0..255>` on `<cid>@event` (False when not online or the name or value breaks the rule).
  `iosignal.mdevice.format_event`, `format_ui(event=True)`.
- Devices and boards: `on`, `off` and `toggle` also work on a device without an `on` key that has exactly one
  channel key (`r1` of a relay1.1). With two or more channels they change nothing.
- Examples for events: `event_button.py`, `event_listen.py`, `board_event_button.py`.
- `iosignal.devices.deliver_command(io, device, cmd)` (`io.deliver_command()` on the blocking client): a command
  with the server's answer, as the apps do it. True: handed to the device; False: no such CID online, known at
  once instead of after waiting for a `$state`; None: nothing to tell (a server without `SIGNAL_RESULT`, where
  the command goes as a plain signal, or a group). Other failures raise `DeliverError`.
- `IOSignal.presence(channel, handler)` (asyncio and `iosignal.sync`): who is on a channel, from the server's
  `<channel>$who` (iosignal 10.16.0 or later). Returns a `Presence` (`members`, `count`, `complete`, `stop()`);
  the handler gets a `PresenceChange` (`members`, `joined`, `left`, `count`, `complete`). The same as the JS
  client's `presence()`.
- `IOSignal` (asyncio and `iosignal.sync`): capabilities. The client asks the server for `want_caps` when it
  connects (`Caps.SIGNAL_RESULT | Caps.SENDER | Caps.RX_SKIP_NOTICE`); `caps` and `can(name)` tell what was
  agreed. An older server agrees to none and everything else works as before; `want_caps = 0` sends the CID
  request of older clients.
  - `await io.deliver(tag, *values)`: `signal()` with the server's answer, the number of connections reached.
    `DeliverError.code`: `NO_TARGET`, `NO_SUBSCRIBER`, `TOO_BIG`, `RATE_LIMITED`, `DENIED`, `BAD_TAG`, `TIMEOUT`,
    `CONNECTION_CLOSED`, `UNSUPPORTED`.
  - `Signal.from_cid` and, inside the handlers of a direct signal, `io.from_cid`: the sender's CID.
  - Event `rx_skipped(size)`: a message larger than this connection's receive limit was not sent.
  The same as the JS client's `deliver()`, `io.from` and `rx_skipped`. Boards (`mclient`, `replpoll`) are unchanged.
- `IOSignal`: resume. A server with address CIDs and resume gives an anonymous client a key for its CID
  (`Caps.RESUME`, asked by default, kept in memory). After a reconnect `io.cid` is the same and `io.resumed` is
  True, so those who subscribed to its tags still receive them. A refusal (the server restarted, another
  address, too late) is not an error: the client gets a new CID. `login()` on a resumed connection logs in on a
  new connection. `want_caps` is now 15; other servers behave as before. Boards are unchanged.
- Channel keys (what `all=0|1` changes) go by name: `r` or `s` and one or two digits (`r1`, `s12`). Other keys that
  hold 0 or 1 (`b1`, `h1`, `led1`) are no longer changed by `all`. `iosignal.devices.is_channel_key`.
- Boards: after a refused login the pause before the next try grows to 30 s, also behind a redirect (before, a board
  with a wrong device key connected again several times a second). The same in `mclient.Client`.
- Boards: what the board sends in bulk (file reads, REPL output) is paced to fit a server's limit for one connection
  (`"bulk_rate"`, default 12288 bytes/s after the first 8 kB, and `"msg_rate"`, default 8 frames/s, in
  `/iosignal.json`). `iosignal-repl` sends files over 10 kB at 16 kB/s, and a file read has no total time limit any
  more: it stops after 15 s without a piece.
- ESP8266: the link runs on MicroPython 1.29 with the package in the firmware (the USB setup page installs it). The
  board runs at 160 MHz (`"cpu_mhz"`), tells the controller its frame size, and survives a fragmented heap.
- Boards: `"plain": true` in `/iosignal.json` sends and receives frames plain after an encrypted login (for boards
  that encrypt slowly; signals can then be read on the way, REPL frames stay sealed).
- New REPL keys are 25 symbols without dashes. Keys with dashes still work.
- `examples/board_iris.py` sends the compact iris.2 state.

## 0.2.6 (2026-11-30)

- `IOSignal` (asyncio and `iosignal.sync`): a PING is answered only by a PONG. Other messages show that the server
  reaches the client, not that what the client sends reaches the server. A client that sent something pings 20 s
  (`active_ping_period`) after the last PONG even while messages keep coming in. With no PONG the connection is
  closed after 15 s when nothing came in, or after 60 s (`pong_busy_timeout`) while messages keep coming in, since
  the PONG may wait behind them. Sends that wait with none finished for 10 s (`send_stall_timeout`) also close it.
  A link that died one way (commands stuck, messages still arriving) now reconnects instead of staying. The same
  rule as the JS browser client and the Kotlin client.
- `iosignal.mclient.Client` (boards, `cong://`): the same rule (`active_ping_ms`, `pong_busy_timeout_ms`,
  `send_stall_ms`; the periods are now attributes). A dead connection is aborted instead of closed, so a stalled
  write no longer keeps it open.

## 0.2.5 (2026-11-28)

- `iosignal-repl repl` (typed, pasted and piped input) and `ReplSession.send`: input goes out as 1 kB frames, a burst
  of 10, then at most 30 a second, below the public server's message quota (anonymous: 50/s); a long paste no
  longer loses frames. A lone Ctrl-C drops the rest of a paste and goes first. `ReplSession.drain_input()` waits
  for the queue. The same rule as the web IDE.

## 0.2.4 (2026-11-28)

- REPL keys come in three forms (`iosignal.replkey`, the same rule as the web IDE): hex of 32+ digits as before
  (the 64-digit keys keep working), a 25-symbol key `XXXXX-XXXXX-XXXXX-XXXXX-XXXXX` (Crockford base32, 125 random
  bits, case and dashes free), or a passphrase of 10+ characters (PBKDF2-HMAC-SHA256, 600000 rounds). `iosignal-repl`
  takes any of them with `-k`, `REPL_KEY`, a key file or the prompt; `tools/mpy_repl_key.py` now makes the short key.
  Boards still store the key bytes as hex in `/repl.json`, so existing boards need no change. A passphrase can be
  guessed offline by anyone who sees a session's first frame (the broker included): prefer the random key.
- Boards: a bad `/repl.json` key turns the remote REPL off instead of stopping `board.start()`.
- `iosignal-repl put` / `Files.put` send at most 40 data frames a second (`max_frames_per_sec`), below the public
  server's message quota for anonymous connections (50/s): a frame the server drops makes the board refuse the
  rest of the file. Boards take far fewer today, so uploads are not slower. A quota notice, a refusal from the
  board or 15 s without an ack (`stall`) now end the upload at once with the reason, and the board drops its
  `.part` file.
- File requests take only the reply that carries their own op, so a late reply (an abort, a timed-out
  request) is never read as the answer to the next one.
- Devices: the command `?` only asks for the state (`apply_command`, `board.device()`): nothing changes, the state is
  sent as usual.

## 0.2.3 (2026-11-25)

- MicroPython boards: the link runs on the chip's highest hardware timer (ESP32, ESP32-S3: `Timer(3)`; ESP32-C3:
  `Timer(1)`) instead of `Timer(0)`, so code copied from tutorials, which start at `Timer(0)`, no longer stops it.
  `"timer"` in `/iosignal.json` picks another number; `board.status()` shows it. New `board.free_timer()`: a timer
  the link does not use. The button examples use it (and `Timer(1)` with an older package).

## 0.2.2 (2026-11-25)

- `iosignal.ascon` checks the native permutation (`ascon_fast`) against known answers when it is imported and uses
  it only when they match; otherwise the pure Python permutation runs (`iosignal.ascon.NATIVE` is False). A board
  whose MicroPython compiles the viper code but computes something else (a big-endian CPU, an emitter bug, changed
  type rules in a later MicroPython) then still logs in, only slower. The check costs two permutations on import.

## 0.2.1 (2026-11-25)

Speed on MicroPython boards. Same wire format and API as 0.2.0.

- `iosignal.ascon_fast`: the Ascon permutation as native code (`@micropython.viper` on 32-bit halves of each lane,
  generated by `tools/gen_ascon_fast.py`). Boards whose MicroPython has the native emitter (ESP32, ESP32-C3,
  ESP32-S3, ...) compile it on import; elsewhere (CPython, other ports) the pure Python permutation is used.
  `iosignal.ascon.NATIVE` says which one runs. Install it with the rest of the package (`mip` and the web setup page
  include it, as source).
- ESP32-C3 (MicroPython 1.29): login 142 → 3.9 ms, a 100-byte message 69 → 4.1 ms, link file frames (1400 bytes)
  637 → 24.5 ms, so file transfers through the link are no longer limited to about 2 kB/s.
- CPython: the pure Python permutation inlines its rotations (about 15 % faster than 0.2.0).

## 0.2.0 (2026-11-24)

Boho 3: login and encryption move from the old SHA-256 construction to standard Ascon (NIST SP 800-232),
the same as boho 3, IOSignal 10.0.0 (JS), IOSignal Arduino 10.0.0 and the Kotlin client.

- New `iosignal.ascon`: Ascon-AEAD128 and Ascon-CXOF128 in plain Python (CPython and MicroPython).
- `iosignal.boho`: Boho 3 packets (AUTH_REQ, AUTH_RES, ENC, ENC_E2E, ENC_PACK), `derive_key()`,
  `encrypt_session()`/`decrypt_session()` in place of `encrypt_488()`/`decrypt_488()`; `copy_key()` takes 16 bytes.
- The remote REPL (`replproto`) keys its sealer with `derive_key()`; boards and controllers must both run 0.2.0.
- Tests: Ascon known answers, a recorded JS boho 3 session and packs, the shared boho vectors.

Breaking:

- Logging in works only with IOSignal servers 10.0.0 or newer. Against a 10.0.0 server, 0.1.x can still
  connect anonymously but cannot log in; 0.2.0 cannot log in to 9.x servers.
- Keys issued for 9.x servers must be issued and registered again.
- Boards running 0.1.x cannot be updated through the link (`iosignal-repl update`) once the server is 10.0.0:
  install the 0.2.0 package over USB.
- E2E signals and REPL frames sealed by 0.1.x cannot be opened by 0.2.0, and the other way round.

## 0.1.2 (2026-11-24)

REPL key as text; board Wi-Fi send power and 802.11b option, stall reconnect and drop log, merged `$state`
replies, registered names kept; iris and short board examples.

## 0.1.1 (2026-11-23)

Fixes: discover cleanup, plain sends before login, TimeoutError, `ping_server`, NUL, call errors, cong buffering,
shutdown.

## 0.1.0 (2026-11-23)

First release.
