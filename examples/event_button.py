"""A doorbell-like button on IOSignal: every press goes out as a momentary event on <cid>@event.

    python examples/event_button.py ws://127.0.0.1:19488
    python examples/event_button.py wss://example.server --name "파이썬 버튼:현관" --auth dev1.key

Press Enter here (b1), type another button name and Enter (b2), or press the buttons on the device's card in an
app. Each press sends "press=b1;n=0", "press=b1;n=1", ...: the number tells two presses of the same button apart.
An event is not kept by the server; only those subscribed at that moment get it (examples/event_listen.py).
The state is something else: it is the device's present value, and here it stays the same.
"""

import argparse
import asyncio
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from iosignal import IOSignal  # noqa: E402
from iosignal.devices import Device  # noqa: E402

BUTTONS = ("b1", "b2")
PANEL = {"schema": 1, "title": "Event button", "controls": [
    {"widget": "buttons", "label": "Press", "options": [{"label": b, "value": b} for b in BUTTONS], "cmd": "press={v}"},
]}


def press(device: Device, button: str) -> None:
    if button not in BUTTONS:
        print("buttons:", ", ".join(BUTTONS))
    elif device.event("press", button):
        print("sent: press =", button)
    else:
        print("not sent (not connected)")


def on_command(command: str, device: Device) -> bool:
    if command.startswith("press="):  # a button on the card in an app
        press(device, command[6:])
    return True  # the device still answers with its state


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--name", default="파이썬 버튼:가상 장치")
    parser.add_argument("--auth", help="did.key to log in; anonymous without it")
    args = parser.parse_args()

    io = IOSignal(args.url)
    io.on_event("error", lambda e: print("error:", e))
    if args.auth:
        io.auth(args.auth)
    # events=True puts e=1 into $ui: apps and other devices then know to subscribe to <cid>@event
    button = Device(io, args.name, panel=PANEL, state={"ready": "1"}, on_command=on_command, events=True)
    io.on_event("ready", lambda cid: print(f"ready, cid {cid}. Enter = press b1, Ctrl-C = quit"))

    loop = asyncio.get_running_loop()

    def keyboard() -> None:  # input() blocks, so it has a thread; the device is used on the loop only
        for line in sys.stdin:
            loop.call_soon_threadsafe(press, button, line.strip() or "b1")

    async with io:
        threading.Thread(target=keyboard, daemon=True).start()
        await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
