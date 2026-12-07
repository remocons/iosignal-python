"""Prints the momentary events (<cid>@event) of every device on the home network, and can act on one.

    python examples/event_listen.py ws://127.0.0.1:19488
    python examples/event_listen.py ws://127.0.0.1:19488 --when press=b1 --target abc-123 --send toggle

The second form sends "toggle" to the device abc-123 whenever some device reports press=b1 (--from <cid>: only
that device). toggle works on lights and 1-channel relays; a relay with more channels needs --send r1=1 or r1=0.
Start examples/event_button.py in another terminal to try it.
"""

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from iosignal import IOSignal, Signal  # noqa: E402
from iosignal.devices import parse_event, parse_name, parse_ui  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--auth", help="did.key to log in; anonymous without it")
    parser.add_argument("--when", help="the event to act on: press=b1, or motion")
    parser.add_argument("--from", dest="source", help="only events of this CID")
    parser.add_argument("--target", help="the CID that gets the command")
    parser.add_argument("--send", default="toggle", help="the command (default: toggle)")
    args = parser.parse_args()
    if bool(args.when) != bool(args.target):
        parser.error("--when and --target go together")

    io = IOSignal(args.url)
    io.on_event("error", lambda e: print("error:", e))
    if args.auth:
        io.auth(args.auth)

    names: dict[str, str] = {}      # every device that answered: cid -> name
    last: dict[str, int | None] = {}  # devices with events: cid -> the last number

    def on_event(cid: str, signal: Signal) -> None:
        event = parse_event(signal.text)
        if event is None:
            return  # not a valid event: ignored, as the device rules say
        # 0 again is a device that started again, not 255 missed events
        before, last[cid] = last[cid], event.n
        missed = (event.n - before - 1) % 256 if event.n and before is not None else 0
        what = f"{event.name}={event.value}" if event.value else event.name
        print(f"{names[cid] or cid}: {what}  #{event.n}" + (f"  ({missed} missed)" if missed else ""))
        if args.when == what and args.source in (None, cid):
            print(f"  -> {args.target}: {args.send}")
            io.signal(args.target + "@", args.send)

    def on_ui(cid: str, signal: Signal) -> None:
        if parse_ui(signal.text).has_event and cid not in last:  # e=1
            last[cid] = None
            io.listen(cid + "@event", lambda s: on_event(cid, s))
            print(f"following {names[cid] or cid} ({cid})")

    def on_notify(signal: Signal) -> None:
        cid = signal.text
        if not cid or cid.startswith("#") or cid in names:  # a group (#channel) sends no events
            return
        names[cid] = ""
        io.listen(cid + "@$name", lambda s: names.update({cid: parse_name(s.text).name}))
        io.listen(cid + "@$ui", lambda s: on_ui(cid, s))

    io.listen("#notify", on_notify)  # the answers to #search, and devices that connect later
    io.on_event("ready", lambda _cid: io.signal("#search"))
    async with io:
        print("waiting for events, Ctrl-C = quit")
        await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
