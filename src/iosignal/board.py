"""Starting a MicroPython board on IOSignal from its config files. ``main.py``:

    import iosignal.board
    iosignal.board.start()

Returns at once (the REPL stays free; nothing blocks the boot); Wi-Fi, clock and connection come up in the
link's timer callback, and come back by themselves when lost. Files on the board:

    /iosignal.json  {"server": "cong://io.iosignal.net:55488", "id": "mydev01", "name": "작업대 ESP32:실험실",
                     "device": {"type": "relay4.1", "pins": [16, 17, 18, 19], "invert": true}}
    /device.json    {"key": "<device key>"}          login key of "id" (tools/mpy_board_setup.py, never printed)
    /wifi.json      {"ssid": "...", "password": "..."}  (tools/mpy_wifi_setup.py)
    /repl.json      {"key": "<hex, 32+ digits>"}      REPL key bytes (tools/mpy_repl_key.py, web setup)

Remote REPL (the user's rule, 2026-12-13), from two things only:
    "repl": false in /iosignal.json   off (device only), whatever /repl.json holds
    a key in /repl.json               locked: only that key opens it (a key that is not hex of 16+ bytes: off)
    no key                            open: the public key replproto.OPEN_KEY, so ANYONE who finds the board can
                                      open a session, read and change its files and run code (the web IDE opens it
                                      with the key field empty and warns; iosignal-repl --open)
"repl": true, written by setup pages before 2026-12-13, reads as not there. Before 2026-12-13 no key meant off.

"device" (optional) makes the board a device driving pins (pin_device): light.1 (1 pin), dimmer.1 (1 PWM pin),
relay4.1 (4 pins), switch2.1/3.1/4.1/8.1 (2/3/4/8 pins); "invert" for outputs that are on at LOW (relay
modules). A main.py that calls board.device() itself replaces it.

Wi-Fi power save is always off.
"timer" (optional): the hardware timer number the link runs on; default the highest the chip has (ESP32,
S3: 3; C3, C6: 1), so user code can take Timer(0). Never give user code the same number.
"wifi_mode" (optional): "b" for 802.11b only, "bg", "bgn".
"bulk_rate" (optional): bytes/s of what the board sends in bulk, file reads and REPL output (default 12288 after
8 KB at once; 0: no pacing), and "msg_rate" (optional): such frames a second (default 8). The defaults keep long
transfers and output under a server's limits for one connection (the service: 10 messages and 16 KB a second for
an anonymous board) without losing pieces; short ones go at once. A logged-in board may raise them.
"plain" (optional, default false: frames encrypted): true sends and receives frames plain after an encrypted login;
signals can then be read on the way, the REPL frames stay sealed. Only worth it on a board that encrypts in pure
Python (an ESP8266 on the official image: 158 -> 40 ms a command); the setup page's ESP8266 firmware has Ascon in C
and is as fast encrypted (39 ms), so keep the default there. Needs a server that takes IOMsg.ENC_MODE (iosignal
after 2026-12-03; an older one still encrypts what it sends).
/linklog.txt: every drop and reconnect with UTC time and the Wi-Fi signal, kept near 4 KB ("linklog": false: off).

Without "id" the board connects anonymously (its CID changes every time; only for trying things out).
"""

import json
import sys

link = None
_name = None


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _ap_off():
    """Turns off the board's own access point unless ``"ap": true``. MicroPython's ESP8266 port leaves one on
    from its first boot ("MicroPython-<mac>", password "micropythoN" from its source), 2026-12-15. ESP8266 keeps the
    setting in flash, so it is written only when the AP is on."""
    try:
        import network
    except ImportError:  # CPython
        return
    try:
        ap = network.WLAN(network.AP_IF)
        if ap.active():
            ap.active(False)
            print("iosignal: access point turned off (\"ap\": true in /iosignal.json keeps it)")
    except Exception as e:  # noqa: BLE001 - must not stop the board
        print("iosignal: ap:", e)


def start(config="/iosignal.json"):
    """Starts the link from the config files; returns it, or None (with the reason printed) when it cannot."""
    global link, _name
    if link is not None and link.timer:  # e.g. main.py run again from the REPL: a second link would take the same timer
        print("iosignal: already started")
        return link
    cfg = _load(config)
    if not cfg or "server" not in cfg:
        print("iosignal: no %s with a server, not started" % config)
        return None
    if sys.platform == "esp8266":  # 160 MHz halves the pure-Python Ascon time (300 B: 554 -> 264 ms), 2026-12-03
        try:
            import machine
            machine.freq(cfg.get("cpu_mhz", 160) * 1000000)
        except Exception as e:  # noqa: BLE001 - a bad value must not stop the board
            print("iosignal: cpu_mhz:", e)
    if not cfg.get("ap"):
        _ap_off()
    wifi = _load("/wifi.json")
    device = _load("/device.json") or {}
    repl = _load("/repl.json") or {}
    auth = (cfg["id"], device["key"]) if cfg.get("id") and device.get("key") else None
    if cfg.get("id") and not auth:
        print("iosignal: %s has an id but /device.json has no key, not started" % config)
        return None
    key = None
    mode = cfg.get("repl", True)
    if mode and repl.get("key"):
        try:
            key = bytes.fromhex(repl["key"])  # the key bytes as hex: any length from 16 bytes (32 digits)
        except (ValueError, TypeError):
            key = b""
        if len(key) < 16:  # a bad key must not stop the board: the device part still runs
            print("iosignal: /repl.json key is not hex of 16 bytes or more: the remote REPL stays off")
            key = None
    elif mode:  # no REPL key: open to anyone (the user's rule, 2026-12-13)
        from .replproto import OPEN_KEY
        key = OPEN_KEY
        print("iosignal: open remote REPL (no REPL key): anyone who finds this board can run code on it")
    else:
        print("iosignal: repl off: the remote REPL stays off (device only)")
    from . import replpoll
    link = replpoll.start(cfg["server"], key, auth,
                          wifi=(wifi["ssid"], wifi["password"]) if wifi else None,
                          name=cfg.get("name"), txpower=cfg.get("txpower"), wifi_mode=cfg.get("wifi_mode"),
                          linklog=cfg.get("linklog", True), timer=cfg.get("timer"),
                          bulk_rate=cfg.get("bulk_rate", replpoll.BULK_RATE), plain=cfg.get("plain"),
                          msg_rate=cfg.get("msg_rate", replpoll.MSG_RATE))
    _name = cfg.get("name")
    del key, device, repl, wifi
    if cfg.get("device"):
        try:
            pin_device(cfg["device"])
        except Exception as e:  # noqa: BLE001 - a bad device entry must not stop the link
            print("iosignal: device not made:", e)
    print("iosignal: starting as %s on %s" % (cfg.get("id") or "anonymous", cfg["server"]))
    return link


