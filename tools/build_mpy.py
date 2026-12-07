"""Builds mpy/*.mpy, the precompiled modules that `mip` installs on a board (package.json). In git.

    python3 tools/build_mpy.py          # needs mpy-cross (brew micropython); run it after changing a board module

Why not the sources: compiling replpoll.py on a board grows MicroPython's heap until an ESP32-C3 has no memory left
for Wi-Fi ("WiFi Out of Memory"). Plain bytecode (no -march) loads on every chip. ascon_fast (viper code) and
__init__ stay sources. mpy/sources.json holds the SHA-256 of each source; tests/test_package.py fails when one changed.
"""

import hashlib
import json
import os
import subprocess

from build_web_pkg import MODULES, SOURCE_MODULES

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def main():
    out = os.path.join(ROOT, "mpy")
    os.makedirs(out, exist_ok=True)
    sources = {}
    for m in MODULES:
        if m in SOURCE_MODULES:
            continue
        src, dest = os.path.join(ROOT, "src", "iosignal", m + ".py"), os.path.join(out, m + ".mpy")
        # -s: the name a traceback shows, instead of this computer's path
        subprocess.run(["mpy-cross", "-s", "iosignal/%s.py" % m, "-o", dest, src], check=True)
        with open(dest, "rb") as f:
            data = f.read()
        if data[0:1] != b"M" or data[2] & 0xFC:
            raise SystemExit("%s: not a plain bytecode .mpy" % dest)
        with open(src, "rb") as f:
            sources[m] = hashlib.sha256(f.read()).hexdigest()
    with open(os.path.join(out, "sources.json"), "w") as f:
        json.dump(sources, f, indent=1)
        f.write("\n")
    print("mpy/: %d modules" % len(sources))


if __name__ == "__main__":
    main()