def device(name=None, type="", state=None, buttons="", panel=None, view=None, on_command=None,  # noqa: A002
           on_change=None, events=False):
    """Makes the board a device (device rules): see iosignal.mdevice. ``name`` defaults to the config's name.

        lamp = board.device(type="light.1", state="on=0", on_change=lambda d: led.value(d.get("on") == "1"))

    ``events=True``: the device sends momentary events, ``lamp.event("press", "b1")`` (``$ui`` gets ``e=1``).
    """
    if link is None:
        raise RuntimeError("iosignal.board is not started (main.py: iosignal.board.start())")
    from .mdevice import Device
    d = Device(name or _name, type=type, state=state, buttons=buttons, panel=panel, view=view,
               on_command=on_command, on_change=on_change, events=events)
    link.set_device(d)
    return d


# type -> state keys driven by pins (one pin per key; dimmer.1: one PWM pin for on+level)
PIN_TYPES = {
    "light.1": ("on",),
    "dimmer.1": ("on",),
    "relay4.1": ("r1", "r2", "r3", "r4"),
    "switch2.1": ("s1", "s2"),
    "switch3.1": ("s1", "s2", "s3"),
    "switch4.1": ("s1", "s2", "s3", "s4"),
    "switch8.1": ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8"),
}


def pin_device(spec):
    """The device from an iosignal.json "device" entry: {"type", "pins", "invert"}. Outputs start off."""
    from machine import Pin
    kind = spec.get("type")
    keys = PIN_TYPES.get(kind)
    if keys is None:
        raise ValueError("type %r is not one of %s" % (kind, ", ".join(sorted(PIN_TYPES))))
    pins = [int(p) for p in spec.get("pins") or ()]
    if len(pins) != len(keys):
        raise ValueError("%s needs %d pins, got %d" % (kind, len(keys), len(pins)))
    invert = bool(spec.get("invert"))
    if kind == "dimmer.1":
        from machine import PWM
        pwm = PWM(Pin(pins[0]), freq=1000)

        def apply(d):
            try:
                level = max(0, min(100, int(float(d.get("level", "0")))))
            except ValueError:
                level = 0
            duty = level * 65535 // 100 if d.get("on") == "1" else 0
            pwm.duty_u16(65535 - duty if invert else duty)
        state = "on=0;level=50"
    else:
        outs = [Pin(p, Pin.OUT) for p in pins]

        def apply(d):
            for k, out in zip(keys, outs):
                out.value(1 if (d.get(k) == "1") != invert else 0)
        state = ";".join(k + "=0" for k in keys)
    d = device(type=kind, state=state, on_change=apply)
    apply(d)
    return d


def subscribe(tag, fn):
    """``fn(tag, value)`` for every signal on ``tag`` (e.g. another device's ``"abc-123@$state"``). value: str
    (TEXT; the JSON text of an OBJECT or MJSON value), bytes (BINARY) or "" (EMPTY)."""
    if link is None:
        raise RuntimeError("iosignal.board is not started (main.py: iosignal.board.start())")
    link.subscribe(tag, fn)


def unsubscribe(tag, fn=None):
    """Stops ``fn`` (every function for ``tag`` when None); the tag is unsubscribed when none is left."""
    if link is not None:
        link.unsubscribe(tag, fn)


def signal(tag, text=""):
    """Sends a TEXT signal, e.g. a command ``signal("abc-123@", "r1=1")``; False when not online."""
    return link is not None and link.signal(tag, text)


def free_timer():
    """A hardware timer number the link does not use, for the board's own code: 0 unless the link runs on 0
    (a "timer": 0 config). The link takes the highest one (ESP32, S3: 3; C3, C6: 1)."""
    used = link.timer_id if link is not None and link.timer else None
    return 1 if used == 0 else 0


def status():
    """A short line about the link, for the USB REPL."""
    if link is None:
        return "not started"
    l = link
    phase = ("online" if l.ready else "logging in" if l.sock else "connecting" if l.pending
             else "waiting for Wi-Fi" if l.wlan is not None and not l.wlan.isconnected()
             else "retrying")
    dev = l.device
    return "%s, cid %s, timer %s, session %s, stats %s, recent errors %s%s" % (
        phase, l.cid or "-", l.timer_id, l.owner or "none", l.stats, l.errors,
        ", device %s %s commands %d errors %s" % (dev.type or "-", dev.state.text(), dev.commands, dev.errors)
        if dev else "")
